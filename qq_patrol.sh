#!/usr/bin/env bash
# QQ gateway patrol (code-only): success stays silent, failure exits 1.
# Usage:
#   qq_patrol.sh --dry-run   # report only, change nothing
#   qq_patrol.sh             # if down: restart it, verify
# Never prints secrets, tokens, or full openids.
#
# The gateway may run in either of two ways, and this script must not
# confuse them: (a) a systemd service (unit installed in
# /etc/systemd/system), or (b) a nohup process started from the bridge
# directory (PID in data/gateway.pid). Checking only systemd used to
# report a healthy nohup gateway as "down" and then install a unit and
# start a SECOND gateway, duplicating inbox lines and replies. So the
# live process is checked first (PID file, then pgrep with a bracket
# pattern that cannot match this script's own command line); systemd
# is only used when its unit is already installed, and a unit is never
# installed while a gateway process is alive.
#
# B1/B8: health is judged by freshness, not just by the state string.
# The gateway rewrites health.json on every heartbeat, so a "ready"
# file older than ~2 heartbeat intervals means a wedged gateway.
# Before restarting, health is written as "starting" with a
# restarted_at timestamp, and the verify loop requires updated_at to
# be newer than that, so a stale "ready" from the dead process can
# never count as a successful recovery.
set -u

BRIDGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HEALTH_JSON="${BRIDGE_DIR}/data/health.json"
PID_FILE="${BRIDGE_DIR}/data/gateway.pid"
UNIT_SRC="${BRIDGE_DIR}/systemd/qq-gateway.service"
UNIT_DST="/etc/systemd/system/qq-gateway.service"
SERVICE="qq-gateway.service"
if [[ -x "${BRIDGE_DIR}/.venv/bin/python" ]]; then
  VENV_PY="${BRIDGE_DIR}/.venv/bin/python"
else
  VENV_PY="python3"
fi
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

# Prints "<state> <age_secs>" (age -1 when the file is missing/unreadable).
health_state_age() {
  python3 - "$HEALTH_JSON" <<'PY' 2>/dev/null || echo "unknown -1"
import json, sys, time
from datetime import datetime, timezone
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    state = h.get("state", "unknown")
    ts = h.get("updated_at", "")
    age = -1
    if ts:
        age = int(time.time() - datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    print(state, age)
except Exception:
    print("unknown -1")
PY
}

health_state() {
  health_state_age | cut -d' ' -f1
}

health_age() {
  health_state_age | cut -d' ' -f2
}

# Freshness bound: ~2 heartbeat intervals (gateway writes health on
# every heartbeat, typically every ~30s).
FRESH_SECS=120

# B8: a PID only counts if its /proc cmdline actually runs the gateway.
# A reused PID belonging to an unrelated process used to pass kill -0.
pid_is_gateway() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "qq_gateway.py" || return 1
  fi
  return 0
}

# A live gateway process: PID file first, pgrep as fallback. The
# bracket trick [q]q_gateway matches "qq_gateway" in other processes'
# command lines but not this script's own text.
gateway_alive() {
  if [[ -f "$PID_FILE" ]]; then
    pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
    if pid_is_gateway "$pid"; then
      return 0
    fi
  fi
  pgrep -f "[q]q_gateway.py" >/dev/null 2>&1
}

service_active() {
  systemctl is-active --quiet "$SERVICE" 2>/dev/null
}

# A nohup gateway inherits this script's proxy environment, and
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

# Mark a restart in health.json so the verify loop cannot be fooled
# by a stale "ready" from the dead process. Prints restarted_at epoch.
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

# True when health is ready, fresh, and newer than $1 (restarted_at).
health_ready_after() {
  local restarted_at="$1"
  python3 - "$HEALTH_JSON" "$restarted_at" <<'PY' 2>/dev/null | grep -q "^ready$"
import json, sys
from datetime import datetime, timezone
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    if h.get("state") != "ready":
        raise SystemExit(1)
    ts = h.get("updated_at", "")
    upd = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    if upd > float(sys.argv[2]):
        print("ready")
        raise SystemExit(0)
    raise SystemExit(1)
except SystemExit:
    raise
except Exception:
    raise SystemExit(1)
PY
}

state="$(health_state)"
age="$(health_age)"
if [[ "$state" == "ready" ]] && [[ "$age" != "-1" ]] && [[ "$age" -lt "$FRESH_SECS" ]] && gateway_alive; then
  echo "ok: gateway ready, process alive, health age ${age}s"
  exit 0
fi

echo "down: health_state=${state} health_age=${age}s gateway_alive=$(gateway_alive && echo yes || echo no) service_active=$(service_active && echo yes || echo no) unit_present=$([[ -f "$UNIT_DST" ]] && echo yes || echo no)"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "dry-run: no changes made"
  exit 1
fi

# B8: kill/start is guarded by a restart lock so two concurrent
# patrol/restart runs cannot start a second gateway.
exec 9>"${BRIDGE_DIR}/data/restart.lock"
if ! flock -n 9; then
  echo "fail: another restart is already in progress"
  exit 1
fi

restarted_at="$(mark_restarting)"

# If a process is somehow alive but unhealthy, stop it by PID file
# only — never pkill -f, which matches the calling shell.
if gateway_alive; then
  if [[ -f "$PID_FILE" ]]; then
    pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
    if [[ -n "$pid" ]] && pid_is_gateway "$pid"; then
      kill "$pid" 2>/dev/null || true
      # B8: wait up to 10s, then SIGKILL (patrol used to sleep only 2s).
      for _ in $(seq 1 10); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
      done
      kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    fi
  else
    echo "fail: gateway process alive but unhealthy and no PID file; refusing to guess which process to kill"
    exit 1
  fi
fi

# Recovery: systemd if that is how this deployment is supervised,
# otherwise the same nohup method the gateway is started with.
if [[ -f "$UNIT_DST" ]]; then
  systemctl restart "$SERVICE" || { echo "fail: restart"; exit 1; }
else
  cd "$BRIDGE_DIR" || { echo "fail: cannot cd to $BRIDGE_DIR"; exit 1; }
  sanitize_env_proxy
  setsid "$VENV_PY" -u qq_gateway.py > data/gateway.log 2>&1 < /dev/null 9>&- &
  echo "$!" > "$PID_FILE"
fi

# Verify: gateway writes ready on READY; poll up to ~30s. The health
# timestamp must be newer than the restart mark (B8).
for _ in $(seq 1 15); do
  sleep 2
  if health_ready_after "$restarted_at" && gateway_alive; then
    echo "recovered: gateway ready, process alive"
    exit 0
  fi
done

echo "fail: gateway did not become ready within 30s (health_state=$(health_state))"
exit 1
