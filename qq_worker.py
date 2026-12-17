#!/usr/bin/env python3
"""Fast-path worker for qq-muse-bridge (optimisation, local addition).

Why this exists
----------------
The upstream project is split into two halves:

  QQ gateway -> data/inbox.jsonl -> Muse Hook (poll every 5s) -> Muse -> qq_reply.py

If the Hook is never registered in Muse, the second half never runs and
messages sit in the inbox as backlog. That is what happened here: the
gateway was READY and the inbox had wake=true messages, but nothing woke
Muse to answer them.

What other projects do, and what we borrow
---------------------------------------------
* tencent-connect/dsh-qqbot : the gateway and the agent loop live in the
  same process/host, so a message does not depend on an external wake-up
  to be noticed. We borrow the idea as a small in-process poller, not as
  a replacement for Muse.
* AstrBot (+ NapCat / OneBot) : QQ -> adapter -> framework -> LLM ->
  adapter -> QQ, with a queue, a per-message trace id, deduplication and
  a per-stage timeout budget. We borrow: one trace id per inbound
  message (last 8 chars of its platform id), stage timings in
  data/worker.log, and idempotency via the existing claim lock /
  processed.txt watermark (qq_claim.py) -- a message is never answered
  twice, and a crashed worker never loses one.
* octop-gateway / pi-qq-bridge : a reply budget and a fast path.
  Deterministic messages are answered by code in 2-4s, without waiting
  for the model. Only open-ended messages go to the model. We borrow
  that split, and the 5-minute passive-reply window as a hard budget:
  this worker only touches messages younger than 240s, so a reply it
  starts still has time to send.

What this worker does / does NOT do
--------------------------------------
* Polls inbox.jsonl every --interval seconds (default 2s in daemon mode).
* Peek first, claim second (A1): it reads unprocessed wake records
  without claiming, and only calls qq_claim.py when every record in
  the cycle is fast-path / image / expired. Open-ended records are
  never claimed, so the Hook worker can claim them at once.
* FAST_PATH only: ping / greetings / status words -> instant text reply
  via qq_reply.py. No model call, no new secrets.
* IMAGE_PATH: if data/avatar.json exists and points at a readable image
  file, and the message asks for the avatar / image, the worker sends
  that image via qq_reply.py --image. If no avatar file is configured,
  the message is left pending for Muse -- the worker never invents a
  file path.
* Everything else: leaves pending_reply.json untouched for Muse (the
  Hook will wake Muse), prints needs_agent, and does NOT advance the
  watermark. So a complex question is never answered with a canned line.
  Mixed bursts (A2): if any record in a claim needs Muse, the worker
  answers nothing in that cycle. Expired-only claims go through
  qq_reply.py --skip. Captions use a per-claim unique temp file (A6),
  never a shared /tmp/qq_reply.txt.
* --dry-run: reports what it *would* do, claims nothing, sends nothing.
* --once: one poll cycle, then exit (useful for a cron fallback).

Usage:
  .venv/bin/python qq_worker.py --once --dry-run
  .venv/bin/python qq_worker.py --once
  .venv/bin/python qq_worker.py            # daemon, poll every 2s
Secrets are never printed; openids / message ids are only logged in
truncated form (last 8 chars) for tracing.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent
DATA_DIR = BRIDGE_DIR / "data"
VENV_PY = BRIDGE_DIR / ".venv" / "bin" / "python"
WORKER_LOG = DATA_DIR / "worker.log"

# Deterministic fast path, mirroring the gateway's ping words and adding
# the obvious greetings. Keep it small on purpose: anything that needs
# judgement goes to Muse.
FAST_PATH = {
    "ping": "pong，网关在线 ✨",
    "pong": "pong，网关在线 ✨",
    "你好": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "你好呀": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "你好啊": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "hello": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "hi": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "在吗": "在呀，刚收到你的消息 ✨",
    "在么": "在呀，刚收到你的消息 ✨",
}

# Trailing punctuation stripped before fast-path lookup (A8).
_TRAILING_PUNCT = "。！？!?.,，、；： \t"


def normalize_content(content: str) -> str:
    """Normalise a message for fast-path lookup: strip whitespace and
    trailing punctuation, lower-case. '你好！' and '在吗？' then match."""
    return (content or "").strip().rstrip(_TRAILING_PUNCT).strip().lower()


def bot_name() -> str:
    """Bot name from data/health.json, never hard-coded (A8)."""
    try:
        return str(json.loads((DATA_DIR / "health.json").read_text(encoding="utf-8")).get("bot") or "jjmuse")
    except Exception:
        return "jjmuse"


def fast_reply_for(content: str) -> str | None:
    """Fast-path reply text for a message, or None if not fast-path."""
    norm = normalize_content(content)
    if norm == "状态":
        return f"网关 READY，机器人 {bot_name()} 在线，收发都通 ✨"
    return FAST_PATH.get(norm)

IMAGE_WORDS = ("形象", "头像", "图片", "照片", "发图")
# Passive reply window is ~300s; keep 60s of headroom.
MAX_AGE_SECS = 240


def log_event(obj: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(WORKER_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except Exception:
        pass


def trace_id(msg_id: str) -> str:
    return (msg_id or "")[-8:]


def avatar_path() -> Path | None:
    cfg = DATA_DIR / "avatar.json"
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
        p = Path(str(data.get("path", ""))).expanduser()
    except Exception:
        return None
    return p if p.is_file() else None


def _run_subprocess(cmd: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """Run a subprocess, returning None on timeout instead of raising (A3)."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=BRIDGE_DIR)
    except subprocess.TimeoutExpired:
        return None


