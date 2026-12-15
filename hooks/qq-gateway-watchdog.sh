#!/usr/bin/env bash
# QQ gateway watchdog hook (Muse hook): pure-code self-heal for the
# systemd deployment, silent on success. Polls every 60s:
#   1. Refresh data/proxy.env from this process's own proxy env vars
#      (mode 600, values never printed). systemd does not inherit the
#      shell proxy, and the proxy may rotate; qq_common.py loads
#      data/proxy.env itself at gateway start. If no proxy vars are in
#      the environment, the existing file is left untouched. A changed
#      candidate is validated first (bounded request through it to
#      https://bots.qq.com/; any origin HTTP status means the tunnel
#      works, 407/connect failure means it does not): on 2026-12-14
#      this Hook's environment carried a rotated, 407-dead proxy and
#      blindly overwriting proxy.env with it broke QQ sending, so an
#      unvalidated candidate never replaces the existing file.
#      Live recheck 2026-12-14 proved even that is not enough: the
#      Hook environment's proxy credentials pass the tunnel check
#      inside the Hook context but are dead from the agent/systemd
#      context (same proxy host/port, different credentials), so a
#      refreshed file still poisoned proxy.env. Refresh is therefore
#      OFF by default; set QQ_WATCHDOG_REFRESH_PROXY=1 only on a host
#      where Hook-context credentials are known to work for systemd.
#      proxy.env is maintained from the agent environment instead.
#   2. If the systemd unit file is missing (environment refresh wipes
#      /etc) or the service is not active, render the unit template,
#      install it, daemon-reload, and enable it.
#   3. Anti-double-start: a second gateway would duplicate inbox lines
#      and replies. If a gateway process is already running (PID file
#      + cmdline check, pgrep fallback) the unit is installed/enabled
#      only — never started. `enable --now` runs only when no gateway
#      process exists. (If patrol revived a nohup gateway first, the
#      enabled unit takes over on its next restart via qq_patrol.sh.)
#   4. Healthy (service active, or a gateway process already running)
#      -> silent. Self-heal failure -> wake on first failure, repeats
#      throttled to once per 10 minutes.
# Never prints secrets/tokens/proxy values/openids.
# Requires the Muse hook runtime (silent/wake/log/state helpers).
# Set QQ_BRIDGE_DIR to your deployment path (default:
# ~/workspace/qq-muse-bridge).
set -u
source "${HOME}/hooks/runtime/hatch_hook_runtime.sh"

BRIDGE_DIR="${QQ_BRIDGE_DIR:-${HOME}/workspace/qq-muse-bridge}"
UNIT_SRC="${BRIDGE_DIR}/systemd/qq-gateway.service"
UNIT_DST="/etc/systemd/system/qq-gateway.service"
SERVICE="qq-gateway.service"
PID_FILE="${BRIDGE_DIR}/data/gateway.pid"
HEALTH_JSON="${BRIDGE_DIR}/data/health.json"
PROXY_FILE="${BRIDGE_DIR}/data/proxy.env"
DRY_RUN=0
[[ "${HATCH_HOOK_DRY_RUN:-0}" == "1" ]] && DRY_RUN=1

fail_wake() {
  # $1 = plain-language failure summary (no secrets).
  local msg="$1"
  if [[ "$DRY_RUN" == "1" ]]; then
    log "watchdog dry-run failure" "$(jq -cn --arg m "$msg" '{message:$m}')"
    silent "dry-run watchdog would wake: $msg"
  fi
  local now state last_at
  now=$(date +%s)
  state=$(hook_state_get)
  last_at=$(printf '%s' "$state" | jq -r '.last_fail_wake_at // 0')
  if [[ $((now - last_at)) -lt 600 ]]; then
    log "watchdog fail throttled" "$(jq -cn --arg m "$msg" '{message:$m}')"
    silent "watchdog failed but wake throttled: $msg"
  fi
  hook_state_set "$(jq -cn --argjson at "$now" '{last_fail_wake_at:$at}')"
  wake "qq gateway watchdog self-heal failed" "$(jq -cn --arg m "$msg" '{message:$m}')"
}

