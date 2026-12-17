#!/usr/bin/env python3
"""Fast-path reply for the QQ hook worker.

Reads pending_reply.json (written by qq_claim.py), sends ONE passive
reply per conversation (burst-merged, to the latest message id) via
qq_send.py, and only then advances processed.txt and clears pending.
On send failure pending is kept so the worker can retry this script.

Usage:
  qq_reply.py --content-file /tmp/qq_reply.txt [--format markdown]
  qq_reply.py --content-file /tmp/qq_reply.txt --image /path/to.png
  qq_reply.py --skip   # advance watermark without sending (deferred)

Secrets are never printed; only a status line with reply count.

Changes in this patch (see PATCH_NOTES.md):
- The send lock (claim.lock) is held for the WHOLE send, not just
  for advancing the watermark. Two workers can no longer send the
  same reply at once (the race that once produced 40054005).
  If the lock is already held, this exits 2 with
  {"status": "already_sending"} and sends nothing.
- 40054005 (msg_seq already used) is treated as already-sent, not
  as a failure: the reply already went out, e.g. from a retried
  first attempt. 40034005 (5-minute passive window expired) advances
  the watermark as expired instead of retrying forever.
- Group replies now cover every GROUP_* event, not only
  GROUP_AT_MESSAGE_CREATE.
- Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15): every
  send outcome is journalled to data/send_journal.jsonl (timestamp,
  outcome, seq, latency -- never content/openid/msg_id), so "did it
  actually go out?" is answerable after a crash instead of guessed.
  Outcomes keep the existing contract: sent / already_sent (40054005,
  do not resend) / expired (40034005) / failed. The passive window
  length comes from bridge_config.json, shared with claim/health/hook.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    METRICS_PATH,
    PROCESSED_PATH,
    journal_send,
    config_number,
    next_seq_for,
    write_text_atomic,
)

PENDING_PATH = DATA_DIR / "pending_reply.json"
LOCK_PATH = DATA_DIR / "claim.lock"
SEND_PY = Path(__file__).resolve().parent / "qq_send.py"


def _read_processed() -> int:
    try:
        return int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
    except Exception:
        return 0


def _read_pending() -> dict | None:
    try:
        return json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def _finish_locked(through_line: int) -> None:
    """Settle the claim: watermark first, then clear pending.

    Call with the send lock held and only after the outcome is journalled.
    The watermark write is atomic and fsynced (qq_common): a torn or lost
    watermark either replays answered messages or skips unread ones.
    """
    if through_line > _read_processed():
        write_text_atomic(PROCESSED_PATH, str(through_line))
    PENDING_PATH.unlink(missing_ok=True)


def _send_error_code(output: str) -> str:
    for code in ("40054005", "40034005"):
        if code in output:
            return code
    return ""


def _run_send(cmd: list[str], timeout: float) -> tuple[int, str] | None:
    """Run qq_send.py once. Returns (returncode, output), or None on
    timeout (A3: a timeout is a structured failure, never a traceback)."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode, (result.stdout + result.stderr).strip()
    except subprocess.TimeoutExpired:
        return None


def _classify_send(code: int, out: str) -> tuple[str, str]:
    """Map qq_send.py's exit code onto the shared three-state contract.

    sent / already_sent / expired  -> settled, advance the watermark
    not_sent                       -> definitely not delivered, retryable
    unknown                        -> may have been delivered, never resend
    """
    if code == 0:
        return "sent", out
    err = _send_error_code(out)
    if err == "40054005":
        return "already_sent", out
    if err == "40034005":
        return "expired", out
    if code == 3 or '"unknown": true' in out:
        return "unknown", out
    if code == 2:
        return "not_sent", out
    return "not_sent", out


def _send_once(conv: dict, args, timeout: float = 60.0) -> tuple[str, str]:
    """Send to one conversation. Returns (outcome, output).

    outcome is "sent", "already_sent" (40054005), "expired" (40034005),
    "not_sent" (definitely not delivered) or "unknown" (may have been
    delivered). Only "not_sent" is retried -- once, in-process. A
    subprocess timeout is "unknown" (the POST may already have reached
    QQ, so a retry duplicates it), and a media-upload failure is not
    retried at all (retrying re-uploads the same file, A5).

    Every attempt is journalled BEFORE it runs, so a crash mid-send
    leaves an "attempt" line with no outcome: answerable as unknown
    instead of guessed as not-sent.
    """
    seq = next_seq_for(conv["msg_id"])
    conv["seq"] = seq
    cmd = [sys.executable, str(SEND_PY), "--type", conv["type"],
           "--target", conv["target"], "--format", args.format,
           "--msg-id", conv["msg_id"], "--msg-seq", str(seq)]
    if args.content_file:
        cmd += ["--content-file", args.content_file]
    for flag, val in (("--image", args.image), ("--video", args.video),
                      ("--voice", args.voice), ("--file", args.file)):
        if val:
            cmd += [flag, val]
    for attempt in (1, 2):
        journal_send("attempt", seq, channel="reply", attempt=attempt)
        ran = _run_send(cmd, timeout)
        if ran is None:
            return "unknown", f"send timed out after {timeout:.0f}s"
        outcome, out = _classify_send(*ran)
        if outcome in ("unknown", "sent", "already_sent", "expired"):
            return outcome, out
        if "media upload failed" in out:
            return "not_sent", out
        if attempt == 1:
            # One code-side retry, only for a definite rejection.
            time.sleep(2)
            continue
        return "not_sent", out
    return "not_sent", ""


