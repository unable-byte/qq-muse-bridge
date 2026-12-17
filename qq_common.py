"""QQ official bot bridge - shared helpers.

Official route only: QQ Open Platform (q.qq.com) bot, AppID/AppSecret ->
access_token (7200s) -> WebSocket gateway + REST send.
No personal-account protocol, no impersonation.

Credential handling: this module reads QQ_APP_ID / QQ_APP_SECRET from
environment variables injected by the service manager. It never prints
secrets. See README.md for the approved storage discussion.

Changes in this patch (see PATCH_NOTES.md):
- ack_state now expires after 300s (the passive-reply window), not 24h.
  A stale ack entry used to force seq 2 on a later, unrelated retry.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
DEFAULT_API_BASE = "https://api.bot.qq.com"  # unified domain; legacy: https://api.sgroup.qq.com
INTENTS_GROUP_AND_C2C = 1 << 25  # GROUP_AND_C2C_EVENT: C2C_MESSAGE_CREATE + GROUP_AT_MESSAGE_CREATE

# Three-state send contract, borrowed from luolin1028/wechat-clawbot-bridge
# (2026-12-17). A sender may only claim three things about a send:
#   SEND_OK       -- the platform returned a message id: it went out.
#   SEND_NOT_SENT -- the platform (or a local check) rejected it before
#                    accepting: safe to retry, nobody saw it.
#   SEND_UNKNOWN  -- the request left this process but no answer came
#                    back (timeout / transport error / 5xx). Retrying
#                    can duplicate the user's message, so qq_reply.py
#                    settles it instead of resending.
# qq_send.py exits with these codes; qq_reply.py and the gateway code
# path share them instead of treating every failure as "retry".
SEND_OK = 0
SEND_NOT_SENT = 2
SEND_UNKNOWN = 3

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("QQ_BRIDGE_DATA_DIR", str(BASE_DIR / "data")))

# Proxy vars present in the process environment BEFORE _load_proxy_file()
# fills gaps from data/proxy.env. This distinguishes "agent context with
# a fresh working proxy" from "systemd service with no environment proxy
# that only inherited the file's values": only the former may refresh
# the file (see _refresh_proxy_file_from_env), the latter must never
# clear or overwrite it.
_PROXY_ENV_AT_IMPORT = {
    k: v for k, v in os.environ.items()
    if k.lower().endswith("proxy") and v
}
_PROXY_FILE_REFRESHED = False


def _proxy_file_path() -> Path:
    return Path(os.environ.get("QQ_PROXY_FILE", str(DATA_DIR / "proxy.env")))


def _refresh_proxy_file_from_env() -> None:
    """Persist the proven-working environment proxy to data/proxy.env.

    Since 2026-12-14 the watchdog no longer refreshes proxy.env (Hook
    environment proxy credentials are only valid inside the Hook
    context), so the file is maintained from the agent environment.
    But nothing wrote it automatically: after a proxy rotation the
    systemd gateway (no environment proxy, reads the file) could
    restart onto stale values. So: when a process that started with
    an environment proxy gets a normal QQ API response, that proxy
    combination is proven working and is written back atomically
    (mode 600, values never printed), at most once per process, and
    skipped when the file already has identical content. A process
    with no environment proxy at import (systemd) never writes, so
    it cannot clear or overwrite the file with file-sourced values.
    All failures are swallowed: refreshing must never break sending.
    """
    global _PROXY_FILE_REFRESHED
    if _PROXY_FILE_REFRESHED:
        return
    # Hook-context sends (qq_slow_ack.py) must never refresh the file:
    # Hook proxy credentials are only valid inside the Hook context, so
    # persisting them poisons the systemd/agent fallback (2026-12-14).
    if os.environ.get("QQ_NO_PROXY_REFRESH") == "1":
        return
    # Require an actual egress proxy in the original environment, not
    # just NO_PROXY: only then did the successful request prove it.
    if not any(k.lower() in ("http_proxy", "https_proxy", "all_proxy")
               for k in _PROXY_ENV_AT_IMPORT):
        return
    try:
        # Write the effective combination that just worked: environment
        # values win, file-filled gaps included (they were part of the
        # proven combination). Skip anything that would corrupt the
        # KEY=value file format.
        effective = {
            k: v for k, v in os.environ.items()
            if k.lower().endswith("proxy") and v
            and "\n" not in v and "\r" not in v
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
        }
        if not effective:
            return
        content = "".join(f"{k}={effective[k]}\n" for k in sorted(effective))
        path = _proxy_file_path()
        try:
            if path.read_text(encoding="utf-8") == content:
                _PROXY_FILE_REFRESHED = True
                return
        except Exception:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent,
                                   prefix=".proxy.env.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
        _PROXY_FILE_REFRESHED = True
    except Exception:
        pass


def _load_proxy_file() -> None:
    """Fill missing proxy vars from proxy.env literally (no shell).

    Shell `source .env` mangles proxy passwords containing `$` etc. and
    systemd does not inherit the shell proxy env, so the daemon reads
    proxy.env itself. Existing environment values win (setdefault
    semantics, same as _load_env_file): on 2026-12-14 the watchdog
    refreshed proxy.env from a Hook environment whose proxy had rotated
    and returned 407, and because the file used to overwrite the
    environment, even processes with a fresh working proxy in their
    environment were dragged down by the stale file. Now a fresh
    environment proxy wins, and the file only serves processes with no
    proxy in their environment (e.g. the systemd service). Values are
    never printed.
    """
    path = _proxy_file_path()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k.lower().endswith("proxy") and not os.environ.get(k):
                os.environ[k] = v
    except Exception:
        pass


_load_proxy_file()


def _load_env_file() -> None:
    """Fill missing QQ_* vars from the local .env literally (no shell).

    Workers spawned by the hook do not inherit the systemd EnvironmentFile,
    so qq_send.py used to fail with "QQ_APP_ID is not set" and waste a
    retry. Loading here makes every CLI work standalone. Existing env
    values win (setdefault); values are never printed.
    """
    path = Path(os.environ.get("QQ_ENV_FILE", str(BASE_DIR / ".env")))
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k.startswith("QQ_"):
                os.environ.setdefault(k, v)
    except Exception:
        pass


_load_env_file()
INBOX_PATH = DATA_DIR / "inbox.jsonl"
MEDIA_DIR = DATA_DIR / "inbox_media"
OWNER_PATH = DATA_DIR / "owner.json"
PROCESSED_PATH = DATA_DIR / "processed.txt"
HEALTH_PATH = DATA_DIR / "health.json"
TOKEN_CACHE_PATH = DATA_DIR / "token_cache.json"
ACK_STATE_PATH = DATA_DIR / "ack_state.json"
METRICS_PATH = DATA_DIR / "metrics.jsonl"
SEND_JOURNAL_PATH = DATA_DIR / "send_journal.jsonl"
SLOW_ACK_STATE_PATH = DATA_DIR / "slow_ack_state.json"

# Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15): timeout /
# lease constants live in one bridge_config.json shared by claim, reply,
# health, the inbox hook and the slow-ack helper, instead of each file
# hard-coding its own copy and drifting. Missing/invalid values fall back
# to these defaults; numbers are clamped to sane ranges so a typo in the
# config cannot wedge the bridge (e.g. a 0s passive window).
DEFAULT_CONFIG = {
    "passive_window_secs": 300,
    "claim_stale_secs": 180,
    "slow_ack_enabled": True,
    "slow_ack_secs": 60,
    "slow_ack_max_age_secs": 240,
    "slow_ack_text": "正在处理，请稍等一会 ✨",
    "gateway_stale_secs": 60,
    "backlog_expiring_secs": 240,
    "worker_touch_secs": 60,
    "max_claim_lease_secs": 1800,
}
_CONFIG_RANGES = {
    "passive_window_secs": (30, 300),
    "claim_stale_secs": (30, 1800),
    "slow_ack_secs": (10, 240),
    "slow_ack_max_age_secs": (30, 300),
    "gateway_stale_secs": (15, 600),
    "backlog_expiring_secs": (30, 300),
    "worker_touch_secs": (10, 600),
    "max_claim_lease_secs": (60, 7200),
}


def load_bridge_config() -> dict:
    """bridge_config.json merged over DEFAULT_CONFIG (never raises)."""
    cfg = dict(DEFAULT_CONFIG)
    path = Path(os.environ.get("QQ_BRIDGE_CONFIG", str(BASE_DIR / "bridge_config.json")))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key, default in DEFAULT_CONFIG.items():
        value = raw.get(key, default)
        if isinstance(default, bool):
            if isinstance(value, bool):
                cfg[key] = value
        elif isinstance(default, (int, float)):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                lo, hi = _CONFIG_RANGES.get(key, (0, 86400))
                cfg[key] = min(hi, max(lo, value))
        elif isinstance(value, str) and value.strip():
            cfg[key] = value.strip()[:200]
    # The slow ack must fire before its own cutoff, inside the window.
    cfg["slow_ack_max_age_secs"] = max(cfg["slow_ack_max_age_secs"], cfg["slow_ack_secs"])
    cfg["slow_ack_max_age_secs"] = min(cfg["slow_ack_max_age_secs"], cfg["passive_window_secs"])
    return cfg


def config_number(name: str) -> float:
    return float(load_bridge_config()[name])


# Passive replies only live ~5 minutes, so an ack older than that can
# never affect a seq decision again. Pruning to the window (was 24h)
# stops stale entries from forcing seq 2 on a later retry.
ACK_TTL_SECS = config_number("passive_window_secs")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def app_id() -> str:
    v = _env("QQ_APP_ID")
    if not v:
        raise RuntimeError("QQ_APP_ID is not set")
    return v


def app_secret() -> str:
    v = _env("QQ_APP_SECRET")
    if not v:
        raise RuntimeError("QQ_APP_SECRET is not set")
    return v


def api_base() -> str:
    return _env("QQ_API_BASE", DEFAULT_API_BASE).rstrip("/")


_SESSION = None


class TransportError(RuntimeError):
    """The request left this process but no trustworthy answer came back.

    Only this class may be read as "delivery unknown": a missing token or
    a platform 4xx means nothing was accepted, which is safe to retry.
    """


def _get_session():
    # B6: one shared requests.Session instead of a fresh TCP/TLS
    # connection per call. Use requests: urllib can fail with 407
    # behind an authenticated egress proxy; requests handles proxy
    # auth correctly.
    global _SESSION
    if _SESSION is None:
        import requests

        _SESSION = requests.Session()
    return _SESSION


def _http_json(method: str, url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 20.0) -> dict:
    # B6: retry 429/5xx up to 3 times with exponential backoff,
    # respecting Retry-After (capped at 10s). A single transient
    # failure used to lose the reply outright.
    import requests

    hdrs = {"Content-Type": "application/json", **(headers or {})}
    last_exc: Exception | None = None
    resp = None
    for attempt in range(3):
        try:
            resp = _get_session().request(method, url, json=body, headers=hdrs, timeout=timeout)
        except requests.RequestException as e:
            last_exc = e
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
                continue
            # Transport failure after retries: the peer may or may not
            # have received the body. Callers must treat it as unknown.
            raise TransportError(f"{type(e).__name__}: {str(e)[:200]}") from e
        if resp.status_code in (429,) or resp.status_code >= 500:
            if attempt < 2:
                wait = 0.5 * (2 ** attempt)
                try:
                    wait = min(10.0, float(resp.headers.get("Retry-After", wait)))
                except Exception:
                    pass
                time.sleep(wait)
                continue
        break
    if resp is None:
        raise TransportError(f"http request failed: {last_exc}")
    raw = resp.text or ""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        data = {"raw": raw[:500]}
    if resp.status_code >= 400 and isinstance(data, dict) and "status_code" not in data:
        data["status_code"] = resp.status_code
    if resp.status_code < 400:
        # Normal response: the egress proxy combination in effect is
        # proven working, persist it for the systemd gateway. Even a
        # QQ-level error body proves the tunnel; a 407 never gets here.
        # Once per process, failures swallowed inside.
        _refresh_proxy_file_from_env()
    return data if isinstance(data, dict) else {"data": data}


def _load_token_cache() -> dict:
    try:
        return json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_secure(path: Path, text: str) -> None:
    """Write a file atomically with mode 600 from the start (C1).

    The temp file is created with 0o600 before the replace, so the
    secret is never world-readable in a window between replace and
    chmod, and a kill mid-write cannot leave a 0644 file behind.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    tmp.replace(path)


