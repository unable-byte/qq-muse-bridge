#!/usr/bin/env python3
"""QR bind for qq-muse-bridge (official-bot route).

Borrowed from tencent-connect/dsh-qqbot, which does QR binding via
the official Tencent connector:
  @tencent-connect/qqbot-connector@1.2.0, startQrConnect()
  source="qq-muse-bridge" (our source tag, cf. dsh-qqbot's "dsh-qqbot")

Flow:
  1. If .env already has QQ_APP_ID + QQ_APP_SECRET, do nothing.
  2. Ensure the Node connector is installed under qr/ (pinned 1.2.0,
     the version dsh-qqbot 0.5.6 pins in its package.json).
  3. Run qr/qq_qr_bridge.mjs once per attempt. It emits JSON lines:
       {"type":"qr","url":...}  -> render data/qr_bind.png, print URL
       {"type":"expired"}      -> connector auto-refreshes: it creates a
                                  new bind task and emits a fresh QR URL.
                                  This script keeps waiting and re-renders
                                  the PNG; it does NOT exit on expiry.
                                  (Verified in the connector dist:
                                  poll returns expired, loop calls
                                  createBindTask again, 2s poll interval.)
       {"type":"success","appId":...,"appSecret":...,"userOpenid":...}
                                -> write .env (chmod 600), record
                                   data/qr_bind.json WITHOUT the secret,
                                   and pre-bind the scanner as owner
                                   (cf. dsh-qqbot: scanner's userOpenid
                                   is auto-added to the allowlist)
       {"type":"failed","error":...}
  4. After success, the caller still needs to start qq_gateway.py;
     the gateway will then accept the scanner's first private message,
     or owner.json already written here is used directly.

Security notes (same as the rest of this repo):
  - The QR URL is a one-time authorisation link. Treat
    data/qr_bind.png as sensitive: chmod 600, delete it on success
    or expiry, never post it publicly.
  - AppSecret is never printed to stdout/log/chat. Only the AppID
    suffix is shown. .env is chmod 600, data/qr_bind.json and
    data/owner.json contain no secret.
  - Scanning binds an EXISTING bot. It does not create one. Create
    the bot first at https://q.qq.com if you have not.
  - QR codes expire quickly. If it expires, run again for a fresh one.

Usage:
  .venv/bin/python qq_qr_bind.py
  .venv/bin/python qq_qr_bind.py --attempts 3 --source qq-muse-bridge
  .venv/bin/python qq_qr_bind.py --status   # just report .env / QR state
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("QQ_BRIDGE_DATA_DIR", str(BASE_DIR / "data")))
# C8: honour QQ_ENV_FILE, as documented in .env.example (qq_common.py
# already does; this script used to hard-code .env).
ENV_PATH = Path(os.environ.get("QQ_ENV_FILE", str(BASE_DIR / ".env")))
TOKEN_CACHE_PATH = DATA_DIR / "token_cache.json"
QR_DIR = BASE_DIR / "qr"
QR_BRIDGE = QR_DIR / "qq_qr_bridge.mjs"
QR_PNG = DATA_DIR / "qr_bind.png"
QR_STATE = DATA_DIR / "qr_bind.json"
OWNER_PATH = DATA_DIR / "owner.json"

CONNECTOR_PKG = "@tencent-connect/qqbot-connector"
CONNECTOR_VERSION = "1.2.0"  # pinned by dsh-qqbot 0.5.6
MAX_ATTEMPTS = 3


# C8: tolerate "export QQ_APP_ID=..." and spaces around key and "=".
_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _load_env_file() -> dict:
    # C7: a missing file means "no credentials"; an existing file that
    # cannot be read is a loud failure, never an empty file. Treating
    # a read error as empty used to let a re-bind silently overwrite
    # existing credentials and drop unrelated lines.
    out: dict[str, str] = {}
    if not ENV_PATH.exists():
        return out
    try:
        text = ENV_PATH.read_text(encoding="utf-8")
    except Exception as e:
        raise RuntimeError(f"cannot read {ENV_PATH}: {e}")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(stripped)
        if not m:
            continue
        out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


def _has_credentials() -> bool:
    env = _load_env_file()
    return bool(env.get("QQ_APP_ID") and env.get("QQ_APP_SECRET"))


def _write_secure(path: Path, text: str) -> None:
    """Write a file atomically with mode 600 from the start (C1)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    tmp.replace(path)


def _validate_credentials(app_id: str, app_secret: str) -> None:
    """Fail fast at bind time on malformed credentials (C8)."""
    for name, value, min_len in (("QQ_APP_ID", app_id, 5), ("QQ_APP_SECRET", app_secret, 8)):
        if not value or len(value) < min_len or any(c.isspace() for c in value):
            raise RuntimeError(f"invalid {name} from QR bind: refusing to write .env")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise RuntimeError(f"invalid {name} from QR bind: unexpected characters")


