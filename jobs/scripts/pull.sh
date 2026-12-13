#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: jobs/scripts/pull.sh\n'
  printf 'Download the current machine pair with hydrated Market, then pull economic indicators.\n'
}

if [[ $# -ne 0 ]]; then
  if [[ $# -eq 1 && ( "$1" == "-h" || "$1" == "--help" ) ]]; then
    usage
    exit 0
  fi
  usage >&2
  exit 2
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
"${repo_root}/jobs/scripts/r2_transfer.sh" pull-machine
"${repo_root}/jobs/scripts/r2_transfer.sh" pull-indicators || {
  status=$?
  printf 'Market/Runs are already updated; the indicators refresh did not complete.\n' >&2
  printf 'To keep this Machine pair, retry only jobs/scripts/r2_transfer.sh pull-indicators from the repository root.\n' >&2
  exit "${status}"
}
printf 'Market/Runs and economic indicators pulled and validated; market hydrated\n'