def _save_token_cache(token: str, expires_at: float, app_id_value: str = "") -> None:
    # C3: record which AppID produced this token, so a re-bind to a
    # different bot does not keep using the old bot's token.
    _write_secure(TOKEN_CACHE_PATH, json.dumps(
        {"access_token": token, "expires_at": expires_at, "app_id": app_id_value}))


@contextmanager
def _token_lock():
    """Exclusive lock on the token-cache file (B6).

    Concurrent gateway + reply + worker processes expiring the token
    at the same moment used to all fetch a new one (last writer wins).
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(TOKEN_CACHE_PATH, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def get_access_token(force_refresh: bool = False) -> str:
    """Return a valid access_token, refreshing 60s before expiry. One retry on timeout."""
    now = time.time()
    with _token_lock():
        if not force_refresh:
            cache = _load_token_cache()
            tok = cache.get("access_token", "")
            exp = float(cache.get("expires_at", 0) or 0)
            # C3: a cache entry from a different AppID is a miss.
            cached_app = cache.get("app_id", "")
            if tok and exp - now > 60 and (not cached_app or cached_app == app_id()):
                return tok
        payload = {"appId": app_id(), "clientSecret": app_secret()}
        last_err: Exception | None = None
        for _ in range(2):
            try:
                data = _http_json("POST", TOKEN_URL, payload, timeout=20.0)
                break
            except Exception as e:  # noqa: BLE001 - retry once per spec
                last_err = e
                data = {}
        else:
            raise RuntimeError(f"token request failed: {last_err}")
        tok = data.get("access_token", "")
        if not tok:
            # Do not log secret; surface platform code/message only.
            raise RuntimeError(f"token response missing access_token: code={data.get('code')} message={data.get('message')}")
        expires_in = int(data.get("expires_in", 7200) or 7200)
        _save_token_cache(tok, now + expires_in, app_id())
        return tok


def auth_headers(token: str | None = None) -> dict:
    tok = token or get_access_token()
    return {"Authorization": f"QQBot {tok}", "X-Union-Appid": app_id()}


def api_get(path: str) -> dict:
    return _http_json("GET", f"{api_base()}{path}", None, auth_headers())


def api_post(path: str, body: dict) -> dict:
    return _http_json("POST", f"{api_base()}{path}", body, auth_headers())


def get_gateway_url() -> str:
    # Prefer /gateway/bot (new), fall back to /gateway (legacy docs).
    # B6: keep the original error instead of a generic message.
    last_err: Exception | None = None
    for path in ("/gateway/bot", "/gateway"):
        try:
            data = api_get(path)
            url = data.get("url", "")
            if url:
                return url
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"could not obtain gateway url: {last_err}")


def load_owner() -> dict:
    try:
        return json.loads(OWNER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_owner(owner: dict) -> None:
    _write_secure(OWNER_PATH, json.dumps(owner, ensure_ascii=False, indent=2))


def send_text(kind: str, target: str, content: str, msg_id: str = "", msg_seq: int = 1,
              markdown: bool = False) -> dict:
    """Send a text/markdown message directly (code path, no agent)."""
    path = f"/v2/users/{target}/messages" if kind == "c2c" else f"/v2/groups/{target}/messages"
    body: dict = {"msg_type": 2 if markdown else 0, "content": content, "msg_seq": msg_seq}
    if markdown:
        body["markdown"] = {"content": content}
    if msg_id:
        body["msg_id"] = msg_id
    return api_post(path, body)


def load_ack_state() -> dict:
    try:
        return json.loads(ACK_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def record_ack(msg_id: str, conv_key: str) -> None:
    """Remember that code already acked this msg_id with seq=1."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    state = load_ack_state()
    state[msg_id] = {"seq": 1, "conv": conv_key, "at": time.time()}
    # Keep the file small and, more importantly, only within the
    # passive window: an older ack can never affect a seq decision.
    cutoff = time.time() - ACK_TTL_SECS
    state = {k: v for k, v in state.items() if float(v.get("at", 0)) > cutoff}
    _write_secure(ACK_STATE_PATH, json.dumps(state))


