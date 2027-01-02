#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
transfer_staging=""

cleanup_staging() {
  if [[ -n "${transfer_staging}" && -d "${transfer_staging}" ]]; then
    case "${transfer_staging}" in
      "${repo_root}"/.r2-transfer.*) rm -r -- "${transfer_staging}" ;;
      *) printf 'refusing to remove unexpected staging path: %s\n' "${transfer_staging}" >&2 ;;
    esac
  fi
}
trap cleanup_staging EXIT

load_credentials() {
  if [[ -z "${R2_ACCOUNT_ID:-}" || -z "${R2_ACCESS_KEY_ID:-}" || -z "${R2_SECRET_ACCESS_KEY:-}" ]]; then
    if [[ -f "${repo_root}/.env" ]]; then
      # Fill missing R2 settings from the trusted file; never replace the caller's
      # account, key or target while completing another missing credential.
      local name
      local -a supplied=()
      for name in R2_ACCOUNT_ID R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY \
        R2_STORES_BUCKET R2_SERVING_BUCKET R2_GENERATION_DIR R2_LAKE_MIRROR; do
        if [[ -n "${!name:-}" ]]; then supplied+=("$name=${!name}"); fi
      done
      set -a
      # shellcheck disable=SC1091
      source "${repo_root}/.env"
      set +a
      if [[ -n "${supplied[0]:-}" ]]; then export "${supplied[@]}"; fi
    fi
  fi
  : "${R2_ACCOUNT_ID:?R2_ACCOUNT_ID is required}"
  : "${R2_ACCESS_KEY_ID:?R2_ACCESS_KEY_ID is required}"
  : "${R2_SECRET_ACCESS_KEY:?R2_SECRET_ACCESS_KEY is required}"
  export AWS_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID}"
  export AWS_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY}"
  export AWS_DEFAULT_REGION=auto
  export AWS_EC2_METADATA_DISABLED=true
  endpoint="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
}

store_path() {
  case "$1" in
    market.sqlite) printf '%s/stores/market/market.sqlite\n' "${repo_root}" ;;
    runs.sqlite) printf '%s/stores/screening/runs.sqlite\n' "${repo_root}" ;;
    indicators.sqlite) printf '%s/stores/market_context/indicators.sqlite\n' "${repo_root}" ;;
    baibai.sqlite) printf '%s/stores/application/baibai.sqlite\n' "${repo_root}" ;;
    *) printf 'unknown store key: %s\n' "$1" >&2; return 2 ;;
  esac
}

check_sqlite() {
  (
    cd "${repo_root}" || exit 1
    UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_engine.storage.sqlite.snapshot check --path "$1"
  )
}

snapshot_sqlite() {
  (
    cd "${repo_root}" || exit 1
    UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_engine.storage.sqlite.snapshot create \
        --source "$1" --output "$2"
  )
}

merge_economic_store() {
  (
    cd "${repo_root}" || exit 1
    UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_jobs.integration.native_source_merge \
        --canonical "$1" --target "$2" "${@:3}"
  )
}

pull_machine() {
  local mode="$1"
  local market runs directory
  market="$(store_path market.sqlite)"
  runs="$(store_path runs.sqlite)"
  if [[ "${mode}" == research ]]; then
    directory="$(realpath -m -- "$2")"
    market="${directory}/market.sqlite"
    runs="${directory}/runs.sqlite"
  fi
  local -a options=()
  if [[ "${mode}" != portfolio ]]; then
    options+=(--runs "${runs}")
  fi
  if [[ "${mode}" == daily ]]; then
    options+=(--lease-handle "${PUBLICATION_LEASE_HANDLE}")
  fi
  (
    cd "${repo_root}" || exit 1
    UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_jobs.publication.machine_pull pull --mode "${mode}" \
        --market "${market}" --mirror "${lake_mirror}" \
        --bucket "${stores_bucket}" "${options[@]}"
  )
}

hydrate_daily_market() {
  (
    cd "${repo_root}" || exit 1
    UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_jobs.publication.machine_pull hydrate-daily \
        --market "$(store_path market.sqlite)" --mirror "${lake_mirror}" \
        --bucket "${stores_bucket}" --lease-handle "${PUBLICATION_LEASE_HANDLE}"
  )
}