def _write_env(app_id: str, app_secret: str) -> None:
    """Write .env atomically, preserving other lines, chmod 600 (C1/C8)."""
    _validate_credentials(app_id, app_secret)
    try:
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    except Exception as e:
        raise RuntimeError(f"cannot read {ENV_PATH}: {e}")
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        m = _ENV_LINE_RE.match(line.strip())
        if m and m.group(1) == "QQ_APP_ID":
            out.append(f"QQ_APP_ID={app_id}")
            seen.add("QQ_APP_ID")
        elif m and m.group(1) == "QQ_APP_SECRET":
            out.append(f"QQ_APP_SECRET={app_secret}")
            seen.add("QQ_APP_SECRET")
        else:
            out.append(line)
    if "QQ_APP_ID" not in seen:
        out.append(f"QQ_APP_ID={app_id}")
    if "QQ_APP_SECRET" not in seen:
        out.append(f"QQ_APP_SECRET={app_secret}")
    if not any((_ENV_LINE_RE.match(l.strip()) or [None, ""])[1] == "QQ_API_BASE" for l in out):
        out.append("QQ_API_BASE=https://api.bot.qq.com")
    # C8: exactly one of each key afterwards, no ambiguous duplicates.
    for key in ("QQ_APP_ID", "QQ_APP_SECRET"):
        count = sum(1 for l in out if (_ENV_LINE_RE.match(l.strip()) or [None, ""])[1] == key)
        if count != 1:
            raise RuntimeError(f".env would contain {count} {key} lines; refusing to write")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _write_secure(ENV_PATH, "\n".join(out) + "\n")