def _journal(outcome: str, seq: int, received_epoch: float) -> None:
    """Append one send outcome durably (shared helper, never raises)."""
    latency = (time.time() - received_epoch) if received_epoch else None
    journal_send(outcome, seq, latency, channel="reply")


def _record_metric(records: list) -> None:
    """Code-side latency bookkeeping: cold = first reply after >600s idle."""
    try:
        last_sent = 0.0
        if METRICS_PATH.exists():
            lines = METRICS_PATH.read_text(encoding="utf-8").splitlines()
            if lines:
                last_sent = float(json.loads(lines[-1]).get("sent_epoch", 0))
        now = time.time()
        received = float(records[-1].get("received_epoch", 0)) if records else 0
        entry = {
            "sent_epoch": now,
            "received_epoch": received,
            "latency_secs": round(now - received, 1) if received else None,
            "mode": "cold" if (not last_sent or now - last_sent > 600) else "hot",
        }
        with METRICS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def main() -> int:
    p = argparse.ArgumentParser(description="Reply to claimed QQ messages")
    p.add_argument("--content-file", default="")
    p.add_argument("--format", choices=["text", "markdown"], default="text")
    p.add_argument("--image", default="")
    p.add_argument("--video", default="")
    p.add_argument("--voice", default="")
    p.add_argument("--file", default="")
    p.add_argument("--skip", action="store_true", help="advance watermark without sending")
    args = p.parse_args()

    pending = _read_pending()
    if pending is None:
        print(json.dumps({"status": "error", "error": "no pending claim"}))
        return 1
    records = pending.get("records", [])
    through_line = int(pending.get("through_line", 0))

    if not args.content_file and not (args.image or args.video or args.voice or args.file) and not args.skip:
        print(json.dumps({"status": "error", "error": "--content-file or media required"}))
        return 1

    # Hold the send lock for the whole send (non-blocking: if another
    # worker is sending, report it and send nothing).
    lock_file = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"status": "already_sending",
                          "error": "another worker is sending; do not retry"}))
        return 2
    try:
        # Re-read under the lock: the claim may already have been sent.
        pending = _read_pending()
        if pending is None or int(pending.get("through_line", 0)) <= _read_processed():
            print(json.dumps({"status": "already_sent"}))
            return 0
        records = pending.get("records", [])
        through_line = int(pending.get("through_line", 0))

        if args.skip:
            _finish_locked(through_line)
            print(json.dumps({"status": "skipped", "count": len(records)}))
            return 0

        # One reply per conversation, passive to its latest message id.
        # A4: check the passive window BEFORE sending. A conversation
        # whose latest message is already past the 300s window is
        # marked expired without spending two send attempts on it, and
        # each send's timeout is capped at the remaining window.
        convs: dict[str, dict] = {}
        for rec in records:
            if str(rec.get("event", "")).startswith("GROUP"):
                key = f"group:{rec.get('group_openid','')}"
                convs[key] = {"type": "group", "target": rec.get("group_openid", ""), "msg_id": rec.get("id", ""),
                              "received_epoch": float(rec.get("received_epoch") or 0)}
            else:
                key = f"c2c:{rec.get('user_openid','')}"
                convs[key] = {"type": "c2c", "target": rec.get("user_openid", ""), "msg_id": rec.get("id", ""),
                              "received_epoch": float(rec.get("received_epoch") or 0)}

        now = time.time()
        passive_window = config_number("passive_window_secs")
        fresh_convs = []
        expired = False
        for conv in convs.values():
            age = now - conv["received_epoch"] if conv["received_epoch"] else 0
            if conv["received_epoch"] and age > passive_window:
                expired = True
                continue
            remaining = passive_window - age if conv["received_epoch"] else 60
            conv["timeout"] = max(5.0, min(60.0, remaining))
            fresh_convs.append(conv)
        if not fresh_convs:
            _finish_locked(through_line)
            print(json.dumps({"status": "expired", "replies": 0, "count": len(records)}))
            return 0

        sent = 0
        unknown = 0
        retryable = False
        last_error = ""
        for conv in fresh_convs:
            outcome, out = _send_once(conv, args, timeout=conv["timeout"])
            _journal(outcome, int(conv.get("seq", 0)), conv["received_epoch"])
            if outcome in ("sent", "already_sent"):
                sent += 1
            elif outcome == "unknown":
                # May have been delivered. Settle it: the journal says
                # "unknown", and a resend would duplicate the user's
                # message if the first one did go out.
                unknown += 1
                last_error = out[:300]
                print(json.dumps({"status": "unknown", "outcome": "unknown",
                                  "error": last_error[:200]}))
            elif outcome == "expired":
                expired = True
            else:
                # Definitely not delivered: keep the claim so a later
                # run retries it. Never silently advance past it.
                retryable = True
                last_error = out[:300]

        if retryable:
            # Pending stays; the watermark does not move.
            print(json.dumps({"status": "error", "error": last_error,
                              "unknown": unknown}))
            return 1

        # Outcome is journalled before the claim is truncated: after a
        # crash you can still tell whether the reply went out.
        _finish_locked(through_line)
        _record_metric(records)
        if sent == 0 and unknown:
            status = "unknown"
        elif sent == 0 and expired:
            status = "expired"
        else:
            status = "sent"
        print(json.dumps({"status": status, "replies": sent, "unknown": unknown,
                          "count": len(records)}))
        return 0
    finally:
        lock_file.close()


if __name__ == "__main__":
    raise SystemExit(main())