verify_publication_lease() {
  (
    cd "${repo_root}" || exit 1
    R2_STORES_BUCKET="${stores_bucket}" UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/baibai-uv-cache}" \
      uv run python -m baibai_jobs.publication.lease verify \
        --handle "${PUBLICATION_LEASE_HANDLE:?publication lease handle is required}" >/dev/null
  )
}

remote_version() {
  local status query="${2:-ETag}"
  aws s3api head-object \
    --bucket "${stores_bucket}" \
    --key "$1" \
    --endpoint-url "${endpoint}" \
    --query "${query}" \
    --output text 2>/dev/null || {
      status=$?
      printf '%s generation could not be checked (head-object exit %s; details withheld)\n' "$1" "$status" >&2
      return "$status"
    }
}

generation_path() {
  # Store keys pass through store_path's fixed allowlist before they reach this helper.
  printf '%s/%s.etag\n' "${generation_dir}" "$1"
}

clear_pulled_versions() {
  local key
  for key in "$@"; do
    store_path "${key}" >/dev/null
    rm -f -- "$(generation_path "${key}")"
  done
}

record_pulled_version() {
  local key="$1" version="$2" path temporary
  store_path "${key}" >/dev/null
  mkdir -p "${generation_dir}"
  path="$(generation_path "${key}")"
  temporary="$(mktemp "${generation_dir}/.${key}.XXXXXX")"
  printf '%s\n' "${version}" > "${temporary}"
  mv -f "${temporary}" "${path}"
}

pulled_version() {
  local key="$1" path version
  store_path "${key}" >/dev/null
  path="$(generation_path "${key}")"
  if [[ ! -s "${path}" ]]; then
    printf 'no pulled R2 generation recorded for %s; pull it again before pushing\n' \
      "${key}" >&2
    return 1
  fi
  version="$(<"${path}")"
  if [[ -z "${version}" ]]; then
    printf 'empty pulled R2 generation recorded for %s\n' "${key}" >&2
    return 1
  fi
  printf '%s\n' "${version}"
}

etag_body() {
  # AWS's text query may return a quoted ETag or a null sentinel. Only an actual
  # version can identify an application object generation.
  local value="$1" original="$1"
  value="${value%\"}"
  value="${value#\"}"
  if [[ ! "${value}" =~ ^[A-Za-z0-9._:-]+$ || "${value}" == None || "${value}" == null ]] \
    || [[ "${original}" != "${value}" && "${original}" != "\"${value}\"" ]]; then
    printf 'unusable object version (details withheld)\n' >&2
    return 1
  fi
  printf '%s\n' "${value}"
}

