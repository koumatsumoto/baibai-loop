#!/usr/bin/env bash
set -euo pipefail

status=0
receipt="$(uv run --offline --no-sync python -m baibai_jobs.integration.us_market_daily \
  --run-created-at "$RUN_CREATED_AT" --event "$GITHUB_EVENT_NAME")" || status=$?
printf '%s\n' "$receipt"

# Usable observations can make the job succeed even when some symbols were not verified.
if [[ ${GITHUB_ACTIONS:-} == true ]] &&
   unverified="$(jq -er '.sip_prices.unverified | numbers | select(. > 0 and floor == .)' <<<"$receipt" 2>/dev/null)" &&
   [[ -n $unverified ]]; then
  printf '::warning::US SIP: 終値の受領を確認できていない対象が %s 件あります。未確認を「取引なし」と区別して扱ってください。\n' "$unverified" >&2
fi
exit "$status"
