#!/usr/bin/env python3
"""Gateway wiring regression tests (2026-12-17).

Covers the three silent-loss defects fixed on fix/leftover-issues:
  W1 durable inbox appends, and a failed append keeps the message
     redeliverable (the seen-set is committed only after the write);
  W2 heartbeat ACKs are tracked, an unacknowledged ping tears the
     session down instead of looking healthy;
  W3 the three-state send contract (sent / not sent / unknown) plus
     journal-before-truncate ordering.

No network, no real QQ send: everything runs against a temp
QQ_BRIDGE_DATA_DIR with a patched sender. Run:
  .venv/bin/python tests/test_wiring.py
"""
from __future__ import annotations

import contextlib
import io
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
DATA = Path(tempfile.mkdtemp(prefix="qq_wiring_"))
os.environ["QQ_BRIDGE_DATA_DIR"] = str(DATA)
os.environ["QQ_BRIDGE_CONFIG"] = "/nonexistent/bridge_config.json"


def check(name: str, cond: bool) -> None:
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def fresh_data() -> Path:
    """New temp data dir, re-pointed in every already-imported module.

    The path constants are resolved at import time, so patching the env
    alone would keep writing into the first directory.
    """
    d = Path(tempfile.mkdtemp(prefix="qq_wiring_case_"))
    os.environ["QQ_BRIDGE_DATA_DIR"] = str(d)
    if "qq_common" in sys.modules:
        import qq_common
        qq_common.DATA_DIR = d
        for name in ("INBOX_PATH", "PROCESSED_PATH", "HEALTH_PATH", "OWNER_PATH",
                     "SLOW_ACK_STATE_PATH", "ACK_STATE_PATH", "METRICS_PATH",
                     "SEND_JOURNAL_PATH"):
            if hasattr(qq_common, name):
                setattr(qq_common, name, d / getattr(qq_common, name).name)
    if "qq_gateway" in sys.modules:
        import qq_gateway
        qq_gateway.DATA_DIR = d
        qq_gateway.INBOX_PATH = d / "inbox.jsonl"
        qq_gateway.HEALTH_PATH = d / "health.json"
        qq_gateway.MEDIA_DIR = d / "media"
    if "qq_reply" in sys.modules:
        import qq_reply
        qq_reply.PROCESSED_PATH = d / "processed.txt"
        qq_reply.PENDING_PATH = d / "pending_reply.json"
        qq_reply.METRICS_PATH = d / "metrics.jsonl"
        qq_reply.LOCK_PATH = d / "send.lock"
    return d


def rec(content: str = "测试消息", **kw) -> dict:
    base = {"event": "C2C_MESSAGE_CREATE", "id": kw.pop("id", "msg-1"),
            "user_openid": "openid-x", "group_openid": "", "content": content,
            "attachments": [], "wake": True, "received_epoch": time.time()}
    base.update(kw)
    return base


