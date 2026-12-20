#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"
# Politeness: do not poll someone else's server more often than this, whatever
# the hook interval says. 900s is a floor, not a suggestion to go faster.
MIN_INTERVAL_SECS=${MIN_INTERVAL_SECS:-900}
STATE="$HATCH_HOOK_STATE_DIR/state.json"
mkdir -p "$HATCH_HOOK_STATE_DIR"
now=$(date +%s)
if [ -f "$STATE" ]; then
  last=$(jq -r '.checked_at // 0' "$STATE")
  if [ $((now-last)) -lt "$MIN_INTERVAL_SECS" ]; then silent "too soon since last check"; exit 0; fi
fi

URL=${URL:?set URL}
# Hash only the part you care about if you can; whole pages change for ads and timestamps.
body=$(curl --fail --silent --show-error --max-time 15 -A "muse-job-diet/0.1 (personal change check)" "$URL") || { log "fetch failed"; silent "inconclusive"; exit 0; }
fp=$(printf %s "$body" | sed -E 's/<script[^>]*>.*<\/script>//g' | sha256sum | cut -d" " -f1)

if [ -f "$STATE" ] && [ "$(jq -r .fingerprint "$STATE")" = "$fp" ]; then
  jq -n --arg f "$fp" --argjson t "$now" '{fingerprint:$f,checked_at:$t}' > "$STATE"
  silent "no change"
else
  first=0; [ -f "$STATE" ] || first=1
  jq -n --arg f "$fp" --argjson t "$now" '{fingerprint:$f,checked_at:$t}' > "$STATE"
  if [ "$first" = 1 ]; then silent "baseline recorded"; else wake "changed" "{\"fingerprint\":\"$fp\"}"; fi
fi
