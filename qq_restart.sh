#!/usr/bin/env bash
# Safe gateway restart: kill by PID file only, then start with nohup.
# Never use `pkill -f qq_gateway.py` — that pattern matches the shell
# running the command and kills the caller as well (this happened
# once already). Usage: qq_restart.sh [--dry-run]
set -u

BRIDGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="${BRIDGE_DIR}/data/gateway.pid"
HEALTH_JSON="${BRIDGE_DIR}/data/health.json"
if [[ -x "${BRIDGE_DIR}/.venv/bin/python" ]]; then
  VENV_PY="${BRIDGE_DIR}/.venv/bin/python"
else
  VENV_PY="python3"
fi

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

if [[ -f "$PID_FILE" ]]; then
  pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "stopping gateway PID $pid"
    kill "$pid"
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 1
    done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  else
    echo "no live gateway for PID ${pid:-none}; starting fresh"
  fi
else
  echo "no PID file; checking for a stray gateway process"
  if pgrep -f "[q]q_gateway.py" >/dev/null 2>&1; then
    echo "fail: gateway running but no PID file — refusing to guess which process to kill; inspect ps and stop it by PID"
    exit 1
  fi
fi

cd "$BRIDGE_DIR" || { echo "fail: cannot cd to $BRIDGE_DIR"; exit 1; }
setsid "$VENV_PY" -u qq_gateway.py > data/gateway.log 2>&1 < /dev/null &
echo "$!" > "$PID_FILE"
echo "started new gateway PID $(cat "$PID_FILE")"

for _ in $(seq 1 15); do
  sleep 2
  state="$(python3 -c "import json; print(json.load(open('$HEALTH_JSON')).get('state','unknown'))" 2>/dev/null || echo unknown)"
  if [[ "$state" == "ready" ]]; then
    echo "ready: $(tail -n 1 data/gateway.log)"
    exit 0
  fi
done
echo "fail: gateway did not become ready within 30s"
exit 1
