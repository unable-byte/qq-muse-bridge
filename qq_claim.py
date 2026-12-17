#!/usr/bin/env python3
"""Fast-path claim for the QQ hook worker (original implementation).

Atomically (flock) takes ownership of all unprocessed inbox lines:
writes pending_reply.json with the wake=true records and prints them as
JSON for the worker to answer. The watermark (processed.txt) is only
advanced by qq_reply.py after a successful send, so a crashed worker
never loses a message: a stale pending file is reclaimable once it is
older than claim_stale_secs (bridge_config.json, default 180s) AND any
processing lease written by qq_touch_processing.py has expired, so a
long task that keeps its heartbeat/lease alive is never rescue-claimed
out from under the worker that owns it.

Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15): the claim
also carries a tier. Only a pure greeting/ack/laugh with no attachment
is "light" (worker may answer briefly without extra file reads);
anything with a task verb, a question, a reference or an attachment is
"full". The tier is advisory metadata only -- it never drops a message.

Exit codes: 0 = claimed / nothing to do, 2 = another worker is on it.
Secrets are never printed; openids/message ids are printed only to the
worker's stdout (needed to reply) and must not be echoed in reports.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    INBOX_PATH,
    PROCESSED_PATH,
    config_number,
    write_text_atomic,
)

PENDING_PATH = DATA_DIR / "pending_reply.json"
LOCK_PATH = DATA_DIR / "claim.lock"
STALE_SECS = config_number("claim_stale_secs")


_LIGHT_RE = re.compile(
    r"^(你好|您好|hi|hello|在吗|在么|嗯+|哦+|好+|好的|收到|谢谢|哈哈+|hh+|👍|✨|😂|🤣)"
    r"[!！。~～ ]*$", re.IGNORECASE)


def classify_tier(records: list) -> str:
    """light only for a single attachment-free greeting/ack/laugh."""
    if len(records) != 1:
        return "full"
    rec = records[0]
    if rec.get("attachments"):
        return "full"
    return "light" if _LIGHT_RE.match(str(rec.get("content", "")).strip()) else "full"


def _read_processed() -> int:
    try:
        return int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
    except Exception:
        return 0


def _do_claim() -> int:
    # Claim body; the claim lock is held by the caller (main()).
    if PENDING_PATH.exists():
        try:
            pending = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
            now = time.time()
            last_touch = max(float(pending.get("claimed_at", 0) or 0),
                             float(pending.get("heartbeat_at", 0) or 0))
            age = now - last_touch
            lease_remaining = float(pending.get("lease_until", 0) or 0) - now
        except Exception:
            age = STALE_SECS + 1
            lease_remaining = 0.0
        if age < STALE_SECS or lease_remaining > 0:
            print(json.dumps({"status": "already_claimed", "age_secs": round(age),
                              "lease_remaining_secs": round(max(lease_remaining, 0))}))
            return 2
    lines = []
    if INBOX_PATH.exists():
        lines = INBOX_PATH.read_text(encoding="utf-8").splitlines()
    processed = _read_processed()
    if len(lines) <= processed:
        print(json.dumps({"status": "empty", "total": len(lines), "processed": processed}))
        return 0
    records = []
    # A torn/half-written tail line is not "a line to skip": skipping it
    # and advancing the watermark past it loses that message for good.
    # Stop at the first unparsable line and leave it for the next read
    # (the gateway fsyncs complete lines, so this is crash residue).
    good = 0
    corrupt_tail = False
    for line in lines[processed:]:
        try:
            rec = json.loads(line)
        except Exception:
            corrupt_tail = True
            break
        good += 1
        if rec.get("wake"):
            records.append(rec)
    through_line = processed + good
    if not records:
        # Only non-wake lines: advance watermark, nothing to answer.
        if through_line > processed:
            write_text_atomic(PROCESSED_PATH, str(through_line))
        print(json.dumps({"status": "no_wake", "total": through_line,
                          "corrupt_tail": corrupt_tail}))
        return 0
    tier = classify_tier(records)
    pending = {
        "claimed_at": time.time(),
        "heartbeat_at": time.time(),
        "lease_until": 0,
        "tier": tier,
        "through_line": through_line,
        "records": records,
    }
    tmp = PENDING_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PENDING_PATH)
    try:
        os.chmod(PENDING_PATH, 0o600)
    except Exception:
        pass
    print(json.dumps({"status": "claimed", "count": len(records), "tier": tier,
                      "corrupt_tail": corrupt_tail, "records": records}, ensure_ascii=False))
    return 0


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # A3: non-blocking lock with a short retry loop instead of blocking
    # forever. qq_reply.py holds this same lock for the whole send, so
    # a long send used to wedge every claim call behind it.
    lock = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        acquired = False
        for _ in range(20):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                time.sleep(0.1)
        if not acquired:
            print(json.dumps({"status": "lock_busy", "error": "claim lock held by another worker"}))
            return 2
        return _do_claim()
    finally:
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
