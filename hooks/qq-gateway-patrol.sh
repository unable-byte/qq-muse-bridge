#!/usr/bin/env bash
# QQ gateway patrol hook (Muse hook): code-only self-heal, silent on
# success. Runs qq_patrol.sh each poll: healthy -> silent; down ->
# reinstall unit if missing, restart, verify ready -> silent; recovery
# failed -> wake (throttled to once per 30 min).
# Never prints secrets/tokens/openids.
# Requires the Muse hook runtime (silent/wake/log/state helpers).
# Set QQ_BRIDGE_DIR to your deployment path (default: ~/qq-muse-bridge).
set -u
source "${HOME}/hooks/runtime/hatch_hook_runtime.sh"

BRIDGE_DIR="${QQ_BRIDGE_DIR:-${HOME}/qq-muse-bridge}"
PATROL="${BRIDGE_DIR}/qq_patrol.sh"

if [[ ! -x "$PATROL" ]]; then
  log "patrol missing" '{}'
  silent "patrol script missing or not executable"
fi

if [[ "${HATCH_HOOK_DRY_RUN:-0}" == "1" ]]; then
  out="$("$PATROL" --dry-run 2>&1)"
  code=$?
  log "dry-run patrol" "$(jq -cn --arg out "$out" --argjson code "$code" '{output:$out, exit_code:$code}')"
  silent "dry-run patrol exit=$code"
fi

out="$("$PATROL" 2>&1)"
code=$?

if [[ "$code" -eq 0 ]]; then
  log "patrol ok" "$(jq -cn --arg out "$out" '{output:$out}')"
  silent "patrol ok: $out"
fi

# Recovery failed: wake at most once per 30 minutes.
now=$(date +%s)
state=$(hook_state_get)
last_at=$(printf '%s' "$state" | jq -r '.last_fail_wake_at // 0')
if [[ $((now - last_at)) -lt 1800 ]]; then
  log "patrol fail throttled" "$(jq -cn --arg out "$out" --argjson code "$code" '{output:$out, exit_code:$code}')"
  silent "patrol failed but wake throttled"
fi
hook_state_set "$(jq -cn --argjson at "$now" '{last_fail_wake_at:$at}')"

payload=$(jq -cn --arg out "$out" --argjson code "$code" '{patrol_output:$out, exit_code:$code}')
wake "qq gateway patrol recovery failed" "$payload"