# --- 1. Refresh data/proxy.env from our own environment (600). ---
# True when the proxy in $1 can tunnel to bots.qq.com. The candidate is
# passed to curl via environment variables only (never printed, never
# shell-sourced, so `$` etc. in passwords are safe). Any origin HTTP
# status counts as a working tunnel; 407 (proxy auth rejected) or a
# connect failure (000) counts as dead.
proxy_candidate_works() {
  local cand="$1" code
  [[ -n "$cand" ]] || return 1
  code="$(env -u all_proxy -u ALL_PROXY -u no_proxy -u NO_PROXY \
    http_proxy="$cand" https_proxy="$cand" \
    HTTP_PROXY="$cand" HTTPS_PROXY="$cand" \
    curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
      https://bots.qq.com/ 2>/dev/null)" || code="000"
  [[ -n "$code" && "$code" != "000" && "$code" != "407" ]]
}

refresh_proxy_env() {
  # Default off (see header): Hook-context proxy credentials are not
  # valid for the systemd service, so writing them poisons proxy.env.
  [[ "${QQ_WATCHDOG_REFRESH_PROXY:-0}" == "1" ]] || return 0
  local vars=(http_proxy https_proxy all_proxy no_proxy
              HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY)
  local found=0 v cand=""
  for v in "${vars[@]}"; do
    [[ -n "${!v:-}" ]] && found=1
  done
  # No proxy in env: keep whatever file exists, do not truncate it.
  [[ "$found" == "1" ]] || return 0
  # Tunnel candidate to validate (no_proxy alone is not a proxy).
  for v in https_proxy HTTPS_PROXY http_proxy HTTP_PROXY all_proxy ALL_PROXY; do
    if [[ -n "${!v:-}" ]]; then
      cand="${!v}"
      break
    fi
  done
  [[ -n "$cand" ]] || return 0
  mkdir -p "${BRIDGE_DIR}/data" || return 1
  local tmp="${PROXY_FILE}.tmp.$$"
  ( umask 077; : > "$tmp" ) || return 1
  for v in "${vars[@]}"; do
    if [[ -n "${!v:-}" ]]; then
      printf '%s=%s\n' "$v" "${!v}" >> "$tmp" || { rm -f "$tmp"; return 1; }
    fi
  done
  chmod 600 "$tmp" || { rm -f "$tmp"; return 1; }
  # Unchanged: nothing to write, no need to re-validate every minute.
  if [[ -f "$PROXY_FILE" ]] && cmp -s "$tmp" "$PROXY_FILE"; then
    rm -f "$tmp"
    return 0
  fi
  # Changed candidate must prove it works before replacing the file;
  # a dead (407) candidate leaves the existing file untouched.
  if ! proxy_candidate_works "$cand"; then
    rm -f "$tmp"
    log "watchdog proxy candidate rejected" \
      '{"reason":"candidate proxy failed tunnel check, keeping existing proxy.env"}'
    return 0
  fi
  mv -f "$tmp" "$PROXY_FILE" || { rm -f "$tmp"; return 1; }
  chmod 600 "$PROXY_FILE" 2>/dev/null || true
  return 0
}

# --- Gateway process detection (same rules as qq_patrol.sh). ---
pid_is_gateway() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "qq_gateway.py" || return 1
  fi
  return 0
}

gateway_pids() {
  # Print live gateway PIDs, one per line (may be empty).
  pgrep -f "[q]q_gateway.py" 2>/dev/null || true
}

gateway_alive() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(tr -dc '0-9' < "$PID_FILE" || echo 0)"
    if pid_is_gateway "$pid"; then
      return 0
    fi
  fi
  [[ -n "$(gateway_pids)" ]]
}

service_active() {
  systemctl is-active --quiet "$SERVICE" 2>/dev/null
}

