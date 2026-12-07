#!/usr/bin/env bash
set -euo pipefail

# Re-running the job must not move its source date to a different session.
created_at="$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" --jq '.created_at')"
printf 'created_at=%s\n' "$created_at" >> "$GITHUB_OUTPUT"