def _render_qr_png(url: str) -> str | None:
    """Render the QR URL to data/qr_bind.png (chmod 600). Returns path or None."""
    try:
        import qrcode  # type: ignore

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        # C1: create the file with mode 600 first; PIL's save() then
        # truncates the existing file and keeps its mode.
        fd = os.open(QR_PNG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        img = qrcode.make(url)
        img.save(str(QR_PNG))
        return str(QR_PNG)
    except Exception as e:
        print(f"QR render failed ({type(e).__name__}: {e}), use the URL below instead", flush=True)
        return None


def _installed_connector_version() -> str:
    """Installed connector version, or '' when absent/unreadable (C6)."""
    try:
        pkg = json.loads((QR_DIR / "node_modules" / "@tencent-connect" / "qqbot-connector" / "package.json").read_text(encoding="utf-8"))
        return str(pkg.get("version", ""))
    except Exception:
        return ""


def _ensure_connector() -> bool:
    """Ensure qr/node_modules/@tencent-connect/qqbot-connector exists (C6).

    An existing install is no longer trusted blindly: its version is
    checked against the pinned 1.2.0 and a mismatch triggers a
    reinstall. With a lockfile present, `npm ci` is used instead of
    `npm install` so the install is reproducible.
    """
    target = QR_DIR / "node_modules" / "@tencent-connect" / "qqbot-connector"
    if target.exists() and _installed_connector_version() == CONNECTOR_VERSION:
        return True
    if target.exists():
        print(f"Installed connector is {_installed_connector_version() or 'unknown'}, expected {CONNECTOR_VERSION}; reinstalling...", flush=True)
    QR_DIR.mkdir(parents=True, exist_ok=True)
    pkg = QR_DIR / "package.json"
    if not pkg.exists():
        pkg.write_text(
            json.dumps(
                {
                    "name": "qq-muse-bridge-qr",
                    "private": True,
                    "type": "module",
                    "dependencies": {CONNECTOR_PKG: CONNECTOR_VERSION},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    lockfile = QR_DIR / "package-lock.json"
    cmd = ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"] if lockfile.exists() else ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"]
    print(f"Installing {CONNECTOR_PKG}@{CONNECTOR_VERSION} (official Tencent connector, as used by dsh-qqbot)...", flush=True)
    result = subprocess.run(
        cmd,
        cwd=str(QR_DIR),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        print("npm install failed:", flush=True)
        print((result.stdout + result.stderr)[-2000:], flush=True)
        return False
    return target.exists() and _installed_connector_version() == CONNECTOR_VERSION


def _run_one_attempt(source: str, timeout: float = 600) -> dict | None:
    """Run the Node bridge once. Returns credentials dict on success, else None.
    Prints QR URL + PNG path as it goes. Raises RuntimeError on hard failure.

    C2: the attempt has an overall deadline (default 10 minutes, the
    same as qq_bind.py's --timeout). Previously the stdout read loop
    could block forever if the connector hung. Lines are read on a
    reader thread and pulled from a queue with a deadline, so the
    attempt always ends. On timeout, or on any exit, the whole Node
    process group is killed (start_new_session=True), so a stray
    connector child cannot keep polling or printing the QR URL after
    the parent has given up. The child also watches for the parent's
    PID, so a killed parent leaves no orphan behind.
    """
    import queue
    import threading

    env = dict(os.environ)
    env["QQ_QR_SOURCE"] = source
    env["QQ_QR_PARENT_PID"] = str(os.getpid())
    proc = subprocess.Popen(
        ["node", str(QR_BRIDGE)],
        cwd=str(QR_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,  # own process group so timeout kill reaches every child
    )
    assert proc.stdout is not None
    lines: queue.Queue = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(raw) for raw in proc.stdout], daemon=True)
    reader.start()
    deadline = time.time() + timeout
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"QR bind timed out after {timeout:.0f}s without completing")
            try:
                raw = lines.get(timeout=min(remaining, 5))
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            line = raw.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                # Node bridge should only emit JSON; surface anything else as-is.
                print(line, flush=True)
                continue
            etype = event.get("type")
            if etype == "qr":
                url = event.get("url", "")
                png = _render_qr_png(url)
                print(json.dumps({
                    "status": "qr_ready",
                    "qr_url": url,
                    "qr_png": png or "",
                    "issued_at": event.get("issued_at", int(time.time())),
                    "note": "手机 QQ 扫码，在打开的页面里选要绑定的机器人并确认。二维码约 3 分钟过期，过期会自动刷新。",
                }, ensure_ascii=False), flush=True)
            elif etype == "expired":
                # Connector auto-refreshes with a fresh QR; keep waiting.
                # The next {"type":"qr"} event will re-render the PNG.
                print(json.dumps({"status": "qr_expired_refreshing", "note": "二维码过期了，正在自动刷新成新的…"}, ensure_ascii=False), flush=True)
                continue
            elif etype == "success":
                return {
                    "appId": event.get("appId", ""),
                    "appSecret": event.get("appSecret", ""),
                    "userOpenid": event.get("userOpenid", ""),
                }
            elif etype == "failed":
                raise RuntimeError(event.get("error", "扫码绑定失败"))
    finally:
        # Kill the whole process group, not just the node process.
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
        # C2: proc.wait() itself can hang on a child that keeps stdout
        # open; bound it as well.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if proc.returncode == 2:
        return None
    if proc.returncode not in (0,):
        raise RuntimeError(f"QR bridge exited with code {proc.returncode}")
    return None


def main() -> int:
    p = argparse.ArgumentParser(description="QR bind an existing QQ official bot")
    p.add_argument("--attempts", type=int, default=MAX_ATTEMPTS)
    p.add_argument("--source", default="qq-muse-bridge")
    p.add_argument("--timeout", type=float, default=600,
                   help="overall deadline per attempt in seconds (default 600, cf. qq_bind.py)")
    p.add_argument("--force", action="store_true",
                   help="allow replacing a different existing owner with the new scanner")
    p.add_argument("--status", action="store_true", help="only report .env / QR state")
    args = p.parse_args()

    if args.status:
        print(json.dumps({
            "env_present": ENV_PATH.exists(),
            "has_credentials": _has_credentials(),
            "qr_png": str(QR_PNG) if QR_PNG.exists() else "",
            "owner_bound": OWNER_PATH.exists(),
        }, ensure_ascii=False, indent=2))
        return 0 if _has_credentials() else 2

    if _has_credentials():
        env = _load_env_file()
        print(json.dumps({
            "status": "already_configured",
            "app_id_suffix": env.get("QQ_APP_ID", "")[-4:],
            "note": ".env 已有凭据，不会覆盖。如需换机器人，先删 .env 里的 QQ_APP_ID / QQ_APP_SECRET 再跑。",
        }, ensure_ascii=False))
        return 0

    if not QR_BRIDGE.exists():
        print(json.dumps({"status": "error", "error": "qr/qq_qr_bridge.mjs missing"}, ensure_ascii=False))
        return 1

    if not _ensure_connector():
        print(json.dumps({"status": "error", "error": "无法安装官方扫码连接器，请检查网络 / npm"}, ensure_ascii=False))
        return 1

    # qrcode (Python) is needed to render the PNG for Muse chat.
    try:
        import qrcode  # noqa: F401
    except Exception:
        print("Installing qrcode[pil] for QR PNG rendering...", flush=True)
        result = subprocess.run(
            # C6: same pinned spec as requirements.txt, not an unpinned install.
            [sys.executable, "-m", "pip", "install", "-q", "qrcode[pil]>=7.4,<8"],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            print(json.dumps({"status": "error", "error": "无法安装 qrcode[pil]，仍可用 URL 扫码"}, ensure_ascii=False))

    # C4: the QR PNG is deleted on EVERY exit path — success, expiry,
    # error, Ctrl-C, SIGTERM. A leftover PNG used to be a reusable
    # one-time authorisation link sitting on disk.
    def _delete_qr_png() -> None:
        try:
            QR_PNG.unlink(missing_ok=True)
        except Exception:
            pass

    def _sig_handler(signum, frame) -> None:
        _delete_qr_png()
        raise KeyboardInterrupt

    old_int = signal.signal(signal.SIGINT, _sig_handler)
    old_term = signal.signal(signal.SIGTERM, _sig_handler)

    last_error = ""
    try:
        for attempt in range(1, args.attempts + 1):
            print(json.dumps({"status": "waiting_for_scan", "attempt": attempt, "max_attempts": args.attempts}, ensure_ascii=False), flush=True)
            try:
                creds = _run_one_attempt(args.source, timeout=args.timeout)
            except (RuntimeError, TimeoutError) as e:
                # C7: a failed attempt is retried up to --attempts with
                # short backoff instead of giving up on the first error.
                last_error = str(e)
                print(json.dumps({"status": "attempt_failed", "attempt": attempt, "error": last_error}, ensure_ascii=False), flush=True)
                if attempt < args.attempts:
                    time.sleep(min(5, 2 ** attempt))
                    continue
                print(json.dumps({"status": "error", "error": last_error}, ensure_ascii=False))
                return 1
            if creds and creds.get("appId") and creds.get("appSecret"):
                _write_env(creds["appId"], creds["appSecret"])
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                _write_secure(QR_STATE, json.dumps({
                    "appId": creds["appId"],
                    "userOpenid": creds.get("userOpenid", ""),
                    "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "source": args.source,
                }, ensure_ascii=False, indent=2))
                # C3: a re-bind invalidates the cached token — the old
                # cache belonged to the previous bot's AppID.
                try:
                    TOKEN_CACHE_PATH.unlink(missing_ok=True)
                except Exception:
                    pass
                owner_pre_bound = False
                # C5: pre-bind the scanner as owner, cf. dsh-qqbot
                # auto-allowlist. An existing different owner is not
                # silently overwritten without --force.
                if creds.get("userOpenid"):
                    existing = {}
                    try:
                        existing = json.loads(OWNER_PATH.read_text(encoding="utf-8"))
                    except Exception:
                        existing = {}
                    old_owner = existing.get("user_openid", "")
                    if old_owner and old_owner != creds["userOpenid"] and not args.force:
                        print(json.dumps({
                            "status": "bound_owner_conflict",
                            "error": "已绑定过另一个 owner，未覆盖。用 --force 才会把 owner 换成这次扫码的人，或用 qq_bind.py 重新绑定。",
                        }, ensure_ascii=False))
                    else:
                        _write_secure(OWNER_PATH, json.dumps({
                            "user_openid": creds["userOpenid"],
                            "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "bound_via": "qr",
                        }, ensure_ascii=False, indent=2))
                        owner_pre_bound = True
                # C5: no scanner openid at all — the bind succeeded but
                # there is no owner; say so instead of silently leaving
                # the bridge ownerless.
                if owner_pre_bound:
                    status, next_step = "bound", "凭据已写入 .env（600）。下一步：.venv/bin/python qq_gateway.py，日志出现 READY 即连通，再用 QQ 给机器人发一条私聊验收。"
                else:
                    status = "bound_no_owner"
                    next_step = "凭据已写入 .env（600），但未拿到扫码人的 openid，未绑定 owner。请运行 .venv/bin/python qq_bind.py 绑定 owner 后再启动网关。"
                print(json.dumps({
                    "status": status,
                    "app_id_suffix": creds["appId"][-4:],
                    "owner_pre_bound": owner_pre_bound,
                    "next": next_step,
                }, ensure_ascii=False))
                return 0
            # Expired: loop for a fresh QR, unless this was the last attempt.
            if attempt < args.attempts:
                print("二维码过期了，正在生成新的…", flush=True)
        print(json.dumps({"status": "error", "error": last_error or "二维码过期，未在有效期内完成扫码，请重新运行"}, ensure_ascii=False))
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "error", "error": "interrupted"}, ensure_ascii=False))
        return 130
    finally:
        _delete_qr_png()
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)


if __name__ == "__main__":
    raise SystemExit(main())
