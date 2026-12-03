#!/usr/bin/env bash
set -euo pipefail

args=(--run-created-at "$RUN_CREATED_AT" --event "$GITHUB_EVENT_NAME")
if [[ -n "${NY_SESSION:-}" ]]; then
  args+=(--current-roster-backfill "$NY_SESSION")
fi
uv run --offline --no-sync python -m baibai_jobs.integration.us_market_daily "${args[@]}"