download_snapshot() {
  # Use the GET receipt, not a surrounding HEAD, to identify the downloaded bytes.
  local key="$1" body="$2" expected="" response version actual length
  local -a match=()
  if [[ $# == 3 ]]; then
    expected="$(etag_body "$3")" || return
    match=(--if-match "\"${expected}\"")
  fi
  if ! response="$(aws s3api get-object --bucket "${stores_bucket}" --key "${key}" \
    "${match[@]}" --endpoint-url "${endpoint}" \
    --query '[ETag, ContentLength]' --output text "${body}" 2>/dev/null)"; then
    printf '%s download failed (details withheld)\n' "${key}" >&2
    return 1
  fi
  IFS=$'\t' read -r version length <<< "${response}"
  if [[ "${response}" != "${version}"$'\t'"${length}" || ! "${length}" =~ ^[1-9][0-9]*$ ]] \
    || [[ ! -f "${body}" || "$(wc -c < "${body}")" != "${length}" ]]; then
    printf '%s download length or metadata differs (details withheld)\n' "${key}" >&2
    return 1
  fi
  actual="$(etag_body "${version}")" || return
  if [[ -n "${expected}" && "${actual}" != "${expected}" ]]; then
    printf '%s download did not return the requested generation\n' "${key}" >&2
    return 1
  fi
  printf '%s\n' "${version}"
}

reuse_indicator_canonical_copy() {
  # This is a caller-pinned, previously received canonical body, not a cache.
  local source="$1" prior_etag="$2" prior_sha256="$3" body="$4" version="$5" length="$6"
  local actual prior md5 sha256
  actual="$(etag_body "${version}")" || return 1
  prior="$(etag_body "${prior_etag}")" || return 1
  [[ "${actual}" =~ ^[0-9a-f]{32}$ && "${actual}" == "${prior}" ]] || return 1
  [[ -f "${source}" && ! -L "${source}" ]] || return 1
  # Validate the private staging bytes, never a file that the caller can change
  # during the merge. Multipart/opaque versions cannot authorize this path.
  cp --reflink=auto -- "${source}" "${body}" 2>/dev/null || return 1
  [[ "$(wc -c < "${body}")" == "${length}" ]] || return 1
  md5="$(md5sum < "${body}")" || return 1
  sha256="$(sha256sum < "${body}")" || return 1
  [[ "${md5%% *}" == "${actual}" && "${sha256%% *}" == "${prior_sha256}" ]]
}

verify_download_current() {
  local key="$1" version="$2" current
  current="$(remote_version "${key}")" || return 1
  if [[ "${current}" != "${version}" ]]; then
    printf 'refusing to replace local stores: %s changed on R2 during the pull. Pull again.\n' "${key}" >&2
    return 1
  fi
}

pull_indicators() {
  local key=indicators.sqlite target version
  target="$(store_path "${key}")"
  transfer_staging="$(mktemp -d "${repo_root}/.r2-transfer.XXXXXX")"
  version="$(download_snapshot "${key}" "${transfer_staging}/${key}")"
  check_sqlite "${transfer_staging}/${key}"
  verify_download_current "${key}" "${version}" || return
  mkdir -p "$(dirname "${target}")"
  mv -f "${transfer_staging}/${key}" "${target}"
  cleanup_staging
  transfer_staging=""
}

push_key_if_version() {
  local key="$1" expected_version="$2" check_only="${3:-false}" current_version
  local body started snapshot_seconds uploaded_version put_status digest content_md5 metadata
  local -a integrity=()
  current_version="$(remote_version "${key}")"
  if [[ "${current_version}" != "${expected_version}" ]]; then
    printf 'refusing store push: %s changed on R2 during the merge. ' "${key}" >&2
    printf 'Merge the latest cloud copy and try again.\n' >&2
    return 1
  fi
  transfer_staging="$(mktemp -d "${repo_root}/.r2-transfer.XXXXXX")"
  body="${transfer_staging}/${key}"
  started="${SECONDS}"
  snapshot_sqlite "$(store_path "${key}")" "${body}"
  snapshot_seconds="$((SECONDS - started))"
  if [[ "${key}" == baibai.sqlite ]]; then
    (cd "${repo_root}" && uv run baibai-engine portfolio ledger --db "${body}" >/dev/null)
  fi
  if [[ "${check_only}" == true ]]; then
    printf 'App check passed: s3://%s/%s; no upload or dispatch\n' \
      "${stores_bucket}" "${key}"
    return 0
  fi
  if [[ "${key}" == "indicators.sqlite" ]]; then
    # Use the same frozen snapshot integrity contract as native economic PUTs.
    # Hash before the final lease check; never publish the caller's mutable DB.
    digest="$(sha256sum < "${body}")"
    digest="${digest%% *}"
    content_md5="$(openssl dgst -md5 -binary "${body}" | base64 -w0)"
    if [[ ! "${digest}" =~ ^[0-9a-f]{64}$ || ! "${content_md5}" =~ ^[A-Za-z0-9+/]{22}==$ ]]; then
      printf 'invalid indicators snapshot checksum\n' >&2
      return 1
    fi
    metadata="$(printf '{"sha256":"%s","content-md5":"%s","integrity":"content-md5-v1"}' \
      "${digest}" "${content_md5}")"
    integrity=(--content-type application/vnd.sqlite3 --content-md5 "${content_md5}" --metadata "${metadata}")
    verify_publication_lease
  fi
  started="${SECONDS}"
  # If-Match closes the race through the snapshot and upload. Do not let the AWS
  # CLI retry this write if the first PUT completed but its response was lost.
  uploaded_version="$(AWS_MAX_ATTEMPTS=1 aws s3api put-object \
    --bucket "${stores_bucket}" \
    --key "${key}" \
    --body "${body}" \
    "${integrity[@]}" \
    --if-match "${expected_version}" \
    --endpoint-url "${endpoint}" \
    --query ETag --output text)" || {
    put_status=$?
    printf 'store PUT not confirmed: %s; verify current R2 before retrying\n' "${key}" >&2
    return "${put_status}"
  }
  if [[ "${key}" == "baibai.sqlite" ]]; then
    # A later HEAD could observe a different writer and authorize a stale copy.
    clear_pulled_versions "${key}"
  fi
  if ! etag_body "${uploaded_version}" >/dev/null 2>&1; then
    printf 'store PUT returned no usable ETag: %s; verify current R2 before retrying\n' "${key}" >&2
    return 1
  fi
  if [[ "${key}" == "baibai.sqlite" ]]; then
    record_pulled_version "${key}" "${uploaded_version}"
  fi
  printf 'store push: key=%s bytes=%s snapshot=%ss upload=%ss\n' \
    "${key}" "$(wc -c < "${body}" | tr -d ' \n')" "${snapshot_seconds}" "$((SECONDS - started))"
  cleanup_staging
  transfer_staging=""
}

pull_app() {
  # 未反映の台帳や市場判断はR2から復元できないため、既存の作業コピーを上書きしない。
  local key=baibai.sqlite target body version pull_fd
  target="$(store_path "${key}")"
  # Another pull must not retire our marker after our App and marker are installed.
  # Lock the stable local directory, not either file; process exit releases the lock.
  mkdir -p "${target%/*}"
  exec {pull_fd}<"${target%/*}"
  if ! flock -n "${pull_fd}"; then
    printf 'cannot lock application work directory for pull; existing copy and origin left alone\n' >&2
    return 2
  fi
  if [[ -e "${target}" || -L "${target}" ]]; then
    printf 'refusing application store download overwrite: %s\n' "${target}" >&2
    return 2
  fi
  clear_pulled_versions "${key}"
  transfer_staging="$(mktemp -d "${repo_root}/.r2-transfer.XXXXXX")"
  body="${transfer_staging}/${key}"
  version="$(download_snapshot "${key}" "${body}")" || return
  check_sqlite "${body}"
  verify_download_current "${key}" "${version}" || return
  # A concurrent local author may have created the target during the download.
  # Link create-only; -T also refuses a directory that appeared at the target.
  if ! ln -T -- "${body}" "${target}"; then
    printf 'refusing application store download overwrite: %s\n' "${target}" >&2
    return 2
  fi
  record_pulled_version "${key}" "${version}"
  cleanup_staging
  transfer_staging=""
}

# Only refresh the current views; a serving upload does not clean up other keys.
upload_portfolio_views() {
  local directory="$1" bucket="${R2_SERVING_BUCKET:-baibai-serving}"
  local name="portfolio-dashboard" verified=0 result=0
  local view_file="${directory}/views/${name}.json" key="views/${name}.json"
  transfer_staging="$(mktemp -d "${repo_root}/.r2-transfer.XXXXXX")"
  verify_publication_lease || return 1
  if [[ ! -f "${view_file}" || ! -s "${view_file}" ]]; then
    printf 'missing portfolio view: %s\n' "${name}" >&2
    result=2
  elif { portfolio_view_phase=put; ! aws s3 cp "${view_file}" "s3://${bucket}/${key}" \
      --content-type application/json --cache-control no-store --endpoint-url "${endpoint}" \
      --only-show-errors --no-progress >> "${transfer_staging}/transfer.log" 2>&1; }; then
    printf 'portfolio view upload failed: %s\n' "${name}" >&2
    # Transfer failure may be authentication rejection or an ambiguous PUT; stop.
    return 1
  elif { portfolio_view_phase=readback; ! aws s3api get-object --bucket "${bucket}" \
      --key "${key}" --endpoint-url "${endpoint}" "${transfer_staging}/${name}.json" \
      >/dev/null 2>> "${transfer_staging}/transfer.log"; }; then
    printf 'portfolio view readback failed: %s\n' "${name}" >&2
    return 1
  elif ! cmp -s "${view_file}" "${transfer_staging}/${name}.json"; then
    printf 'portfolio view readback mismatch: %s\n' "${name}" >&2
    result=1
  else
    verified=1
    portfolio_view_phase=after-readback
  fi
  cleanup_staging
  transfer_staging=""
  verify_publication_lease || return 1
  printf 'portfolio views verified from remote readback: %s\n' "${verified}"
  return "${result}"
}

usage() {
  printf 'usage: %s {pull-machine [--research DIR|--daily-preflight]|hydrate-market-for-daily|pull-portfolio-market|pull-app|pull-indicators|push-indicators [--canonical-copy PATH PRIOR_ETAG PRIOR_SHA256] [--recheck-source SOURCE]...|upload-portfolio-views DIR}\n' "$0"
  printf 'App publication: jobs/scripts/publish.sh --help\n'
}

validate_command() {
  local command="${1:-}"
  case "$command" in
    push-indicators)
      shift
      indicator_copy=""
      indicator_prior_etag=""
      indicator_prior_sha256=""
      indicator_recheck=()
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --canonical-copy)
            [[ -z "${indicator_copy}" && $# -ge 4 && -n "$2" && "$2" != -* \
              && "$4" =~ ^[0-9a-f]{64}$ ]] || return 1
            etag_body "$3" >/dev/null 2>&1 || return 1
            if [[ "$2" -ef "$(store_path indicators.sqlite)" ]]; then
              printf 'canonical copy must be separate from the local publication target.\n' >&2
              return 1
            fi
            indicator_copy="$2"
            indicator_prior_etag="$3"
            indicator_prior_sha256="$4"
            shift 4
            ;;
          --recheck-source)
            [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || return 1
            indicator_recheck+=("$1" "$2")
            shift 2
            ;;
          *) return 1 ;;
        esac
      done
      ;;
    upload-portfolio-views)
      [[ $# -eq 2 && -n "$2" && "$2" != -* ]]
      ;;
    pull-machine)
      [[ $# -eq 1 || ( $# -eq 2 && "$2" == "--daily-preflight" && -n "${PUBLICATION_LEASE_HANDLE:-}" ) || ( $# -eq 3 && "$2" == "--research" && -n "$3" && "$3" != -* ) ]]
      ;;
    hydrate-market-for-daily)
      [[ $# -eq 1 && -n "${PUBLICATION_LEASE_HANDLE:-}" ]]
      ;;
    push-app)
      shift
      [[ $# -ge 2 && "$1" == "--expect-bucket" && "$2" =~ ^[a-z0-9][a-z0-9-]+$ ]] || return 1
      shift 2
      [[ $# -eq 0 || ( $# -eq 1 && "$1" == "--check" ) ]]
      ;;
    pull-app|pull-portfolio-market|pull-indicators)
      [[ $# -eq 1 ]]
      ;;
    *)
      return 1
      ;;
  esac
}

if [[ $# -eq 1 && ( "$1" == "-h" || "$1" == "--help" ) ]]; then
  usage
  exit 0
fi

# A mistyped or removed command must stop before helpers or credentials.
validate_command "$@" || { usage >&2; exit 2; }
# The serving route cannot run locally. Refuse it before loading credentials or helpers.
if [[ "$1" == upload-portfolio-views && "${GITHUB_ACTIONS:-}" != true ]]; then
  printf 'refusing serving upload outside GitHub Actions\n' >&2
  exit 2
fi
# Only the retained portfolio workflow opts in. FD 3 carries fixed labels, never command output.
if [[ "$1" == upload-portfolio-views && "${PORTFOLIO_VIEWS_PHASE_LOG:-}" == 1 ]]; then
  portfolio_view_phase=before-put
  trap 'if (( $? != 0 )); then
    printf "portfolio_views_failed_phase=%s\n" "$portfolio_view_phase" >&3 || :
  fi
  cleanup_staging' EXIT
fi
# Both serving entry points compare their fixed revision with current main.
if [[ "$1" == upload-portfolio-views ]]; then
  current_sha="$(gh api --hostname github.com --method GET "repos/${GITHUB_REPOSITORY:?}/git/ref/heads/main" --jq '.object.sha')"
  if [[ ! "$current_sha" =~ ^[0-9a-f]{40}$ || ! "${GITHUB_SHA:?}" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'cannot verify current main revision for portfolio views.\n' >&2
    exit 1
  fi
  if [[ "$current_sha" != "$GITHUB_SHA" ]]; then
    portfolio_view_phase=stale-main
    printf 'main changed; regenerate portfolio views from current main without repeating daily publication.\n' >&2
    exit 1
  fi
fi
(cd "${repo_root}" && uv run python -m baibai_jobs.observability.repository_layout)
load_credentials
stores_bucket="${R2_STORES_BUCKET:-baibai-stores}"
generation_dir="${R2_GENERATION_DIR:-${repo_root}/stores/.r2-generations}"
# The lake mirror is a fetch-through cache of immutable objects, so it is named next to
# the stores rather than inside one: every key it holds begins with `lake/`, which is why
# the mirror root is the directory the stores live in and not one of them.
lake_mirror="${R2_LAKE_MIRROR:-${repo_root}/stores}"
case "${1:-}" in
  pull-app)
    pull_app
    ;;
  pull-machine)
    if [[ "${2:-}" == --daily-preflight ]]; then
      pull_machine daily
    elif [[ "${2:-}" == --research ]]; then
      pull_machine research "$3"
    else
      pull_machine full
    fi
    ;;
  hydrate-market-for-daily)
    hydrate_daily_market
    ;;
  pull-portfolio-market)
    pull_machine portfolio
    ;;
  pull-indicators)
    pull_indicators
    ;;
  push-indicators)
    verify_publication_lease
    # Compare local receipts with fresh canonical before combining original rows.
    # A local same-value recheck may be a real A→B→A change against the cloud.
    # A late or unconfirmed receipt remains local for explicit source recovery.
    transfer_staging="$(mktemp -d "${repo_root}/.r2-transfer.XXXXXX")"
    canonical_stage="${transfer_staging}/indicators.sqlite"
    if [[ -n "${indicator_copy}" ]]; then
      metadata="$(remote_version indicators.sqlite '[ETag, ContentLength]')"
      IFS=$'\t' read -r indicator_version indicator_length <<< "${metadata}"
      if [[ "${metadata}" != "${indicator_version}"$'\t'"${indicator_length}" \
        || ! "${indicator_length}" =~ ^[1-9][0-9]*$ ]]; then
        printf 'canonical indicators HEAD metadata differs (details withheld)\n' >&2
        exit 1
      fi
      etag_body "${indicator_version}" >/dev/null
      if reuse_indicator_canonical_copy "${indicator_copy}" "${indicator_prior_etag}" \
        "${indicator_prior_sha256}" "${canonical_stage}" "${indicator_version}" "${indicator_length}"; then
        printf 'canonical indicators: reused verified copy bytes=%s\n' "${indicator_length}"
      else
        rm -f -- "${canonical_stage}"
        printf 'canonical indicators: copy not verified, downloading current snapshot\n'
        download_snapshot indicators.sqlite "${canonical_stage}" "${indicator_version}" >/dev/null
      fi
    else
      indicator_version="$(remote_version indicators.sqlite)"
      download_snapshot indicators.sqlite "${canonical_stage}" "${indicator_version}" >/dev/null
    fi
    check_sqlite "${canonical_stage}"
    merge_economic_store "${canonical_stage}" "$(store_path indicators.sqlite)" "${indicator_recheck[@]}"
    cleanup_staging
    transfer_staging=""
    push_key_if_version indicators.sqlite "${indicator_version}"
    ;;
  push-app)
    shift
    check_only=false
    if [[ "${stores_bucket}" != "$2" ]]; then
      printf 'refusing App publish: expected bucket %s; check your R2_STORES_BUCKET setting\n' \
        "$2" >&2
      exit 2
    fi
    shift 2
    if [[ "${1:-}" == "--check" ]]; then check_only=true; fi
    app_version="$(pulled_version baibai.sqlite)"
    push_key_if_version baibai.sqlite "${app_version}" "${check_only}"
    ;;
  upload-portfolio-views)
    upload_portfolio_views "$2"
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
