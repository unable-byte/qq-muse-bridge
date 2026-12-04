#!/usr/bin/env python3
"""Fast-path reply for the QQ hook worker (original implementation).

Reads pending_reply.json (written by qq_claim.py), sends ONE passive
reply per conversation (burst-merged, to the latest message id) via
qq_send.py, and only then advances processed.txt and clears pending.
On send failure pending is kept so the worker can retry this script.

Usage:
  qq_reply.py --content-file /tmp/qq_reply.txt [--format markdown]
  qq_reply.py --content-file /tmp/qq_reply.txt --image /path/to.png
  qq_reply.py --skip   # advance watermark without sending (deferred)

Secrets are never printed; only a status line with reply count.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import DATA_DIR, METRICS_PATH, PROCESSED_PATH, next_seq_for  # noqa: E402

PENDING_PATH = DATA_DIR / "pending_reply.json"
LOCK_PATH = DATA_DIR / "claim.lock"
SEND_PY = Path(__file__).resolve().parent / "qq_send.py"


def _finish(through_line: int) -> None:
    with open(LOCK_PATH, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
        except Exception:
            current = 0
        if through_line > current:
            PROCESSED_PATH.write_text(str(through_line), encoding="utf-8")
        PENDING_PATH.unlink(missing_ok=True)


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

    if not PENDING_PATH.exists():
        print(json.dumps({"status": "error", "error": "no pending claim"}))
        return 1
    pending = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    records = pending.get("records", [])
    through_line = int(pending.get("through_line", 0))

    if args.skip:
        _finish(through_line)
        print(json.dumps({"status": "skipped", "count": len(records)}))
        return 0

    if not args.content_file and not (args.image or args.video or args.voice or args.file):
        print(json.dumps({"status": "error", "error": "--content-file or media required"}))
        return 1

    # One reply per conversation, passive to its latest message id.
    convs: dict[str, dict] = {}
    for rec in records:
        if rec.get("event") == "GROUP_AT_MESSAGE_CREATE":
            key = f"group:{rec.get('group_openid','')}"
            convs[key] = {"type": "group", "target": rec.get("group_openid", ""), "msg_id": rec.get("id", "")}
        else:
            key = f"c2c:{rec.get('user_openid','')}"
            convs[key] = {"type": "c2c", "target": rec.get("user_openid", ""), "msg_id": rec.get("id", "")}

    sent = 0
    for conv in convs.values():
        # Code already acked seq=1 for this msg_id -> agent reply uses seq=2.
        seq = next_seq_for(conv["msg_id"])
        cmd = [sys.executable, str(SEND_PY), "--type", conv["type"], "--target", conv["target"],
               "--format", args.format, "--msg-id", conv["msg_id"], "--msg-seq", str(seq)]
        if args.content_file:
            cmd += ["--content-file", args.content_file]
        for flag, val in (("--image", args.image), ("--video", args.video),
                          ("--voice", args.voice), ("--file", args.file)):
            if val:
                cmd += [flag, val]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            # Code-side retry once; the agent should not spend a turn on this.
            import time as _time

            _time.sleep(2)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            print(json.dumps({"status": "error", "error": (result.stdout + result.stderr).strip()[:300]}))
            return 1
        sent += 1

    _finish(through_line)
    _record_metric(records)
    print(json.dumps({"status": "sent", "replies": sent, "count": len(records)}))
    return 0


def _record_metric(records: list) -> None:
    """Code-side latency bookkeeping: cold = first reply after >600s idle."""
    import time as _time

    try:
        last_sent = 0.0
        if METRICS_PATH.exists():
            lines = METRICS_PATH.read_text(encoding="utf-8").splitlines()
            if lines:
                last_sent = float(json.loads(lines[-1]).get("sent_epoch", 0))
        now = _time.time()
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


if __name__ == "__main__":
    raise SystemExit(main())