def main() -> int:
    import qq_common

    # --- W1a: append_jsonl_durable writes one complete line ---
    d = fresh_data()
    target = d / "inbox.jsonl"
    qq_common.append_jsonl_durable(target, {"id": "a", "content": "第一行"})
    qq_common.append_jsonl_durable(target, {"id": "b", "content": "第二行"})
    lines = target.read_text(encoding="utf-8").splitlines()
    check("durable append writes two complete lines", len(lines) == 2)
    check("durable append keeps utf-8 payload",
          [json.loads(x)["id"] for x in lines] == ["a", "b"])
    check("durable append uses 0600", (target.stat().st_mode & 0o777) == 0o600)

    # --- W1b: atomic + durable file replace leaves no temp files ---
    p = d / "processed.txt"
    qq_common.write_text_atomic(p, "7")
    qq_common.write_text_atomic(p, "12")
    check("atomic write keeps the last content", p.read_text(encoding="utf-8") == "12")
    check("atomic write leaves no tmp file",
          not [x for x in d.iterdir() if x.name.endswith(".tmp")])

    # --- W3a: journal entries + trim ---
    SEND_JOURNAL = qq_common.SEND_JOURNAL_PATH
    qq_common.journal_send("attempt", 1, channel="reply", attempt=1)
    qq_common.journal_send("sent", 1, 0.4, channel="reply")
    entries = [json.loads(x) for x in SEND_JOURNAL.read_text(encoding="utf-8").splitlines()]
    check("journal keeps old field names",
          entries[0]["outcome"] == "attempt" and "at" in entries[0]
          and entries[0]["seq"] == 1 and "latency_secs" in entries[0])
    check("journal records the outcome after the attempt",
          [e["outcome"] for e in entries] == ["attempt", "sent"])
    SEND_JOURNAL.write_text("".join(json.dumps({"outcome": "old"}) + "\n" for _ in range(1001)),
                            encoding="utf-8")
    qq_common.journal_send("sent", 2, channel="reply")
    kept = SEND_JOURNAL.read_text(encoding="utf-8").splitlines()
    check("journal trims to 500 lines", 500 <= len(kept) <= 501)

    # --- W1c: seen-set commits only after the record is durable ---
    d = fresh_data()
    import qq_gateway

    qq_gateway._seen_ids.clear()
    qq_gateway._inflight.clear()
    check("first sight of a message is not a duplicate",
          qq_gateway._is_duplicate("m-1") is False)
    check("in-flight reservation is a duplicate",
          qq_gateway._is_duplicate("m-1") is True)
    qq_gateway._abort_seen("m-1")
    check("aborted reservation lets the redelivery through",
          qq_gateway._is_duplicate("m-1") is False)
    qq_gateway._commit_seen("m-1")
    check("committed id is a duplicate", qq_gateway._is_duplicate("m-1") is True)

    # --- W1d: a failed append must not swallow the message ---
    qq_gateway._seen_ids.clear()
    qq_gateway._inflight.clear()
    real_append = qq_gateway.append_jsonl_durable
    calls = {"n": 0}

    def boom(path, record):
        calls["n"] += 1
        raise OSError("disk full")

    qq_gateway.append_jsonl_durable = boom
    try:
        try:
            qq_gateway.handle_event("C2C_MESSAGE_CREATE", rec(content="你好呀", wake=False))
            raised = False
        except OSError:
            raised = True
    finally:
        qq_gateway.append_jsonl_durable = real_append
    check("failed append raises instead of vanishing", raised)
    check("failed append ran before any seen commit", calls["n"] == 1)
    check("failed append leaves the message redeemable",
          qq_gateway._is_duplicate(rec()["id"]) is False)

    # --- W1e: the happy path lands the line and remembers the id ---
    qq_gateway._seen_ids.clear()
    qq_gateway._inflight.clear()
    qq_gateway.handle_event("C2C_MESSAGE_CREATE", rec(content="普通消息", wake=False))
    lines = (d / "inbox.jsonl").read_text(encoding="utf-8").splitlines()
    check("handled event appended exactly one line", len(lines) == 1)
    check("handled event is now a duplicate", qq_gateway._is_duplicate("msg-1") is True)

    # --- W2: heartbeat ACK tracking ---
    tracker = qq_gateway.AckTracker(interval=30.0, started=0.0)
    check("no ping yet is not overdue", tracker.overdue(10_000) is False)
    tracker.ping_sent(100.0)
    check("ping within two intervals is not overdue", tracker.overdue(150.0) is False)
    check("unacknowledged ping past two intervals is overdue",
          tracker.overdue(161.0) is True)
    tracker.ack_received(155.0)
    check("a late ACK clears the stall", tracker.overdue(200.0) is False)
    tracker.ping_sent(210.0)
    check("next ping starts a new deadline", tracker.overdue(215.0) is False)
    check("second unanswered ping is overdue", tracker.overdue(271.0) is True)

    # --- W3b: exit-code -> three-state mapping ---
    import qq_reply

    cases = [
        (0, "", "sent"),
        (2, '{"ok": false, "code": 40054005}', "already_sent"),
        (2, '{"ok": false, "code": 40034005}', "expired"),
        (3, '{"ok": false, "unknown": true}', "unknown"),
        (3, '{"ok": false, "error": "ReadTimeout"}', "unknown"),
        (2, '{"ok": false, "code": 11244, "message": "invalid"}', "not_sent"),
        (1, '{"ok": false, "error": "media upload failed: code=1"}', "not_sent"),
    ]
    for code, out, want in cases:
        got, _ = qq_reply._classify_send(code, out)
        check(f"classify rc={code} -> {want}", got == want)

    def run_reply(script_result, content="回复内容") -> tuple[int, dict, Path]:
        case = fresh_data()
        pending = {"claimed_at": time.time(), "heartbeat_at": time.time(),
                   "lease_until": 0, "tier": "full", "through_line": 1,
                   "records": [rec(content="在吗", id="msg-9")]}
        (case / "pending_reply.json").write_text(json.dumps(pending), encoding="utf-8")
        (case / "inbox.jsonl").write_text(json.dumps(rec(content="在吗", id="msg-9"),
                                                     ensure_ascii=False) + "\n",
                                          encoding="utf-8")
        (case / "processed.txt").write_text("0", encoding="utf-8")
        content_file = case / "reply.txt"
        content_file.write_text(content, encoding="utf-8")
        old_run, old_argv = qq_reply._run_send, sys.argv
        qq_reply._run_send = lambda cmd, timeout: script_result
        sys.argv = ["qq_reply.py", "--content-file", str(content_file)]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = qq_reply.main()
        finally:
            qq_reply._run_send = old_run
            sys.argv = old_argv
        payload = json.loads(buf.getvalue().strip().splitlines()[-1])
        return rc, payload, case

    # unknown: settle, never resend, journal every step
    rc, payload, case = run_reply((3, '{"ok": false, "unknown": true}'))
    check("unknown outcome exits 0 (settled)", rc == 0)
    check("unknown outcome is reported as unknown", payload.get("status") == "unknown")
    check("unknown advances the watermark",
          (case / "processed.txt").read_text(encoding="utf-8") == "1")
    check("unknown clears the claim", not (case / "pending_reply.json").exists())
    journal = [json.loads(x)["outcome"] for x in
               (case / "send_journal.jsonl").read_text(encoding="utf-8").splitlines()]
    check("journal has attempt before unknown", journal[:2] == ["attempt", "unknown"])

    # not_sent: keep the claim, do not move the watermark, exit 1
    rc, payload, case = run_reply((2, '{"ok": false, "code": 11244, "message": "bad"}'))
    check("definite failure exits 1", rc == 1)
    check("definite failure keeps the claim", (case / "pending_reply.json").exists())
    check("definite failure does not advance the watermark",
          (case / "processed.txt").read_text(encoding="utf-8") == "0")
    journal = [json.loads(x).get("outcome") for x in
               (case / "send_journal.jsonl").read_text(encoding="utf-8").splitlines()]
    check("definite failure journalled as not_sent", "not_sent" in journal)
    check("retry attempts are journalled", journal.count("attempt") >= 2)

    # timeout (sender returned None): unknown, no blind resend
    rc, payload, case = run_reply(None)
    check("subprocess timeout is unknown, not a failure",
          rc == 0 and payload.get("status") == "unknown")

    # success: settled, journal attempt before sent
    rc, payload, case = run_reply((0, '{"ok": true, "id": "m-1"}'))
    check("success exits 0", rc == 0 and payload.get("status") == "sent")
    journal = [json.loads(x)["outcome"] for x in
               (case / "send_journal.jsonl").read_text(encoding="utf-8").splitlines()]
    check("success journal order is attempt,sent", journal[:2] == ["attempt", "sent"])
    check("success advances the watermark",
          (case / "processed.txt").read_text(encoding="utf-8") == "1")

    # --- W1f: a torn tail line is not skipped ---
    case = fresh_data()
    good = json.dumps(rec(content="完整消息", id="msg-1"), ensure_ascii=False)
    (case / "inbox.jsonl").write_text(good + "\n" + '{"id": "torn", "cont\n', encoding="utf-8")
    (case / "processed.txt").write_text("0", encoding="utf-8")
    out = subprocess.run([sys.executable, str(ROOT / "qq_claim.py")],
                         capture_output=True, text=True,
                         env=dict(os.environ, QQ_BRIDGE_DATA_DIR=str(case)), timeout=30)
    try:
        claimed = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        claimed = {"raw": out.stdout, "err": out.stderr}
    check("claim reports the torn tail", claimed.get("corrupt_tail") is True)
    check("claim keeps only the complete record", claimed.get("count") == 1)
    pending = json.loads((case / "pending_reply.json").read_text(encoding="utf-8"))
    check("claim stops at the torn line, does not walk past it",
          pending.get("through_line") == 1)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: " + ", ".join(FAILURES))
        return 1
    print("all wiring tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
