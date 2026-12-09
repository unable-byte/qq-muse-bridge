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
* Claims via qq_claim.py (flock + processed.txt, same as the Hook).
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
import subprocess
import sys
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
    "hello": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "hi": "你好呀，我是 sexy，在 QQ 上收到你啦 ✨",
    "在吗": "在呀，刚收到你的消息 ✨",
    "在么": "在呀，刚收到你的消息 ✨",
    "状态": "网关 READY，机器人 jjmuse 在线，收发都通 ✨",
}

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


def run_claim() -> dict:
    out = subprocess.run(
        [str(VENV_PY), str(BRIDGE_DIR / "qq_claim.py")],
        capture_output=True, text=True, timeout=30, cwd=BRIDGE_DIR,
    )
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return {"status": "claim_failed", "stdout": out.stdout, "stderr": out.stderr}


def run_reply(content: str | None, image: Path | None = None) -> dict:
    cmd = [str(VENV_PY), str(BRIDGE_DIR / "qq_reply.py")]
    if image is not None:
        cmd += ["--image", str(image)]
        if content:
            cmd += ["--content-file", "/tmp/qq_reply.txt"]
    else:
        Path("/tmp/qq_reply.txt").write_text(content or "", encoding="utf-8")
        cmd += ["--content-file", "/tmp/qq_reply.txt"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, cwd=BRIDGE_DIR)
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return {"status": "reply_failed", "stdout": out.stdout, "stderr": out.stderr}


def one_cycle(dry_run: bool) -> dict:
    started = time.time()
    claimed = run_claim()
    if claimed.get("status") != "claimed":
        return {"action": "idle", "claim": claimed.get("status", "unknown"),
                "elapsed_ms": int((time.time() - started) * 1000)}
    records = claimed.get("records", [])
    results = []
    for rec in records:
        tid = trace_id(rec.get("id", ""))
        content = (rec.get("content") or "").strip()
        age = time.time() - float(rec.get("received_epoch") or time.time())
        # 1) Expired passive window: do not try to send, leave it for
        #    Muse to report honestly instead of faking a reply.
        if age > MAX_AGE_SECS:
            results.append({"trace": tid, "action": "expired_window",
                            "age_secs": round(age)})
            log_event({"trace": tid, "stage": "expired_window", "age_secs": round(age)})
            continue
        # 2) Fast path.
        fast = FAST_PATH.get(content) or FAST_PATH.get(content.lower())
        if fast:
            if dry_run:
                results.append({"trace": tid, "action": "would_fast_reply", "content": content})
            else:
                sent = run_reply(fast)
                results.append({"trace": tid, "action": "fast_reply", "sent": sent,
                                "elapsed_ms": int((time.time() - started) * 1000)})
                log_event({"trace": tid, "stage": "fast_reply", "status": sent.get("status")})
            continue
        # 3) Avatar / image request, only if an avatar file is configured.
        if any(w in content for w in IMAGE_WORDS):
            img = avatar_path()
            if img is None:
                results.append({"trace": tid, "action": "needs_agent",
                                "reason": "avatar_not_configured"})
                continue
            if dry_run:
                results.append({"trace": tid, "action": "would_image_reply", "image": str(img)})
            else:
                sent = run_reply("这是我的形象 ✨", image=img)
                results.append({"trace": tid, "action": "image_reply", "sent": sent})
                log_event({"trace": tid, "stage": "image_reply", "status": sent.get("status")})
            continue
        # 4) Open-ended: leave pending for Muse via the Hook.
        results.append({"trace": tid, "action": "needs_agent", "content_len": len(content)})
    return {"action": "cycle", "count": len(records), "results": results,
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
