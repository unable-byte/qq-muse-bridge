#!/usr/bin/env python3
"""QQ official bot WebSocket gateway daemon (original implementation).

Flow: access_token -> gateway url -> WS Hello(op10) -> Identify(op2,
intents=1<<25) -> Ready -> heartbeat(op1) + dispatch(op0). Reconnect with
Resume(op6, session_id+seq); close 4009 means re-Identify in-process.
Messages received while this process is offline are NOT replayed by the
platform, so run it as a supervised always-on service.

Each C2C / group event is appended as one JSON line to inbox.jsonl.
Attachments are downloaded immediately (URLs expire). Only the bound
owner's C2C messages are marked wake=true; others are logged with
wake=false and must never wake the agent. Owner binding: if no owner is
bound and QQ_BIND_WINDOW_FILE exists and is fresh (<600s), the first C2C
sender becomes the owner (mirrors the WeChat bridge's 10-minute bind).

Run:  QQ_APP_ID=... QQ_APP_SECRET=... python3 qq_gateway.py
Proxy: honours https_proxy for HTTP; for WS, set QQ_WS_PROXY explicitly
if your egress requires it (websockets proxy support varies by version).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    INBOX_PATH,
    INTENTS_GROUP_AND_C2C,
    MEDIA_DIR,
    get_access_token,
    get_gateway_url,
    load_ack_state,
    load_owner,
    record_ack,
    save_owner,
    send_text,
    write_health,
)

import websockets  # noqa: E402

BIND_WINDOW_PATH = DATA_DIR / "bind_window.txt"
WATCHED_EVENTS = {"C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}

# Code-first fast path (owner directive: code does mechanics, agent thinks).
# Deterministic ping messages are answered by code instantly, no agent wake.
# No auto-ack: owner said meaningless "收到" replies are unnecessary; only
# overall reply speed matters.
PING_WORDS = {"测速", "ping", "Ping", "PING", "测试速度"}


def _code_send(kind: str, target: str, text: str, msg_id: str, conv_key: str, is_ack: bool) -> None:
    try:
        resp = send_text(kind, target, text, msg_id=msg_id, msg_seq=1)
        if is_ack and resp.get("id"):
            record_ack(msg_id, conv_key)
        log(f"code {'ack' if is_ack else 'ping'} sent ok={bool(resp.get('id'))}")
    except Exception as e:  # noqa: BLE001 - ack must never crash the gateway
        log(f"code send failed: {type(e).__name__}: {str(e)[:200]}")


def _code_send_async(kind: str, target: str, text: str, msg_id: str, conv_key: str, is_ack: bool) -> None:
    import threading

    threading.Thread(target=_code_send, args=(kind, target, text, msg_id, conv_key, is_ack), daemon=True).start()


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def bind_window_active() -> bool:
    try:
        ts = float(BIND_WINDOW_PATH.read_text(encoding="utf-8").strip())
        return (time.time() - ts) < 600
    except Exception:
        return False


def _redact_download_error(err: Exception, url: str) -> str:
    """Error text safe to store: never keep the attachment URL/fileid."""
    import re

    text = f"{type(err).__name__}: {err}"
    if url:
        text = text.replace(url, "[attachment-url]")
    # requests errors embed the full path+query (fileid/rkey are credentials):
    # drop every query string and any leftover sensitive params wholesale.
    text = re.sub(r"\?[^\s'\"]+", "?[redacted]", text)
    text = re.sub(r"(fileid|rkey|token|sign)=[^&\s'\"]+", r"\1=[redacted]", text, flags=re.IGNORECASE)
    return text[:200]


def download_attachment(url: str, name_hint: str) -> tuple[str, str, int]:
    """Download one attachment; return (local_path, route, attempts).

    Routes (official-bot attachment URLs are plain HTTPS GETs, cf. botpy /
    botgo SDKs): egress proxy from proxy.env first (this VM must egress via
    egress proxy; direct TLS to the CDN fails here), then one direct
    attempt as a fallback for deployments with direct egress. Bounded
    per-attempt timeouts + backoff so a dead CDN fails over to the hook
    worker's browser route instead of stalling the inbox for minutes.
    On failure the caller keeps the URL + redacted reason in the inbox
    record for that browser fallback (URLs expire: worker must be quick).
    """
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in name_hint if c.isalnum() or c in "._-") or "attachment"
    dest = MEDIA_DIR / f"{int(time.time())}_{safe}"
    part = dest.with_suffix(dest.suffix + ".part")
    import requests

    # (route_name, session_kwargs, timeout)
    plan = [
        ("proxy", {}, (10, 30)),
        ("proxy", {}, (10, 30)),
        ("direct", {"proxies": {"http": None, "https": None}}, (10, 15)),
    ]
    last_err: Exception | None = None
    for idx, (route, kwargs, timeout) in enumerate(plan, start=1):
        try:
            sess = requests.Session()
            if route == "direct":
                sess.trust_env = False
            with sess.get(url, headers={"User-Agent": "qq-muse-bridge/1.0", "Accept": "*/*"},
                          timeout=timeout, stream=True, **kwargs) as resp:
                resp.raise_for_status()
                size = 0
                with part.open("wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            size += len(chunk)
            if size <= 0:
                raise RuntimeError("empty download")
            part.replace(dest)
            log(f"attachment downloaded route={route} attempt={idx} bytes={size}")
            return str(dest), route, idx
        except Exception as e:  # noqa: BLE001
            last_err = e
            part.unlink(missing_ok=True)
            dest.unlink(missing_ok=True)
            log(f"attachment attempt {idx} route={route} failed: {_redact_download_error(e, url)[:160]}")
            if idx < len(plan):
                time.sleep(2)
    raise RuntimeError(_redact_download_error(last_err, url) if last_err else "download failed")


def handle_event(event_type: str, d: dict) -> None:
    author = d.get("author") or {}
    user_openid = author.get("user_openid", "")
    member_openid = author.get("member_openid", "")
    group_openid = d.get("group_openid", "")
    content = d.get("content", "") or ""
    msg_id = d.get("id", "")

    attachments = []
    for att in d.get("attachments") or []:
        entry = dict(att)
        url = att.get("url", "")
        if url:
            try:
                local_path, route, attempts = download_attachment(url, att.get("filename", "file"))
                entry["local_path"] = local_path
                entry["download_route"] = route
                entry["download_attempts"] = attempts
            except Exception as e:  # noqa: BLE001
                # Keep att["url"] (already in entry) + redacted reason so the
                # hook worker can retry via the browser route before expiry.
                entry["download_error"] = str(e)[:200]
                entry["download_attempts"] = 3
                entry["download_failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        attachments.append(entry)

    owner = load_owner()
    wake = False
    if event_type == "C2C_MESSAGE_CREATE":
        if not owner.get("user_openid") and bind_window_active() and user_openid:
            owner = {"user_openid": user_openid, "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            save_owner(owner)
            log(f"owner bound via bind window (openid suffix ...{user_openid[-6:]})")
            wake = True
        elif owner.get("user_openid") and user_openid == owner["user_openid"]:
            wake = True
    elif event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
        # Group wake only for allowlisted groups; member_openid differs from
        # C2C user_openid, so group identity must be allowlisted explicitly
        # in owner.json as {"allow_groups": ["<group_openid>", ...]}.
        allow = set(owner.get("allow_groups") or [])
        wake = group_openid in allow

    # Code-first: deterministic ping -> code replies instantly, agent sleeps.
    handled_by = ""
    if wake and content.strip() in PING_WORDS:
        kind = "group" if event_type.startswith("GROUP") else "c2c"
        target = group_openid if kind == "group" else user_openid
        _code_send_async(kind, target, f"在，代码直回，网关时间 {time.strftime('%H:%M:%S')}", msg_id,
                         f"{kind}:{target}", is_ack=False)
        wake = False
        handled_by = "code:ping"

    record = {
        "event": event_type,
        "id": msg_id,
        "timestamp": d.get("timestamp", ""),
        "user_openid": user_openid,
        "member_openid": member_openid,
        "group_openid": group_openid,
        "content": content,
        "attachments": attachments,
        "wake": wake,
        "handled_by": handled_by,
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "received_epoch": time.time(),
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with INBOX_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    log(f"{event_type} wake={wake} len={len(content)}")


async def run_session() -> None:
    token = get_access_token()
    url = get_gateway_url()
    session_id = ""
    last_seq: int | None = None
    heartbeat_interval = 30.0

    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or None
    async with websockets.connect(url, max_size=8 * 1024 * 1024, proxy=proxy) as ws:
        hello = json.loads(await ws.recv())
        if hello.get("op") == 10:
            heartbeat_interval = float((hello.get("d") or {}).get("heartbeat_interval", 30000)) / 1000.0
        await ws.send(json.dumps({
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": INTENTS_GROUP_AND_C2C,
                "shard": [0, 1],
                "properties": {"$os": "linux", "$browser": "qq-muse-bridge", "$device": "qq-muse-bridge"},
            },
        }))

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(max(heartbeat_interval - 2, 5))
                try:
                    await ws.send(json.dumps({"op": 1, "d": last_seq}))
                except Exception:
                    return

        hb = asyncio.create_task(heartbeat())
        try:
            async for raw in ws:
                payload = json.loads(raw)
                op = payload.get("op")
                if payload.get("s") is not None:
                    last_seq = payload["s"]
                if op == 0:
                    t = payload.get("t", "")
                    d = payload.get("d") or {}
                    if t == "READY":
                        session_id = d.get("session_id", "")
                        bot = (d.get("user") or {}).get("username", "")
                        log(f"READY bot={bot} session={session_id[:8]}...")
                        write_health({"state": "ready", "bot": bot, "session_id": session_id})
                    elif t in WATCHED_EVENTS:
                        # Offload: attachment downloads can take seconds and
                        # must not stall heartbeats / the WS read loop.
                        await asyncio.to_thread(handle_event, t, d)
                    elif t == "RESUMED":
                        log("RESUMED")
                elif op == 7:  # reconnect requested
                    log("server requested reconnect (op 7)")
                    break
                elif op == 9:  # invalid session
                    log("invalid session (op 9), will re-identify")
                    session_id = ""
                    break
        finally:
            hb.cancel()
    # Returning here triggers outer reconnect loop (fresh Identify).
    # Resume (op 6) with session_id+seq can be added once live-tested;
    # fresh Identify is the safe default and matches the 4009 guidance.


async def main() -> None:
    write_health({"state": "starting"})
    backoff = 2.0
    while True:
        try:
            await run_session()
            backoff = 2.0
        except Exception as e:  # noqa: BLE001 - daemon must survive
            log(f"gateway error: {type(e).__name__}: {str(e)[:300]}")
            write_health({"state": "error", "error": str(e)[:300]})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


if __name__ == "__main__":
    asyncio.run(main())
