#!/usr/bin/env bash
# QQ inbox watcher (Muse hook): wake the agent only when unprocessed
# owner messages exist. Polling itself calls no model. The worker must
# atomically claim messages (flock + processed.txt watermark) before
# replying, so one message wakes once.
# Requires the Muse hook runtime (silent/wake/log/state helpers).
# Set QQ_BRIDGE_DIR to your deployment path (default: ~/qq-muse-bridge).
set -u
source "${HOME}/hooks/runtime/hatch_hook_runtime.sh"

BRIDGE_DIR="${QQ_BRIDGE_DIR:-${HOME}/qq-muse-bridge}"
INBOX="${BRIDGE_DIR}/data/inbox.jsonl"
PROCESSED_FILE="${BRIDGE_DIR}/data/processed.txt"

if [[ ! -f "$INBOX" ]]; then
  silent "no inbox yet"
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

# Fast path: a fresh pending claim means a worker is already replying.
PENDING="${BRIDGE_DIR}/data/pending_reply.json"
if [[ -f "$PENDING" ]]; then
  pending_age=$(( $(date +%s) - $(stat -c %Y "$PENDING") ))
  if [[ "$pending_age" -lt 180 ]]; then
    silent "worker in progress pending_age=${pending_age}s"
  fi
fi

# Throttle: don't re-wake for the same total within 60s (backup guard;
# qq_claim.py flock/pending is the real duplicate protection).
now=$(date +%s)
state=$(hook_state_get)
last_total=$(printf '%s' "$state" | jq -r '.last_wake_total // 0')
last_at=$(printf '%s' "$state" | jq -r '.last_wake_at // 0')
if [[ "$last_total" == "$total" && $((now - last_at)) -lt 60 ]]; then
  silent "already woke for total=$total recently"
fi
hook_state_set "$(jq -cn --argjson t "$total" --argjson at "$now" '{last_wake_total:$t, last_wake_at:$at}')"

payload=$(jq -cn --argjson total "$total" --argjson processed "$processed" --argjson new_wake "$new_wake" '{total:$total, processed:$processed, new_wake:$new_wake}')
wake "qq new owner messages" "$payload"
