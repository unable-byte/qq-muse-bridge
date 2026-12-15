#!/usr/bin/env bash
# QQ inbox watcher (Muse hook): wake the agent only when unprocessed
# owner messages exist. Polling itself calls no model. The worker must
# atomically claim messages (flock + processed.txt watermark) before
# replying, so one message wakes once.
# Requires the Muse hook runtime (silent/wake/log/state helpers).
# Set QQ_BRIDGE_DIR to your deployment path (default:
# ~/workspace/qq-muse-bridge).
set -u
source "${HOME}/hooks/runtime/hatch_hook_runtime.sh"

BRIDGE_DIR="${QQ_BRIDGE_DIR:-${HOME}/workspace/qq-muse-bridge}"
INBOX="${BRIDGE_DIR}/data/inbox.jsonl"
PROCESSED_FILE="${BRIDGE_DIR}/data/processed.txt"

# D1: a missing inbox is a loud failure, not a silent "no inbox yet".
# It means the gateway never wrote here or BRIDGE_DIR is wrong; staying
# silent would hide a broken deployment forever. Wake, throttled to
# once per 30 minutes so a permanently missing file does not spam.
if [[ ! -f "$INBOX" ]]; then
  now=$(date +%s)
  state=$(hook_state_get)
  last_at=$(printf '%s' "$state" | jq -r '.last_missing_inbox_wake_at // 0')
  if [[ $((now - last_at)) -lt 1800 ]]; then
    log "inbox missing throttled" "$(jq -cn --arg inbox "$INBOX" '{inbox:$inbox}')"
    silent "inbox missing (wake throttled)"
  fi
  hook_state_set "$(jq -cn --argjson at "$now" '{last_missing_inbox_wake_at:$at}')"
  payload=$(jq -cn --arg inbox "$INBOX" --arg dir "$BRIDGE_DIR" '{inbox:$inbox, bridge_dir:$dir}')
  wake "qq inbox file missing" "$payload"
fi

total=$(wc -l < "$INBOX" | tr -d ' ')
processed=0
if [[ -f "$PROCESSED_FILE" ]]; then
  processed=$(tr -dc '0-9' < "$PROCESSED_FILE")
  processed=${processed:-0}
fi

if [[ "$total" -le "$processed" ]]; then
  silent "no new messages total=$total processed=$processed"
fi

# Only wake if at least one unprocessed line has wake=true (owner / allowlisted group).
new_wake=$(tail -n +"$((processed + 1))" "$INBOX" | grep -cE '"wake": *true' || true)
if [[ "${new_wake:-0}" -eq 0 ]]; then
  silent "new lines but none wake=true total=$total processed=$processed"
fi

# Borrowed from luolin1028/wechat-clawbot-bridge (2026-12-15): slow ack.
# A message still unanswered after slow_ack_secs (bridge_config.json,
# default 60s) gets exactly one pure-code "正在处理" from qq_slow_ack.py
# (no model call, does not advance processed). It must run BEFORE the
# worker-in-progress silent below, or a claimed-but-slow task would
# never be acked. qq_slow_ack.py itself checks age/window/one-attempt
# and shares claim.lock with qq_reply.py, so it cannot eat the formal
# reply's msg_seq. Failures here never block the wake path.
STALE_SECS=$(jq -r '.claim_stale_secs // 180' "${BRIDGE_DIR}/bridge_config.json" 2>/dev/null || echo 180)
case "$STALE_SECS" in ''|*[!0-9]*) STALE_SECS=180 ;; esac
if [[ -x "${BRIDGE_DIR}/.venv/bin/python" ]]; then
  QQ_NO_PROXY_REFRESH=1 "${BRIDGE_DIR}/.venv/bin/python" "${BRIDGE_DIR}/qq_slow_ack.py" >/dev/null 2>&1 || true
fi

# Fast path: a fresh pending claim means a worker is already replying.
# A live processing lease (qq_touch_processing.py --for) also counts as
# in-progress even when the pending file itself is older than stale:
# a long blocking call must not be rescue-woken out from under its worker.
PENDING="${BRIDGE_DIR}/data/pending_reply.json"
pending_age=0
lease_until=0
if [[ -f "$PENDING" ]]; then
  pending_age=$(( $(date +%s) - $(stat -c %Y "$PENDING") ))
  lease_until=$(jq -r '.lease_until // 0' "$PENDING" 2>/dev/null || echo 0)
  case "$lease_until" in ''|*[!0-9.]*) lease_until=0 ;; esac
  lease_until=${lease_until%.*}
  if [[ "$pending_age" -lt "$STALE_SECS" || "$lease_until" -gt "$(date +%s)" ]]; then
    silent "worker in progress pending_age=${pending_age}s lease_until=${lease_until}"
  fi
fi

# Throttle: don't re-wake for the same total within 60s (backup guard;
# qq_claim.py flock/pending is the real duplicate protection).
# D3: bypass the throttle when the pending claim is stale (claim_stale_secs, so
# the first wake evidently failed) or when processed has not advanced
# since the last wake (the last wake produced no reply, so waiting
# another 60s only hides the failure).
now=$(date +%s)
state=$(hook_state_get)
last_total=$(printf '%s' "$state" | jq -r '.last_wake_total // 0')
last_at=$(printf '%s' "$state" | jq -r '.last_wake_at // 0')
last_processed=$(printf '%s' "$state" | jq -r '.last_wake_processed // -1')
bypass=0
[[ "$pending_age" -ge "$STALE_SECS" && "$lease_until" -le "$now" ]] && bypass=1
[[ "$last_processed" -ge 0 && "$processed" -le "$last_processed" ]] && bypass=1
if [[ "$bypass" -eq 0 && "$last_total" == "$total" && $((now - last_at)) -lt 60 ]]; then
  silent "already woke for total=$total recently"
fi
hook_state_set "$(jq -cn --argjson t "$total" --argjson at "$now" --argjson p "$processed" '{last_wake_total:$t, last_wake_at:$at, last_wake_processed:$p}')"

payload=$(jq -cn --argjson total "$total" --argjson processed "$processed" --argjson new_wake "$new_wake" '{total:$total, processed:$processed, new_wake:$new_wake}')
wake "qq new owner messages" "$payload"