def run_claim() -> dict:
    out = _run_subprocess([str(VENV_PY), str(BRIDGE_DIR / "qq_claim.py")], timeout=30)
    if out is None:
        return {"status": "claim_failed", "error": "claim timed out after 30s"}
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return {"status": "claim_failed", "stdout": out.stdout, "stderr": out.stderr}


def release_claim() -> bool:
    """Release a pending claim without advancing the watermark (A1).

    Used when the worker claimed records it then decided belong to Muse:
    delete pending_reply.json under the claim lock so the Hook worker can
    claim immediately instead of waiting out the 180s stale window.
    """
    import fcntl

    pending = DATA_DIR / "pending_reply.json"
    lock_path = DATA_DIR / "claim.lock"
    try:
        with open(lock_path, "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            pending.unlink(missing_ok=True)
            return True
    except Exception:
        return False


def run_reply(content: str | None, image: Path | None = None) -> dict:
    """Send one reply via qq_reply.py (A6).

    The caption is always written first, to a per-claim unique temp
    file that is deleted after the send. The old shared
    /tmp/qq_reply.txt is never used: an image reply previously reused
    whatever stale caption the last run left there.
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(DATA_DIR),
                                         prefix="qq_reply_", suffix=".txt",
                                         delete=False) as tmp:
            tmp.write(content or "")
            tmp_path = Path(tmp.name)
        cmd = [str(VENV_PY), str(BRIDGE_DIR / "qq_reply.py"),
               "--content-file", str(tmp_path)]
        if image is not None:
            cmd += ["--image", str(image)]
        out = _run_subprocess(cmd, timeout=60)
        if out is None:
            return {"status": "reply_failed", "error": "reply timed out after 60s"}
        try:
            return json.loads(out.stdout.strip().splitlines()[-1])
        except Exception:
            return {"status": "reply_failed", "stdout": out.stdout, "stderr": out.stderr}
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _read_processed() -> int:
    try:
        return int((DATA_DIR / "processed.txt").read_text(encoding="utf-8").strip() or 0)
    except Exception:
        return 0


def _peek_records() -> list[dict]:
    """Read unprocessed wake records WITHOUT claiming (A1).

    Peek is read-only: it never writes pending_reply.json, so a
    needs_agent record stays claimable by the Hook worker at once.
    """
    inbox = DATA_DIR / "inbox.jsonl"
    if not inbox.exists():
        return []
    try:
        lines = inbox.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    processed = _read_processed()
    records = []
    for line in lines[processed:]:
        try:
            rec = json.loads(line)
        except Exception:
            # Torn tail: stop here instead of skipping it. A skipped line
            # is a message the watermark then walks past for good.
            break
        if rec.get("wake"):
            records.append(rec)
    return records


def _classify(rec: dict, now: float) -> tuple[str, str | None, Path | None]:
    """Classify one record: (kind, reply_text, image_path).

    kind is one of fast / image / expired / needs_agent.
    """
    content = (rec.get("content") or "").strip()
    age = now - float(rec.get("received_epoch") or now)
    if age > MAX_AGE_SECS:
        return "expired", None, None
    fast = fast_reply_for(content)
    if fast is not None:
        return "fast", fast, None
    if any(w in content for w in IMAGE_WORDS):
        img = avatar_path()
        if img is not None:
            return "image", "这是我的形象 ✨", img
        return "needs_agent", None, None
    return "needs_agent", None, None


def _conv_key(rec: dict) -> str:
    if str(rec.get("event", "")).startswith("GROUP"):
        return f"group:{rec.get('group_openid', '')}"
    return f"c2c:{rec.get('user_openid', '')}"


def one_cycle(dry_run: bool) -> dict:
    started = time.time()
    now = time.time()
    # A1: peek first. Only claim when the cycle can finish by itself.
    peeked = _peek_records()
    if not peeked:
        return {"action": "idle", "claim": "empty",
                "elapsed_ms": int((time.time() - started) * 1000)}
    kinds = [_classify(rec, now) for rec in peeked]
    results = []
    for rec, (kind, _text, _img) in zip(peeked, kinds):
        results.append({"trace": trace_id(rec.get("id", "")), "action": kind})
    if any(kind == "needs_agent" for kind, _, _ in kinds):
        # A2: a mixed burst stays whole. If the worker answered the fast
        # part, qq_reply.py would advance the watermark for the whole
        # claim and the open-ended message would be silently lost.
        return {"action": "needs_agent", "count": len(peeked), "results": results,
                "elapsed_ms": int((time.time() - started) * 1000)}
    convs = {_conv_key(rec) for rec in peeked}
    if len(convs) > 1:
        # One qq_reply.py call sends the same text to every
        # conversation; a multi-conversation fast burst is left to Muse
        # rather than answered with the wrong text somewhere.
        return {"action": "needs_agent", "count": len(peeked),
                "reason": "multi_conversation_fast_burst", "results": results,
                "elapsed_ms": int((time.time() - started) * 1000)}
    if dry_run:
        return {"action": "would_claim", "count": len(peeked), "results": results,
                "elapsed_ms": int((time.time() - started) * 1000)}
    claimed = run_claim()
    if claimed.get("status") != "claimed":
        return {"action": "idle", "claim": claimed.get("status", "unknown"),
                "elapsed_ms": int((time.time() - started) * 1000)}
    records = claimed.get("records", [])
    # Re-classify after claiming: a needs_agent record that appeared
    # in the race is released at once instead of blocking Muse 180s.
    now = time.time()
    kinds = [_classify(rec, now) for rec in records]
    if any(kind == "needs_agent" for kind, _, _ in kinds):
        release_claim()
        return {"action": "needs_agent", "count": len(records),
                "reason": "released_after_claim",
                "elapsed_ms": int((time.time() - started) * 1000)}
    if all(kind == "expired" for kind, _, _ in kinds):
        # D2: expired records go through qq_reply.py --skip, which
        # advances the watermark as expired. No pending claim is left.
        out = _run_subprocess([str(VENV_PY), str(BRIDGE_DIR / "qq_reply.py"), "--skip"], timeout=60)
        status = "expired_skipped"
        if out is not None:
            try:
                status = json.loads(out.stdout.strip().splitlines()[-1]).get("status", status)
            except Exception:
                pass
        return {"action": "expired_skipped", "count": len(records), "reply_status": status,
                "elapsed_ms": int((time.time() - started) * 1000)}
    # Pure fast/image claim, one conversation: answer with the latest
    # record's reply (qq_reply.py sends one reply per conversation).
    kind, text, img = kinds[-1]
    sent = run_reply(text, image=img)
    action = "image_reply" if kind == "image" else "fast_reply"
    log_event({"trace": trace_id(records[-1].get("id", "")), "stage": action,
               "status": sent.get("status")})
    return {"action": action, "count": len(records), "sent": sent,
            "elapsed_ms": int((time.time() - started) * 1000)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()
    if args.once or args.dry_run:
        print(json.dumps(one_cycle(args.dry_run), ensure_ascii=False))
        return 0
    while True:
        try:
            print(json.dumps(one_cycle(False), ensure_ascii=False), flush=True)
        except Exception as exc:  # keep the daemon alive; log and retry
            log_event({"stage": "worker_error", "error": str(exc)})
        time.sleep(max(1.0, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
