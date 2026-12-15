#!/usr/bin/env python3
"""Refresh the processing heartbeat / lease for the claimed messages.

Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15): a worker on
a long task refreshes its heartbeat about every worker_touch_secs, and
before one long blocking call it writes a lease with --for <secs>, so
the claim is not judged dead and rescue-claimed by a second worker
(which is how duplicate replies happen). qq_claim.py only reclaims a
pending claim when it is stale AND its lease has expired; the inbox
hook likewise stays silent while a lease is alive.

Usage:
  qq_touch_processing.py            # heartbeat only
  qq_touch_processing.py --for 600  # heartbeat + 600s lease

Prints one JSON status line; never prints message content or openids.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import DATA_DIR, config_number  # noqa: E402

PENDING_PATH = DATA_DIR / "pending_reply.json"
LOCK_PATH = DATA_DIR / "claim.lock"


def main() -> int:
    p = argparse.ArgumentParser(description="Refresh processing heartbeat/lease")
    p.add_argument("--for", dest="lease_secs", type=float, default=0.0,
                   help="lease length in seconds from now (clamped to max_claim_lease_secs)")
    args = p.parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Same lock qq_claim.py / qq_reply.py / qq_slow_ack.py use, so a touch
    # can never resurrect a claim that a reply just finished and cleared.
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
            print(json.dumps({"status": "lock_busy"}))
            return 2
        try:
            pending = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
        except Exception:
            print(json.dumps({"status": "no_pending"}))
            return 1
        now = time.time()
        lease = min(max(args.lease_secs, 0.0), config_number("max_claim_lease_secs"))
        pending["heartbeat_at"] = now
        if lease:
            pending["lease_until"] = max(float(pending.get("lease_until", 0) or 0), now + lease)
        tmp = PENDING_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")
        tmp.replace(PENDING_PATH)
        try:
            os.chmod(PENDING_PATH, 0o600)
        except Exception:
            pass
        remaining = round(max(float(pending.get("lease_until", 0) or 0) - now, 0))
        print(json.dumps({"status": "touched", "lease_remaining_secs": remaining}))
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
