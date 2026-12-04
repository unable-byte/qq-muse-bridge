#!/usr/bin/env python3
"""Health check: gateway state, inbox backlog, owner bound? Exit 0 ok, 1 warn, 2 down.
Never prints secrets or full openids."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import DATA_DIR, HEALTH_PATH, INBOX_PATH, OWNER_PATH, PROCESSED_PATH  # noqa: E402


def main() -> int:
    health = {}
    try:
        health = json.loads(HEALTH_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    total = 0
    try:
        total = sum(1 for _ in INBOX_PATH.open(encoding="utf-8"))
    except Exception:
        pass
    processed = 0
    try:
        processed = int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
    except Exception:
        pass
    owner_bound = False
    try:
        owner_bound = bool(json.loads(OWNER_PATH.read_text(encoding="utf-8")).get("user_openid"))
    except Exception:
        pass
    env_ok = (Path(__file__).resolve().parent / ".env").exists()
    print(json.dumps({
        "gateway_state": health.get("state", "unknown"),
        "gateway_updated_at": health.get("updated_at", ""),
        "inbox_total": total,
        "processed": processed,
        "backlog": max(total - processed, 0),
        "owner_bound": owner_bound,
        "env_present": env_ok,
    }, ensure_ascii=False, indent=2))
    if health.get("state") == "ready" and env_ok:
        return 0
    if env_ok:
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
