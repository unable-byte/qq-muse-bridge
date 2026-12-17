#!/usr/bin/env python3
"""Health check: gateway state, inbox backlog, owner bound? Exit 0 ok, 1 warn, 2 down.
Never prints secrets or full openids.

A7: the gateway is judged by the freshness of its health file, not
just by the state string. A gateway that died hours ago used to leave
a stale "ready" file behind and still exit 0. Backlog age is reported
too, so a 10s-old backlog (replyable) no longer looks like a 290s-old
one (about to expire).
"""
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    HEALTH_PATH,
    INBOX_PATH,
    OWNER_PATH,
    PROCESSED_PATH,
    config_number,
)

# Health older than this is stale even if it says "ready" (B1 writes
# health on every heartbeat, so a live gateway refreshes it often).
GATEWAY_STALE_SECS = config_number("gateway_stale_secs")
# Backlog older than this is about to leave the passive window.
BACKLOG_EXPIRING_SECS = config_number("backlog_expiring_secs")


def _parse_updated_at(value: str) -> float:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return 0.0


def main() -> int:
    now = time.time()
    health = {}
    try:
        health = json.loads(HEALTH_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    gateway_age = None
    updated_at = health.get("updated_at", "")
    if updated_at:
        gateway_age = round(now - _parse_updated_at(updated_at))
    # A gateway that stopped ACKing its own heartbeats is half-dead even
    # while the health file still says "ready": it is refreshing on a
    # timer, not because the socket is alive.
    ack_age = None
    last_ack_at = health.get("last_ack_at") or ""
    if last_ack_at:
        ack_age = round(now - _parse_updated_at(last_ack_at))
    ack_stale = ack_age is not None and ack_age > GATEWAY_STALE_SECS * 2
    total = 0
    oldest_unprocessed_age = None
    try:
        lines = INBOX_PATH.read_text(encoding="utf-8").splitlines()
        total = len(lines)
    except Exception:
        lines = []
    processed = 0
    try:
        processed = int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
    except Exception:
        pass
    for line in lines[processed:]:
        try:
            rec = json.loads(line)
            epoch = float(rec.get("received_epoch") or 0)
        except Exception:
            continue
        if epoch:
            age = round(now - epoch)
            oldest_unprocessed_age = age if oldest_unprocessed_age is None else max(oldest_unprocessed_age, age)
    pending_age = None
    pending_lease_remaining = None
    try:
        pending = json.loads((DATA_DIR / "pending_reply.json").read_text(encoding="utf-8"))
        # Age since the worker last proved it is alive (claim or
        # qq_touch_processing.py heartbeat), plus any lease it holds.
        last_touch = max(float(pending.get("claimed_at", 0) or 0),
                         float(pending.get("heartbeat_at", 0) or 0))
        pending_age = round(now - last_touch)
        pending_lease_remaining = round(
            max(float(pending.get("lease_until", 0) or 0) - now, 0))
    except Exception:
        pass
    owner_bound = False
    try:
        owner_bound = bool(json.loads(OWNER_PATH.read_text(encoding="utf-8")).get("user_openid"))
    except Exception:
        pass
    env_ok = (Path(__file__).resolve().parent / ".env").exists()
    backlog = max(total - processed, 0)
    gateway_fresh = (
        health.get("state") == "ready"
        and gateway_age is not None
        and gateway_age <= GATEWAY_STALE_SECS
    )
    print(json.dumps({
        "gateway_state": health.get("state", "unknown"),
        "gateway_updated_at": updated_at,
        "gateway_age_secs": gateway_age,
        "gateway_fresh": gateway_fresh,
        "gateway_last_ack_at": last_ack_at,
        "gateway_last_ack_age_secs": ack_age,
        "gateway_ack_stale": ack_stale,
        "inbox_total": total,
        "processed": processed,
        "backlog": backlog,
        "oldest_unprocessed_age_secs": oldest_unprocessed_age,
        "backlog_expiring": bool(oldest_unprocessed_age is not None and oldest_unprocessed_age > BACKLOG_EXPIRING_SECS),
        "pending_age_secs": pending_age,
        "pending_lease_remaining_secs": pending_lease_remaining,
        "owner_bound": owner_bound,
        "env_present": env_ok,
    }, ensure_ascii=False, indent=2))
    if gateway_fresh and env_ok:
        return 0
    if env_ok:
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
