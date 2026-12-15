#!/usr/bin/env bash
# Safe gateway restart: kill by PID file only, then start with nohup.
# Never use `pkill -f qq_gateway.py` — that pattern matches the shell
# running the command and kills the caller as well (this happened
# once already). Usage: qq_restart.sh [--dry-run]
#
# B8: the kill/start section is guarded by data/restart.lock, the
# health file is marked "starting" with a restarted_at timestamp
# before the new gateway starts, and the verify loop requires
# updated_at to be newer than that mark, so a stale "ready" from the
# dead process can never count as a successful restart.
set -u

BRIDGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="${BRIDGE_DIR}/data/gateway.pid"
HEALTH_JSON="${BRIDGE_DIR}/data/health.json"
if [[ -x "${BRIDGE_DIR}/.venv/bin/python" ]]; then
  VENV_PY="${BRIDGE_DIR}/.venv/bin/python"
else
  VENV_PY="python3"
fi

# B8: a PID only counts if its /proc cmdline actually runs the gateway.
pid_is_gateway() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "qq_gateway.py" || return 1
  fi
  return 0
}

# The new gateway inherits this script's proxy environment, and
# qq_common.py lets environment values win over data/proxy.env. If the
# inherited proxy has rotated dead (407, as on 2026-12-14), starting
# the gateway with it would strand it even when proxy.env is valid.
# Validate the inherited candidate with a bounded tunnel check to
# bots.qq.com (any origin HTTP status = tunnel works); if it fails,
# unset the proxy vars so qq_common.py falls back to proxy.env.
# Values are passed via environment only, never printed or sourced.
sanitize_env_proxy() {
  local v cand="" code
  for v in https_proxy HTTPS_PROXY http_proxy HTTP_PROXY all_proxy ALL_PROXY; do
    if [[ -n "${!v:-}" ]]; then
      cand="${!v}"
      break
    fi
  done
  [[ -n "$cand" ]] || return 0
  code="$(env -u all_proxy -u ALL_PROXY -u no_proxy -u NO_PROXY \
    http_proxy="$cand" https_proxy="$cand" \
    HTTP_PROXY="$cand" HTTPS_PROXY="$cand" \
    curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
      https://bots.qq.com/ 2>/dev/null)" || code="000"
  if [[ -z "$code" || "$code" == "000" || "$code" == "407" ]]; then
    echo "note: inherited proxy failed tunnel check; gateway will use data/proxy.env"
    unset http_proxy https_proxy all_proxy no_proxy \
          HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY
  fi
  return 0
}

health_state() {
  python3 -c "import json; print(json.load(open('$HEALTH_JSON')).get('state','unknown'))" 2>/dev/null || echo unknown
}

health_updated_epoch() {
  python3 - "$HEALTH_JSON" <<'PY' 2>/dev/null || echo 0
import json, sys
from datetime import datetime, timezone
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    ts = h.get("updated_at", "")
    print(int(datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()))
except Exception:
    print(0)
PY
}

mark_restarting() {
  python3 - "$HEALTH_JSON" <<'PY'
import json, sys, time
from datetime import datetime, timezone
now = int(time.time())
path = sys.argv[1]
try:
    h = json.load(open(path, encoding="utf-8"))
except Exception:
    h = {}
h["state"] = "starting"
h["restarted_at"] = now
h["updated_at"] = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
tmp = path + ".tmp"
open(tmp, "w", encoding="utf-8").write(json.dumps(h, indent=2))
import os
os.replace(tmp, path)
print(now)
PY
}

if [[ "${1:-}" == "--dry-run" ]]; then
  pid="none"
  [[ -f "$PID_FILE" ]] && pid="$(tr -dc '0-9' < "$PID_FILE" || echo none)"
  if [[ "$pid" == "none" ]]; then
    # Gateway predates the PID-file change (it writes the file only
    # from the next start): report the live process, if any.
    pid="$(pgrep -f "[q]q_gateway.py" | head -n 1 || echo none)"
    echo "dry-run: no PID file (gateway predates it); live process PID ${pid:-none} — stop it by PID, then start a new gateway"
  else
    echo "dry-run: would stop PID ${pid}, then start a new gateway"
  fi
  exit 0
fi

# B8: guard the kill/start section so two concurrent restarts cannot
# start a second gateway.
exec 9>"${BRIDGE_DIR}/data/restart.lock"
if ! flock -n 9; then
  echo "fail: another restart is already in progress"
  exit 1
fi

restarted_at="$(mark_restarting)"

if [[ -f "$PID_FILE" ]]; then
  pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
  if pid_is_gateway "$pid"; then
    echo "stopping gateway PID $pid"
    kill "$pid"
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 1
    done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  else
    echo "no live gateway for PID ${pid:-none} (stale PID file); starting fresh"
  fi
else
  echo "no PID file; checking for a stray gateway process"
  if pgrep -f "[q]q_gateway.py" >/dev/null 2>&1; then
    echo "fail: gateway running but no PID file — refusing to guess which process to kill; inspect ps and stop it by PID"
    exit 1
  fi
fi

cd "$BRIDGE_DIR" || { echo "fail: cannot cd to $BRIDGE_DIR"; exit 1; }
sanitize_env_proxy
setsid "$VENV_PY" -u qq_gateway.py > data/gateway.log 2>&1 < /dev/null 9>&- &
echo "$!" > "$PID_FILE"
echo "started new gateway PID $(cat "$PID_FILE")"

for _ in $(seq 1 15); do
  sleep 2
  if [[ "$(health_state)" == "ready" ]] && [[ "$(health_updated_epoch)" -gt "$restarted_at" ]]; then
    echo "ready: $(tail -n 1 data/gateway.log)"
    exit 0
  fi
done
echo "fail: gateway did not become ready within 30s"
exit 1