health_ready() {
  python3 - "$HEALTH_JSON" <<'PY' 2>/dev/null
import json, sys, time
from datetime import datetime, timezone
try:
    h = json.load(open(sys.argv[1], encoding="utf-8"))
    if h.get("state") != "ready":
        raise SystemExit(1)
    ts = h.get("updated_at", "")
    age = time.time() - datetime.strptime(
        ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    raise SystemExit(0 if age < 120 else 1)
except SystemExit:
    raise
except Exception:
    raise SystemExit(1)
PY
}

install_unit() {
  # Render template -> /etc/systemd/system, daemon-reload. No start.
  [[ -f "$UNIT_SRC" ]] || return 1
  local tmp
  tmp="$(mktemp)" || return 1
  sed -e "s|@BRIDGE_DIR@|${BRIDGE_DIR}|g" \
      -e "s|@DEPLOY_USER@|$(id -un)|g" \
      "$UNIT_SRC" > "$tmp" || { rm -f "$tmp"; return 1; }
  if grep -q '@BRIDGE_DIR@\|@DEPLOY_USER@' "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  install -m 0644 "$tmp" "$UNIT_DST" || { rm -f "$tmp"; return 1; }
  rm -f "$tmp"
  systemctl daemon-reload >/dev/null 2>&1 || return 1
  return 0
}

if [[ ! -d "$BRIDGE_DIR" ]]; then
  log "watchdog bridge dir missing" '{}'
  silent "bridge dir missing: $BRIDGE_DIR"
fi

if [[ "$DRY_RUN" != "1" ]]; then
  if ! refresh_proxy_env; then
    fail_wake "could not refresh data/proxy.env"
  fi
fi

unit_present=0
[[ -f "$UNIT_DST" ]] && unit_present=1
active=0
service_active && active=1
alive=0
gateway_alive && alive=1

# Healthy: service active (systemd supervises restarts from here).
if [[ "$unit_present" == "1" && "$active" == "1" ]]; then
  log "watchdog ok" '{"state":"service active"}'
  silent "watchdog ok: qq-gateway service active"
fi

# Unit missing or service inactive: self-heal.
if [[ "$DRY_RUN" == "1" ]]; then
  log "watchdog dry-run" "$(jq -cn --argjson u "$unit_present" \
    --argjson a "$active" --argjson g "$alive" \
    '{unit_present:$u, service_active:$a, gateway_alive:$g}')"
  silent "dry-run watchdog: unit_present=$unit_present active=$active gateway_alive=$alive"
fi

# Serialize against patrol/restart so two healers cannot both start a
# gateway. If the lock is held, someone else is already healing.
exec 9>"${BRIDGE_DIR}/data/restart.lock"
if ! flock -n 9; then
  log "watchdog lock held" '{}'
  silent "watchdog: restart lock held, another healer is running"
fi

# Re-check under the lock; state may have changed.
unit_present=0; [[ -f "$UNIT_DST" ]] && unit_present=1
active=0; service_active && active=1
alive=0; gateway_alive && alive=1
if [[ "$unit_present" == "1" && "$active" == "1" ]]; then
  silent "watchdog ok: qq-gateway service active"
fi

if [[ "$unit_present" == "0" ]]; then
  if ! install_unit; then
    fail_wake "could not install systemd unit from template"
  fi
  log "watchdog unit installed" '{}'
fi

if [[ "$alive" == "1" ]]; then
  # A gateway (e.g. patrol's nohup fallback) is already running:
  # enable for next boot/restart, but never start a second one.
  systemctl enable "$SERVICE" >/dev/null 2>&1 || \
    fail_wake "gateway process running but systemctl enable failed"
  log "watchdog enabled without start" '{"reason":"gateway already running"}'
  silent "watchdog: unit enabled, gateway already running, not starting a second"
fi

# No gateway process: safe to start via systemd.
if ! systemctl enable --now "$SERVICE" >/dev/null 2>&1; then
  fail_wake "systemctl enable --now qq-gateway failed"
fi

# Verify: service active, exactly one gateway process, health ready.
for _ in $(seq 1 15); do
  sleep 2
  if service_active && health_ready; then
    count="$(gateway_pids | grep -c . || true)"
    if [[ "$count" == "1" ]]; then
      log "watchdog recovered" '{"state":"service active, health ready, single process"}'
      silent "watchdog recovered: service active, health ready, single gateway process"
    fi
  fi
done

fail_wake "qq-gateway did not become ready within 30s after watchdog start"
