#!/usr/bin/env python3
"""Offline contract tests (borrowed from wechat-clawbot-bridge, 2026-12-15).

No network, no real QQ send, no real data/: every scenario runs against a
temp QQ_BRIDGE_DATA_DIR with a fake send_text. Run:
  .venv/bin/python tests/test_contract.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILURES = []


def check(name: str, cond: bool) -> None:
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def run(script: str, data_dir: Path, *args: str) -> tuple[int, dict]:
    env = dict(os.environ, QQ_BRIDGE_DATA_DIR=str(data_dir))
    out = subprocess.run([sys.executable, str(ROOT / script), *args],
                         capture_output=True, text=True, env=env, timeout=30)
    try:
        return out.returncode, json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return out.returncode, {"raw": out.stdout, "err": out.stderr}


def write_inbox(data_dir: Path, records: list[dict], processed: int = 0) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "inbox.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    (data_dir / "processed.txt").write_text(str(processed), encoding="utf-8")


def rec(content: str, age: float = 0, **kw) -> dict:
    base = {"event": "C2C_MESSAGE_CREATE", "id": kw.pop("id", "msg-1"),
            "user_openid": "owner-test", "group_openid": "", "content": content,
            "attachments": [], "wake": True, "received_epoch": time.time() - age}
    base.update(kw)
    return base


def main() -> int:
    # --- config: defaults, clamping, garbage tolerance ---
    os.environ["QQ_BRIDGE_CONFIG"] = "/nonexistent/bridge_config.json"
    import qq_common
    cfg = qq_common.load_bridge_config()
    check("config defaults when file missing",
          cfg["passive_window_secs"] == 300 and cfg["slow_ack_secs"] == 60)
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "bridge_config.json"
        bad.write_text(json.dumps({"passive_window_secs": 99999, "slow_ack_secs": "x",
                                   "slow_ack_enabled": False}), encoding="utf-8")
        os.environ["QQ_BRIDGE_CONFIG"] = str(bad)
        cfg = qq_common.load_bridge_config()
        check("config clamps passive window to 300", cfg["passive_window_secs"] == 300)
        check("config ignores wrong-typed slow_ack_secs", cfg["slow_ack_secs"] == 60)
        check("config honours slow_ack_enabled=false", cfg["slow_ack_enabled"] is False)
    os.environ.pop("QQ_BRIDGE_CONFIG", None)

    # --- tier classification ---
    import qq_claim
    check("tier light: greeting", qq_claim.classify_tier([rec("你好")]) == "light")
    check("tier light: laugh", qq_claim.classify_tier([rec("哈哈哈")]) == "light")
    check("tier full: task", qq_claim.classify_tier([rec("帮我查一下天气")]) == "full")
    check("tier full: attachment",
          qq_claim.classify_tier([rec("你好", attachments=[{"filename": "a.png"}])]) == "full")
    check("tier full: burst", qq_claim.classify_tier([rec("你好"), rec("嗯")]) == "full")

    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "data"
        # --- claim -> touch lease -> second claim must not rescue ---
        write_inbox(data, [rec("帮我做个长任务")])
        code, out = run("qq_claim.py", data)
        check("claim ok + tier full", code == 0 and out.get("tier") == "full")
        code, out = run("qq_touch_processing.py", data, "--for", "600")
        check("touch sets lease", code == 0 and out.get("lease_remaining_secs", 0) > 500)
        # Age the claim far past stale; the live lease must still protect it.
        pending = json.loads((data / "pending_reply.json").read_text())
        pending["claimed_at"] = time.time() - 1000
        pending["heartbeat_at"] = time.time() - 1000
        (data / "pending_reply.json").write_text(json.dumps(pending))
        code, out = run("qq_claim.py", data)
        check("live lease blocks rescue claim",
              code == 2 and out.get("status") == "already_claimed")
        # Expire the lease too: now it is reclaimable.
        pending["lease_until"] = time.time() - 1
        (data / "pending_reply.json").write_text(json.dumps(pending))
        code, out = run("qq_claim.py", data)
        check("stale + lease expired is reclaimable", code == 0 and out.get("status") == "claimed")

    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "data"
        # --- slow ack: too young -> nothing; old enough -> exactly once ---
        write_inbox(data, [rec("查一下", age=10)])
        code, out = run("qq_slow_ack.py", data)
        check("slow ack: young message not acked", out.get("sent") == 0)
        write_inbox(data, [rec("查一下", age=90)])
        # Fake the network by pointing the API base at a dead local port:
        # the attempt must still be recorded once and never retried, and
        # ack_state must record seq 1 as consumed (unknown delivery).
        # No credentials + no .env: send_text raises before any network
        # call, which is exactly the unknown-delivery path under test.
        env = {k: v for k, v in os.environ.items()
               if k not in ("QQ_APP_ID", "QQ_APP_SECRET")}
        env.update(QQ_BRIDGE_DATA_DIR=str(data), QQ_ENV_FILE="/nonexistent/.env")
        for _ in range(2):
            subprocess.run([sys.executable, str(ROOT / "qq_slow_ack.py")],
                           capture_output=True, text=True, env=env, timeout=60)
        attempts = json.loads((data / "slow_ack_state.json").read_text())
        ack_state = json.loads((data / "ack_state.json").read_text())
        check("slow ack: one attempt recorded", len(attempts) == 1)
        check("slow ack: seq1 recorded as consumed", "msg-1" in ack_state)
        check("slow ack: processed watermark untouched",
              (data / "processed.txt").read_text().strip() == "0")

    print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall contract tests passed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
