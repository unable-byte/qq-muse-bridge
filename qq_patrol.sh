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

health_state() {
  python3 - "$HEALTH_JSON" <<'PY' 2>/dev/null || echo "unknown"
import json, sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get("state", "unknown"))
except Exception:
    print("unknown")
PY
}

# A live gateway process: PID file first, pgrep as fallback. The
# bracket trick [q]q_gateway matches "qq_gateway" in other processes'
# command lines but not this script's own text.
gateway_alive() {
  if [[ -f "$PID_FILE" ]]; then
    pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  pgrep -f "[q]q_gateway.py" >/dev/null 2>&1
}

service_active() {
  systemctl is-active --quiet "$SERVICE" 2>/dev/null
}

state="$(health_state)"
if [[ "$state" == "ready" ]] && gateway_alive; then
  echo "ok: gateway ready, process alive"
  exit 0
fi

echo "down: health_state=${state} gateway_alive=$(gateway_alive && echo yes || echo no) service_active=$(service_active && echo yes || echo no) unit_present=$([[ -f "$UNIT_DST" ]] && echo yes || echo no)"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "dry-run: no changes made"
  exit 1
fi

# If a process is somehow alive but unhealthy, stop it by PID file
# only — never pkill -f, which matches the calling shell.
if gateway_alive; then
  if [[ -f "$PID_FILE" ]]; then
    pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
    sleep 2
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
  setsid "$VENV_PY" -u qq_gateway.py > data/gateway.log 2>&1 < /dev/null &
  echo "$!" > "$PID_FILE"
fi

# Verify: gateway writes ready on READY; poll up to ~30s.
for _ in $(seq 1 15); do
  sleep 2
  if [[ "$(health_state)" == "ready" ]] && gateway_alive; then
    echo "recovered: gateway ready, process alive"
    exit 0
  fi
done

echo "fail: gateway did not become ready within 30s (health_state=$(health_state))"
exit 1
