#!/usr/bin/env python3
"""Slow ack: one "正在处理" if a message is still unanswered after ~60s.

Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15), adapted to
QQ's passive-reply rules. There is still NO immediate ack (a meaningless
"收到" on every message was rejected for this bridge); only a message
that has waited slow_ack_secs with no formal reply gets exactly one
slow ack, and only while it is still inside the passive window
(slow_ack_max_age_secs). The ack does not advance processed.txt -- the
formal reply is still owed.

Safety, so the ack can never eat the formal reply:
- The whole check+send runs under claim.lock, the same lock qq_reply.py
  holds for its whole send, and qq_reply.py picks its msg_seq inside
  that lock. So either the ack goes first (seq 1, recorded in
  ack_state.json, formal reply then uses seq 2 via next_seq_for) or the
  formal reply is already sending and this script skips the poll.
- One attempt per msg_id, recorded in data/slow_ack_state.json BEFORE
  sending: a failed/unknown attempt is never retried (no duplicate
  acks), and ack_state is recorded even on error because seq 1 may
  already have been consumed server-side.

Called by hooks/qq-inbox-watch.sh on polls that see a backlog; exits
quickly when nothing is old enough. Prints one JSON status line with
counts only -- never content, openids or msg_ids.
Disable with "slow_ack_enabled": false in bridge_config.json.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path

# This script runs in the Hook context, whose proxy credentials are only
# valid there: never let a successful ack refresh data/proxy.env.
os.environ["QQ_NO_PROXY_REFRESH"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    INBOX_PATH,
    PROCESSED_PATH,
    SLOW_ACK_STATE_PATH,
    load_ack_state,
    load_bridge_config,
    record_ack,
    send_text,
)

LOCK_PATH = DATA_DIR / "claim.lock"


def _load_attempts(now: float, ttl: float) -> dict:
    try:
        state = json.loads(SLOW_ACK_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    return {k: v for k, v in state.items()
            if isinstance(v, (int, float)) and now - float(v) <= ttl}


def _save_attempts(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SLOW_ACK_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(SLOW_ACK_STATE_PATH)
    try:
        SLOW_ACK_STATE_PATH.chmod(0o600)
    except Exception:
        pass


def main() -> int:
    cfg = load_bridge_config()
    if not cfg["slow_ack_enabled"]:
        print(json.dumps({"status": "disabled", "sent": 0}))
        return 0
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # A formal reply (or claim) is in flight; try next poll.
            print(json.dumps({"status": "lock_busy", "sent": 0}))
            return 0
        try:
            processed = int(PROCESSED_PATH.read_text(encoding="utf-8").strip() or 0)
        except Exception:
            processed = 0
        try:
            lines = INBOX_PATH.read_text(encoding="utf-8").splitlines()
        except Exception:
            lines = []
        # Latest wake record per conversation, like qq_reply.py.
        convs: dict[str, dict] = {}
        for line in lines[processed:]:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not rec.get("wake") or not rec.get("id"):
                continue
            if str(rec.get("event", "")).startswith("GROUP"):
                key = f"group:{rec.get('group_openid', '')}"
                convs[key] = {"type": "group", "target": rec.get("group_openid", ""),
                              "msg_id": rec["id"], "conv": key,
                              "received_epoch": float(rec.get("received_epoch") or 0)}
            else:
                key = f"c2c:{rec.get('user_openid', '')}"
                convs[key] = {"type": "c2c", "target": rec.get("user_openid", ""),
                              "msg_id": rec["id"], "conv": key,
                              "received_epoch": float(rec.get("received_epoch") or 0)}
        now = time.time()
        attempts = _load_attempts(now, float(cfg["passive_window_secs"]))
        acked = load_ack_state()
        sent = 0
        for conv in convs.values():
            age = now - conv["received_epoch"] if conv["received_epoch"] else 0
            if not (cfg["slow_ack_secs"] <= age <= cfg["slow_ack_max_age_secs"]):
                continue
            if conv["msg_id"] in attempts or conv["msg_id"] in acked:
                continue
            if not conv["target"]:
                continue
            attempts[conv["msg_id"]] = now
            _save_attempts(attempts)  # one attempt only, even if send dies
            try:
                send_text(conv["type"], conv["target"], str(cfg["slow_ack_text"]),
                          msg_id=conv["msg_id"], msg_seq=1)
                sent += 1
            except Exception:
                # Delivery unknown: seq 1 may be consumed, so still record
                # the ack -- the formal reply must then use seq 2, never
                # collide with a possibly-sent ack and get dropped as a
                # duplicate (40054005).
                pass
            record_ack(conv["msg_id"], conv["conv"])
        print(json.dumps({"status": "ok", "sent": sent}))
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
