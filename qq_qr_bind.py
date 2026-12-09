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
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("QQ_BRIDGE_DATA_DIR", str(BASE_DIR / "data")))
ENV_PATH = BASE_DIR / ".env"
QR_DIR = BASE_DIR / "qr"
QR_BRIDGE = QR_DIR / "qq_qr_bridge.mjs"
QR_PNG = DATA_DIR / "qr_bind.png"
QR_STATE = DATA_DIR / "qr_bind.json"
OWNER_PATH = DATA_DIR / "owner.json"

CONNECTOR_PKG = "@tencent-connect/qqbot-connector"
CONNECTOR_VERSION = "1.2.0"  # pinned by dsh-qqbot 0.5.6
MAX_ATTEMPTS = 3


def _load_env_file() -> dict:
    out: dict[str, str] = {}
    try:
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    except Exception:
        pass
    return out


def _has_credentials() -> bool:
    env = _load_env_file()
    return bool(env.get("QQ_APP_ID") and env.get("QQ_APP_SECRET"))


def _write_env(app_id: str, app_secret: str) -> None:
    """Write .env atomically, preserving other QQ_* lines, chmod 600."""
    lines: list[str] = []
    seen: set[str] = set()
    try:
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    except Exception:
        lines = []
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("QQ_APP_ID="):
            out.append(f"QQ_APP_ID={app_id}")
            seen.add("QQ_APP_ID")
        elif stripped.startswith("QQ_APP_SECRET="):
            out.append(f"QQ_APP_SECRET={app_secret}")
            seen.add("QQ_APP_SECRET")
        else:
            out.append(line)
    if "QQ_APP_ID" not in seen:
        out.append(f"QQ_APP_ID={app_id}")
    if "QQ_APP_SECRET" not in seen:
        out.append(f"QQ_APP_SECRET={app_secret}")
    if not any(l.strip().startswith("QQ_API_BASE=") for l in out):
        out.append("QQ_API_BASE=https://api.bot.qq.com")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ENV_PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    tmp.replace(ENV_PATH)
    try:
        os.chmod(ENV_PATH, 0o600)
    except Exception:
        pass


def _render_qr_png(url: str) -> str | None:
    """Render the QR URL to data/qr_bind.png (chmod 600). Returns path or None."""
    try:
        import qrcode  # type: ignore

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        img = qrcode.make(url)
        img.save(str(QR_PNG))
        try:
            os.chmod(QR_PNG, 0o600)
        except Exception:
            pass
        return str(QR_PNG)
    except Exception as e:
        print(f"QR render failed ({type(e).__name__}: {e}), use the URL below instead", flush=True)
        return None


def _ensure_connector() -> bool:
    """Ensure qr/node_modules/@tencent-connect/qqbot-connector exists."""
    target = QR_DIR / "node_modules" / "@tencent-connect" / "qqbot-connector"
    if target.exists():
        return True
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
    print(f"Installing {CONNECTOR_PKG}@{CONNECTOR_VERSION} (official Tencent connector, as used by dsh-qqbot)...", flush=True)
    result = subprocess.run(
        ["npm", "install", "--no-audit", "--no-fund"],
        cwd=str(QR_DIR),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        print("npm install failed:", flush=True)
        print((result.stdout + result.stderr)[-2000:], flush=True)
        return False
    return target.exists()


def _run_one_attempt(source: str) -> dict | None:
    """Run the Node bridge once. Returns credentials dict on success, else None.
    Prints QR URL + PNG path as it goes. Raises RuntimeError on hard failure.
    """
    env = dict(os.environ)
    env["QQ_QR_SOURCE"] = source
    proc = subprocess.Popen(
        ["node", str(QR_BRIDGE)],
        cwd=str(QR_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    for raw in proc.stdout:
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
            proc.wait(timeout=10)
            return {
                "appId": event.get("appId", ""),
                "appSecret": event.get("appSecret", ""),
                "userOpenid": event.get("userOpenid", ""),
            }
        elif etype == "failed":
            proc.wait(timeout=10)
            raise RuntimeError(event.get("error", "扫码绑定失败"))
    proc.wait(timeout=10)
    if proc.returncode == 2:
        return None
    if proc.returncode not in (0,):
        raise RuntimeError(f"QR bridge exited with code {proc.returncode}")
    return None


def main() -> int:
    p = argparse.ArgumentParser(description="QR bind an existing QQ official bot")
    p.add_argument("--attempts", type=int, default=MAX_ATTEMPTS)
    p.add_argument("--source", default="qq-muse-bridge")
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
            [sys.executable, "-m", "pip", "install", "-q", "qrcode[pil]"],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            print(json.dumps({"status": "error", "error": "无法安装 qrcode[pil]，仍可用 URL 扫码"}, ensure_ascii=False))

    last_error = ""
    for attempt in range(1, args.attempts + 1):
        print(json.dumps({"status": "waiting_for_scan", "attempt": attempt, "max_attempts": args.attempts}, ensure_ascii=False), flush=True)
        try:
            creds = _run_one_attempt(args.source)
        except RuntimeError as e:
            last_error = str(e)
            print(json.dumps({"status": "error", "error": last_error}, ensure_ascii=False), flush=True)
            return 1
        if creds and creds.get("appId") and creds.get("appSecret"):
            _write_env(creds["appId"], creds["appSecret"])
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            QR_STATE.write_text(json.dumps({
                "appId": creds["appId"],
                "userOpenid": creds.get("userOpenid", ""),
                "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": args.source,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(QR_STATE, 0o600)
            except Exception:
                pass
            # Pre-bind the scanner as owner, cf. dsh-qqbot auto-allowlist.
            if creds.get("userOpenid"):
                tmp = OWNER_PATH.with_suffix(".tmp")
                tmp.write_text(json.dumps({
                    "user_openid": creds["userOpenid"],
                    "bound_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "bound_via": "qr",
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(OWNER_PATH)
                try:
                    os.chmod(OWNER_PATH, 0o600)
                except Exception:
                    pass
            # QR URL is one-time: delete the PNG so it cannot be reused.
            QR_PNG.unlink(missing_ok=True)
            print(json.dumps({
                "status": "bound",
                "app_id_suffix": creds["appId"][-4:],
                "owner_pre_bound": bool(creds.get("userOpenid")),
                "next": "凭据已写入 .env（600）。下一步：.venv/bin/python qq_gateway.py，日志出现 READY 即连通，再用 QQ 给机器人发一条私聊验收。",
            }, ensure_ascii=False))
            return 0
        # Expired: loop for a fresh QR, unless this was the last attempt.
        if attempt < args.attempts:
            print("二维码过期了，正在生成新的…", flush=True)
    print(json.dumps({"status": "error", "error": last_error or "二维码过期，未在有效期内完成扫码，请重新运行"}, ensure_ascii=False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
