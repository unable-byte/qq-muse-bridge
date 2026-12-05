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
from qq_common import DATA_DIR, METRICS_PATH, PROCESSED_PATH, next_seq_for  # noqa: E402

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
    """Advance the watermark and clear pending. Call with the send lock held."""
    if through_line > _read_processed():
        PROCESSED_PATH.write_text(str(through_line), encoding="utf-8")
    PENDING_PATH.unlink(missing_ok=True)


def _send_error_code(output: str) -> str:
    for code in ("40054005", "40034005"):
        if code in output:
            return code
    return ""


def _send_once(conv: dict, args) -> tuple[str, str]:
    """One attempt to send to one conversation. Returns (outcome, output).

    outcome is "sent", "already_sent" (40054005), "expired" (40034005)
    or "failed".
    """
    seq = next_seq_for(conv["msg_id"])
    cmd = [sys.executable, str(SEND_PY), "--type", conv["type"],
           "--target", conv["target"], "--format", args.format,
           "--msg-id", conv["msg_id"], "--msg-seq", str(seq)]
    if args.content_file:
        cmd += ["--content-file", args.content_file]
    for flag, val in (("--image", args.image), ("--video", args.video),
                      ("--voice", args.voice), ("--file", args.file)):
        if val:
            cmd += [flag, val]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    out = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        return "sent", out
    code = _send_error_code(out)
    if code == "40054005":
        return "already_sent", out
    if code == "40034005":
        return "expired", out
    # One code-side retry for other errors only; the agent should not
    # spend a turn on this.
    time.sleep(2)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    out = (result.stdout + result.stderr).strip()
    if result.returncode == 0:
        return "sent", out
    code = _send_error_code(out)
    if code == "40054005":
        return "already_sent", out
    if code == "40034005":
        return "expired", out
    return "failed", out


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
        convs: dict[str, dict] = {}
        for rec in records:
            if str(rec.get("event", "")).startswith("GROUP"):
                key = f"group:{rec.get('group_openid','')}"
                convs[key] = {"type": "group", "target": rec.get("group_openid", ""), "msg_id": rec.get("id", "")}
            else:
                key = f"c2c:{rec.get('user_openid','')}"
                convs[key] = {"type": "c2c", "target": rec.get("user_openid", ""), "msg_id": rec.get("id", "")}

        sent = 0
        expired = False
        last_error = ""
        for conv in convs.values():
            outcome, out = _send_once(conv, args)
            if outcome in ("sent", "already_sent"):
                sent += 1
            elif outcome == "expired":
                expired = True
            else:
                last_error = out[:300]
                print(json.dumps({"status": "error", "error": last_error}))
                return 1

        _finish_locked(through_line)
        _record_metric(records)
        status = "expired" if (sent == 0 and expired) else "sent"
        print(json.dumps({"status": status, "replies": sent, "count": len(records)}))
        return 0
    finally:
        lock_file.close()


if __name__ == "__main__":
    raise SystemExit(main())
