#!/usr/bin/env bash
set -euo pipefail

uv run --offline --no-sync python -m baibai_jobs.integration.us_market_daily \
  --run-created-at "$RUN_CREATED_AT" --event "$GITHUB_EVENT_NAME"