def next_seq_for(msg_id: str) -> int:
    """Agent reply seq: 2 if code acked seq=1 for this msg_id, within the window."""
    if not msg_id:
        return 1
    entry = load_ack_state().get(msg_id)
    if not entry:
        return 1
    if time.time() - float(entry.get("at", 0) or 0) > ACK_TTL_SECS:
        return 1
    return 2


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a completed replace survives a power loss."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except Exception:
        return
    try:
        os.fsync(fd)
    except Exception:
        pass
    finally:
        os.close(fd)


def write_text_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Write a file atomically and durably: tmp -> fsync -> replace -> dir fsync.

    tmp+replace alone only protects readers from a torn read. Without the
    fsync the new content can still be in the page cache when the machine
    dies, and the old content comes back -- a lost watermark replays
    messages that were already answered. Used for processed.txt, health
    and the journal trim.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    _fsync_dir(path.parent)


def append_jsonl_durable(path: Path, record: dict) -> None:
    """Append one JSON line and fsync it before returning.

    The inbox line is the only durable copy of an inbound message (the
    platform never replays), so it must be on disk before the gateway
    moves on: a buffered ``open("a").write()`` can sit in the page cache
    and be lost with the process, and a torn tail line then silently
    skips that message in qq_claim.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def journal_send(outcome: str, seq: int = 0, latency_secs: float | None = None,
                 **extra: object) -> None:
    """Append one send outcome to data/send_journal.jsonl, durably.

    Field names stay the ones qq_reply.py already wrote (at/outcome/seq/
    latency_secs) so old readers keep working; extra fields (phase,
    attempt, channel) are additive. Never raises: journalling must not
    break sending.
    """
    try:
        entry = {"at": round(time.time()), "outcome": str(outcome)[:40],
                 "seq": int(seq or 0),
                 "latency_secs": None if latency_secs is None else round(latency_secs, 1)}
        entry.update({k: v for k, v in extra.items() if v is not None})
        append_jsonl_durable(SEND_JOURNAL_PATH, entry)
        try:
            lines = SEND_JOURNAL_PATH.read_text(encoding="utf-8").splitlines()
            if len(lines) > 1000:
                write_text_atomic(SEND_JOURNAL_PATH, "\n".join(lines[-500:]) + "\n")
        except Exception:
            pass
    except Exception:
        pass


def write_health(state: dict) -> None:
    state = dict(state)
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_text_atomic(HEALTH_PATH, json.dumps(state, ensure_ascii=False, indent=2))
