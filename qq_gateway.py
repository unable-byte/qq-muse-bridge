#!/usr/bin/env python3
"""QQ official bot WebSocket gateway daemon.

Flow: access_token -> gateway url -> WS Hello(op10) -> Identify(op2,
intents=1<<25) -> Ready -> heartbeat(op1) + dispatch(op0). Reconnect
tries Resume(op6, session_id+seq) first; if the server rejects the
session (op 9 / invalid session) the next attempt falls back to a
fresh Identify. Messages received while this process is offline are
NOT replayed by the platform, so run it as a supervised always-on
service.

Each C2C / group event is appended as one JSON line to inbox.jsonl.
Attachments are downloaded immediately (URLs expire). Only the bound
owner's C2C messages are marked wake=true; others are logged with
wake=false and must never wake the agent. Owner binding: if no owner is
bound and QQ_BIND_WINDOW_FILE exists and is fresh (<600s), the first C2C
sender becomes the owner (mirrors the WeChat bridge's 10-minute bind).

Run:  QQ_APP_ID=... QQ_APP_SECRET=... python3 qq_gateway.py
Proxy: honours https_proxy for HTTP; for WS, set QQ_WS_PROXY explicitly
if your egress requires it (websockets proxy support varies by version).

Changes in this patch (see PATCH_NOTES.md):
- Resume (op 6) on reconnect, with fresh-Identify fallback.
- The daemon writes data/gateway.pid on startup (qq_restart.sh uses it).
- Attachment records no longer store the QQ CDN download URL
  (fileid/rkey/token/sign are temporary credentials); only
  url_present + filename/mime/size/local_path/route/attempts are kept.
- Mime falls back to the filename extension when content_type is
  generic ("file" / empty / octet-stream).
- Attachment downloads abort above 50 MB instead of filling the disk.
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import (  # noqa: E402
    DATA_DIR,
    HEALTH_PATH,
    INBOX_PATH,
    INTENTS_GROUP_AND_C2C,
    MEDIA_DIR,
    append_jsonl_durable,
    get_access_token,
    get_gateway_url,
    journal_send,
    load_ack_state,
    load_owner,
    record_ack,
    save_owner,
    send_text,
    write_health,
)

import websockets  # noqa: E402

BIND_WINDOW_PATH = DATA_DIR / "bind_window.txt"
PID_PATH = DATA_DIR / "gateway.pid"
WATCHED_EVENTS = {"C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"}

# Streaming cap for one attachment download. Above this, abort honestly
# instead of filling the disk; QQ images/files in normal use are far
# smaller. This is a safety cap, not a verified platform limit.
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024

# Code-first fast path: deterministic ping messages are answered by code
# instantly, no agent wake.
# No auto-ack: meaningless "收到" replies are unnecessary; only overall
# reply speed matters.
PING_WORDS = {"测速", "ping", "Ping", "PING", "测试速度"}


def _code_send(kind: str, target: str, text: str, msg_id: str, conv_key: str, is_ack: bool) -> None:
    """Send a code-path reply under the shared three-state contract.

    The old version logged any failure and returned: the user got no
    reply, and nothing recorded whether it might actually have gone
    out. Now a definite rejection is retried once, an unknown outcome
    (transport error / timeout: the request may have reached QQ) is
    journalled and never retried -- a resend would duplicate the
    reply -- and every attempt lands in send_journal.jsonl.
    """
    label = "ack" if is_ack else "ping"
    for attempt in (1, 2):
        started = time.time()
        try:
            resp = send_text(kind, target, text, msg_id=msg_id, msg_seq=1)
        except Exception as e:  # noqa: BLE001 - ack must never crash the gateway
            journal_send("unknown", 1, time.time() - started,
                         channel="code", attempt=attempt)
            log(f"code {label} unknown: {type(e).__name__}: {str(e)[:200]}")
            return
        if resp.get("id"):
            if is_ack:
                record_ack(msg_id, conv_key)
            journal_send("sent", 1, time.time() - started, channel="code", attempt=attempt)
            log(f"code {label} sent ok=True")
            return
        journal_send("not_sent", 1, time.time() - started, channel="code", attempt=attempt)
        log(f"code {label} rejected code={resp.get('code')} message={str(resp.get('message'))[:120]}")
        if attempt == 1:
            time.sleep(1)
    log(f"code {label} gave up after 2 attempts")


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
    text = f"{type(err).__name__}: {err}"
    if url:
        text = text.replace(url, "[attachment-url]")
    # requests errors embed the full path+query (fileid/rkey are credentials):
    # drop every query string and any leftover sensitive params wholesale.
    text = re.sub(r"\?[^\s'\"]+", "?[redacted]", text)
    text = re.sub(r"(fileid|rkey|token|sign)=[^&\s'\"]+", r"\1=[redacted]", text, flags=re.IGNORECASE)
    return text[:200]


def download_attachment(url: str, name_hint: str, msg_id: str = "") -> tuple[str, str, int, int]:
    """Download one attachment; return (local_path, route, attempts, bytes).

    Routes (official-bot attachment URLs are plain HTTPS GETs, cf. botpy /
    botgo SDKs): egress proxy from proxy.env first, then one direct
    attempt as a fallback for deployments with direct egress. Bounded
    per-attempt timeouts + backoff so a dead CDN fails over instead of
    stalling the inbox for minutes. Downloads over MAX_DOWNLOAD_BYTES
    are aborted and the partial file is cleaned up.
    """
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in name_hint if c.isalnum() or c in "._-") or "attachment"
    # B3: the filename carries the message id (or a uuid), not just the
    # second: two attachments with the same name in the same second
    # used to collide on the same path and overwrite each other.
    tag = (msg_id or "")[-8:] or uuid.uuid4().hex[:8]
    dest = MEDIA_DIR / f"{int(time.time())}_{tag}_{safe}"
    part = dest.with_suffix(dest.suffix + ".part")
    import requests

    # B7: proxy once, then direct. The old plan tried proxy twice with
    # identical settings, wasting ~32s on a dead proxy before the
    # direct fallback was even tried. One Session is reused across
    # attempts instead of a fresh one per attempt.
    plan = [
        ("proxy", {}, (10, 30)),
        ("direct", {"proxies": {"http": None, "https": None}}, (10, 15)),
    ]
    sess = requests.Session()
    last_err: Exception | None = None
    for idx, (route, kwargs, timeout) in enumerate(plan, start=1):
        try:
            sess.trust_env = route != "direct"
            with sess.get(url, headers={"User-Agent": "qq-muse-bridge/1.0", "Accept": "*/*"},
                          timeout=timeout, stream=True, **kwargs) as resp:
                resp.raise_for_status()
                size = 0
                with part.open("wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            size += len(chunk)
                            if size > MAX_DOWNLOAD_BYTES:
                                raise RuntimeError(
                                    f"attachment over {MAX_DOWNLOAD_BYTES} bytes, aborted")
                            f.write(chunk)
            if size <= 0:
                raise RuntimeError("empty download")
            part.replace(dest)
            log(f"attachment downloaded route={route} attempt={idx} bytes={size}")
            return str(dest), route, idx, size
        except Exception as e:  # noqa: BLE001
            last_err = e
            part.unlink(missing_ok=True)
            dest.unlink(missing_ok=True)
            log(f"attachment attempt {idx} route={route} failed: {_redact_download_error(e, url)[:160]}")
            if idx < len(plan):
                time.sleep(2)
    raise RuntimeError(_redact_download_error(last_err, url) if last_err else "download failed")


# B3: bounded seen-set for platform redeliveries (msg_id -> expiry).
# A redelivery used to re-send the ping reply and re-append the inbox
# line. Guarded by a lock: handle_event runs in worker threads.
#
# Reservation vs. commit: a msg_id is only remembered as "seen" after
# its inbox line is durably on disk. The old code marked it up-front,
# so an append that failed (disk full, killed mid-download) lost the
# message for good -- the platform's redelivery was then dropped as a
# duplicate. _abort_seen() releases the reservation when processing
# fails, so the redelivery still gets through.
_seen_lock = threading.Lock()
_seen_ids: dict[str, float] = {}
_inflight: set[str] = set()


def _is_duplicate(msg_id: str) -> bool:
    """Reserve msg_id, or report True if it is in flight / already seen."""
    if not msg_id:
        return False
    now = time.time()
    with _seen_lock:
        for k in [k for k, v in _seen_ids.items() if v < now]:
            del _seen_ids[k]
        if msg_id in _seen_ids or msg_id in _inflight:
            return True
        if len(_seen_ids) >= 1000:
            oldest = min(_seen_ids, key=_seen_ids.get)
            del _seen_ids[oldest]
        _inflight.add(msg_id)
        return False


def _commit_seen(msg_id: str) -> None:
    """The inbox line is durable: remember the id for the passive window."""
    if not msg_id:
        return
    with _seen_lock:
        _inflight.discard(msg_id)
        _seen_ids[msg_id] = time.time() + 300  # TTL matches the passive window


def _abort_seen(msg_id: str) -> None:
    """Processing failed before the line was durable: allow the redelivery."""
    if not msg_id:
        return
    with _seen_lock:
        _inflight.discard(msg_id)


def handle_event(event_type: str, d: dict) -> None:
    """Handle one dispatched event; the inbox line must land on disk.

    Order matters: the record is appended durably BEFORE the id is
    remembered as seen, and before the code-path ping reply goes out.
    """
    msg_id = d.get("id", "")
    if _is_duplicate(msg_id):
        log(f"duplicate event skipped id=...{str(msg_id)[-8:]}")
        return
    try:
        _handle_event_inner(event_type, d)
    except Exception:
        _abort_seen(msg_id)
        raise
    _commit_seen(msg_id)


def _handle_event_inner(event_type: str, d: dict) -> None:
    author = d.get("author") or {}
    user_openid = author.get("user_openid", "")
    member_openid = author.get("member_openid", "")
    group_openid = d.get("group_openid", "")
    content = d.get("content", "") or ""
    msg_id = d.get("id", "")

    attachments = []
    for att in d.get("attachments") or []:
        entry = dict(att)
        # Never store the download URL: QQ CDN URLs carry temporary
        # credentials (fileid/rkey/token/sign) in the query string.
        # Keep only the fact that a URL was present, plus metadata.
        url = entry.pop("url", "") or ""
        entry["url_present"] = bool(url)
        filename = att.get("filename", "") or "file"
        entry["filename"] = filename
        # QQ sometimes sends a generic content_type like "file"; in that
        # case fall back to the filename extension, so a .png is recorded
        # as image/png instead of "file".
        ctype = (att.get("content_type", "") or "").strip().lower()
        if ctype in ("", "file", "application/octet-stream"):
            ctype = ""
        entry["mime"] = ctype or mimetypes.guess_type(filename)[0] or ""
        if att.get("size"):
            try:
                entry["size"] = int(att["size"])
            except Exception:
                pass
        if url:
            try:
                local_path, route, attempts, size = download_attachment(url, filename, msg_id)
                entry["local_path"] = local_path
                entry["download_route"] = route
                entry["download_attempts"] = attempts
                entry["size"] = size
                try:
                    entry["size"] = Path(local_path).stat().st_size
                except Exception:
                    pass
            except Exception as e:  # noqa: BLE001
                # No URL is stored (see above); keep only the redacted
                # reason so a worker can note the failure honestly.
                entry["download_error"] = str(e)[:200]
                entry["download_attempts"] = 2  # plan length after B7
                entry["download_failed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        else:
            entry["download_error"] = "no url in attachment"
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
    # The actual send is deferred until after the inbox append: replying
    # to a message that then failed to reach the inbox would leave the
    # user answered and the bridge with no record of the message.
    handled_by = ""
    ping_args: tuple | None = None
    if wake and content.strip() in PING_WORDS:
        kind = "group" if event_type.startswith("GROUP") else "c2c"
        target = group_openid if kind == "group" else user_openid
        ping_args = (kind, target, f"在，代码直回，网关时间 {time.strftime('%H:%M:%S')}", msg_id,
                     f"{kind}:{target}", False)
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
    # fsync before returning: this line is the only copy of the message
    # that will ever exist (the platform does not replay).
    append_jsonl_durable(INBOX_PATH, record)
    log(f"{event_type} wake={wake} len={len(content)}")
    if ping_args is not None:
        _code_send_async(*ping_args)


class AckTracker:
    """Heartbeat ping/ACK bookkeeping for one WebSocket session.

    Sending op1 and never looking at the op11 ACK is how a half-dead
    socket keeps looking healthy: the TCP connection is still open, the
    server just stopped delivering, no frame ever arrives, and the
    watchdog only fires after two intervals while messages pile up on
    a side that will never replay them. The heartbeat loop pings, then
    waits for an ACK; a ping that stays unacknowledged past two
    intervals tears the session down into a Resume.
    """

    def __init__(self, interval: float, started: float) -> None:
        self.interval = interval
        self.started = started
        self.last_ping: float | None = None
        self.last_ack: float | None = None
        self.acked_since_ping = True

    def ping_sent(self, now: float) -> None:
        self.last_ping = now
        self.acked_since_ping = False

    def ack_received(self, now: float) -> None:
        self.last_ack = now
        self.acked_since_ping = True

    def deadline(self) -> float:
        """Seconds after the ping at which the ACK is considered lost."""
        return (self.last_ping if self.last_ping is not None else self.started) + self.interval * 2

    def overdue(self, now: float) -> bool:
        """True when the last ping went unacknowledged past two intervals."""
        return self.last_ping is not None and not self.acked_since_ping and now > self.deadline()


async def run_session(session_id: str, last_seq: int | None) -> tuple[str, int | None]:
    """One WebSocket session. Returns (session_id, last_seq) for resume.

    Resume (op 6) is tried first when a previous session_id exists; if
    the server rejects it (op 9 / invalid session) the caller clears
    session_id and the next attempt does a fresh Identify (op 2).

    B1: health is rewritten on every heartbeat and every dispatch
    (throttled to 10s), with last_seq and last_dispatch_at, so a
    wedged gateway no longer looks "ready" forever.
    B3: events flow through a single asyncio.Queue, so inbox order
    matches arrival order instead of thread scheduling.
    B4: connect and Hello have 15s timeouts, and a watchdog breaks
    the session if no frame arrives for ~2x the heartbeat interval.
    B5: a failed heartbeat logs, sets hb_failed, and the read loop
    breaks so the session resumes instead of waiting to time out.
    """
    token = get_access_token()
    url = get_gateway_url()
    heartbeat_interval = 30.0
    hb_failed = asyncio.Event()
    ack_event = asyncio.Event()
    ack_tracker = AckTracker(heartbeat_interval, time.monotonic())
    health: dict = {"bot": "", "session_id": session_id, "last_seq": last_seq,
                    "last_dispatch_at": None, "last_ack_at": None}
    # A resumed session never sees READY, so the bot name must survive
    # across run_session calls; otherwise touch_health() no-ops (bot
    # empty) and health.json goes stale while the WS is actually alive.
    try:
        _prev_bot = json.loads(HEALTH_PATH.read_text(encoding="utf-8")).get("bot", "")
        if isinstance(_prev_bot, str) and _prev_bot:
            health["bot"] = _prev_bot
    except Exception:
        pass
    last_health_write = 0.0

    def touch_health(force: bool = False) -> None:
        nonlocal last_health_write
        if not health["bot"]:
            return
        now = time.monotonic()
        if not force and now - last_health_write < 10:
            return
        last_health_write = now
        write_health({"state": "ready", "bot": health["bot"],
                      "session_id": health["session_id"],
                      "last_seq": health["last_seq"],
                      "last_dispatch_at": health["last_dispatch_at"],
                      "last_ack_at": health["last_ack_at"]})

    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or None
    # B4: open_timeout so a handshake that never completes cannot hang.
    async with websockets.connect(url, max_size=8 * 1024 * 1024, proxy=proxy,
                                  open_timeout=15) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if hello.get("op") == 10:
            heartbeat_interval = float((hello.get("d") or {}).get("heartbeat_interval", 30000)) / 1000.0
        ack_tracker.interval = heartbeat_interval
        watchdog = max(heartbeat_interval * 2, 30.0)

        if session_id:
            await ws.send(json.dumps({
                "op": 6,
                "d": {"token": f"QQBot {token}", "session_id": session_id, "seq": last_seq},
            }))
        else:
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
                ack_event.clear()
                ack_tracker.ping_sent(time.monotonic())
                try:
                    await ws.send(json.dumps({"op": 1, "d": last_seq}))
                except Exception as e:  # noqa: BLE001 - B5: log, signal, stop
                    log(f"heartbeat failed: {type(e).__name__}: {str(e)[:200]}")
                    hb_failed.set()
                    return
                # Never treat "the bytes went into the socket" as proof of
                # life. Wait for op11; a session that stops ACKing is
                # half-dead and must Resume instead of silently missing
                # every message until the TCP stack notices.
                wait_s = max(ack_tracker.deadline() - time.monotonic(), 0.1)
                try:
                    await asyncio.wait_for(ack_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    ack_event.clear()
                    if ack_tracker.overdue(time.monotonic()):
                        log(f"heartbeat: no op11 ACK within {wait_s:.0f}s, reconnecting")
                        hb_failed.set()
                        return
                    continue
                touch_health()

        async def consume(queue: asyncio.Queue) -> None:
            while True:
                t, d = await queue.get()
                try:
                    await asyncio.to_thread(handle_event, t, d)
                    health["last_dispatch_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    touch_health()
                except Exception as e:  # noqa: BLE001 - one bad event must not kill the queue
                    log(f"dispatch failed: {type(e).__name__}: {str(e)[:200]}")
                finally:
                    queue.task_done()

        hb = asyncio.create_task(heartbeat())
        queue: asyncio.Queue = asyncio.Queue()
        consumer = asyncio.create_task(consume(queue))
        try:
            while True:
                if hb_failed.is_set() or hb.done():
                    log("heartbeat task ended, reconnecting")
                    break
                if consumer.done():
                    # The consumer exited: nothing drains the queue any
                    # more, so events would silently pile up unseen.
                    log("dispatch consumer ended, reconnecting")
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=watchdog)
                except asyncio.TimeoutError:
                    log(f"watchdog: no frame for {watchdog:.0f}s, reconnecting")
                    break
                except websockets.exceptions.ConnectionClosed:
                    log("websocket closed by server")
                    break
                payload = json.loads(raw)
                op = payload.get("op")
                if payload.get("s") is not None:
                    last_seq = payload["s"]
                    health["last_seq"] = last_seq
                if op == 0:
                    t = payload.get("t", "")
                    d = payload.get("d") or {}
                    if t == "READY":
                        session_id = d.get("session_id", "")
                        bot = (d.get("user") or {}).get("username", "")
                        health["bot"] = bot
                        health["session_id"] = session_id
                        log(f"READY bot={bot} session={session_id[:8]}...")
                        touch_health(force=True)
                    elif t in WATCHED_EVENTS:
                        # Queue: attachment downloads can take seconds and
                        # must not stall heartbeats / the WS read loop.
                        queue.put_nowait((t, d))
                    elif t == "RESUMED":
                        log("RESUMED")
                        touch_health(force=True)
                elif op == 11:  # heartbeat ACK
                    ack_tracker.ack_received(time.monotonic())
                    health["last_ack_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    ack_event.set()
                    touch_health()
                elif op == 7:  # reconnect requested
                    log("server requested reconnect (op 7)")
                    break
                elif op == 9:  # invalid session
                    log("invalid session (op 9), will re-identify")
                    session_id = ""
                    break
        finally:
            hb.cancel()
            # Events already accepted must reach the inbox before the
            # session ends: the platform does not redeliver, so cancelling
            # the consumer outright dropped every queued message on op7 /
            # op9 / watchdog reconnects.
            try:
                await asyncio.wait_for(queue.join(), timeout=20)
            except asyncio.TimeoutError:
                log(f"queue drain timed out, {queue.qsize()} event(s) unprocessed")
            consumer.cancel()
    return session_id, last_seq


async def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    # PID file: the safe way to find/kill this daemon. Never use
    # `pkill -f qq_gateway.py` — that pattern matches the shell that
    # runs it and kills the caller too.
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    write_health({"state": "starting"})
    backoff = 2.0
    session_id = ""
    last_seq: int | None = None
    while True:
        # B2: a clean return (op 7 / op 9 / server close) also backs
        # off. Previously it reset the backoff and looped immediately,
        # so a server that kept closing the session caused a reconnect
        # storm with a token fetch on every loop.
        session_start = time.monotonic()
        try:
            session_id, last_seq = await run_session(session_id, last_seq)
            uptime = time.monotonic() - session_start
            if uptime < 60:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
            else:
                backoff = 2.0
        except Exception as e:  # noqa: BLE001 - daemon must survive
            log(f"gateway error: {type(e).__name__}: {str(e)[:300]}")
            write_health({"state": "error", "error": str(e)[:300]})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


if __name__ == "__main__":
    asyncio.run(main())
