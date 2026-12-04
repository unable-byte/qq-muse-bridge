#!/usr/bin/env bash
# QQ gateway patrol (code-only): success stays silent, failure exits 1.
# Usage:
#   qq_patrol.sh --dry-run   # report only, change nothing
#   qq_patrol.sh             # if down: reinstall unit if missing, restart, verify
# Never prints secrets, tokens, or full openids.
set -u

BRIDGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HEALTH_JSON="${BRIDGE_DIR}/data/health.json"
UNIT_SRC="${BRIDGE_DIR}/systemd/qq-gateway.service"
UNIT_DST="/etc/systemd/system/qq-gateway.service"
SERVICE="qq-gateway.service"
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

service_active() {
  systemctl is-active --quiet "$SERVICE" 2>/dev/null
}

state="$(health_state)"
if [[ "$state" == "ready" ]] && service_active; then
  echo "ok: gateway ready, service active"
  exit 0
fi

echo "down: health_state=${state} service_active=$(service_active && echo yes || echo no) unit_present=$([[ -f "$UNIT_DST" ]] && echo yes || echo no)"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "dry-run: no changes made"
  exit 1
fi

# Recovery: reinstall unit if missing (e.g. /etc reset on VM reboot), then restart.
if [[ ! -f "$UNIT_DST" ]]; then
  cp "$UNIT_SRC" "$UNIT_DST" || { echo "fail: cannot install unit"; exit 1; }
  systemctl daemon-reload || { echo "fail: daemon-reload"; exit 1; }
  systemctl enable "$SERVICE" >/dev/null 2>&1 || true
fi

systemctl restart "$SERVICE" || { echo "fail: restart"; exit 1; }

# Verify: gateway writes ready on READY; poll up to ~30s.
for _ in $(seq 1 15); do
  sleep 2
  if [[ "$(health_state)" == "ready" ]] && service_active; then
    echo "recovered: gateway ready, service active"
    exit 0
  fi
done

echo "fail: gateway did not become ready within 30s (health_state=$(health_state))"
exit 1
