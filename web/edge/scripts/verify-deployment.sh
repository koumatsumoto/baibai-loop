#!/usr/bin/env bash
set -euo pipefail

base_url="${WORKER_BASE_URL:-https://baibai-loop.koumatsumoto.workers.dev}"
verification_dir="$(mktemp -d /tmp/baibai-worker-verify.XXXXXX)"

cleanup() {
  case "${verification_dir}" in
    /tmp/baibai-worker-verify.*) rm -r -- "${verification_dir}" ;;
    *) printf 'refusing to remove unexpected verification path: %s\n' "${verification_dir}" >&2 ;;
  esac
}
trap cleanup EXIT

if [[ ! "${base_url}" =~ ^https://[^/?#@[:space:]]+$ ]]; then
  printf 'WORKER_BASE_URL must be an HTTPS origin without userinfo, path, query, fragment, or whitespace\n' >&2
  exit 2
fi

# The password is typed, never passed as an argument or read from a file, so it stays
# out of shell history and process listings. Without a terminal the read reaches EOF and
# `set -e` would end the script before it sends a single request: an empty run must not
# be mistaken for a passing verification.
if [[ ! -t 0 ]]; then
  printf 'VIEW_PASSWORD must be typed at a terminal; run this from an interactive shell\n' >&2
  exit 2
fi
read -r -s -p 'VIEW_PASSWORD: ' password
printf '\n'
if [[ -z "${password}" ]]; then
  printf 'VIEW_PASSWORD must not be empty\n' >&2
  exit 2
fi

# A stalled Worker must return control to the operator. Do not load a user curl
# config, trace credentials, follow redirects or print the response body.
http_code() {
  local stage="$1" status rc
  shift
  status="$(curl --disable --silent --max-time 30 --output /dev/null --write-out '%{http_code}' "$@")" || {
    rc=$?
    printf '%s: HTTP transfer failed (curl %s); no HTTP status verified\n' "${stage}" "${rc}" >&2
    return "${rc}"
  }
  printf '%s' "${status}"
}

request() {
  local path="$1"
  local token="$2"
  local label="$3"
  local expected_status="$4"
  local slug status headers
  slug="$(printf '%s' "${path}" | tr -c '[:alnum:]' '_')"
  headers="${verification_dir}/${label}-${slug}.headers"
  local -a auth=()
  if [[ -n "${token}" ]]; then auth=(--header @-); fi
  status="$(http_code "${label} ${path}" "${auth[@]}" --dump-header "${headers}" "${base_url}${path}" <<<"Authorization: Bearer ${token}")"

  if [[ "|${expected_status}|" != *"|${status}|"* ]]; then
    printf '%s %s: expected HTTP %s, got %s\n' \
      "${label}" "${path}" "${expected_status}" "${status}" >&2
    return 1
  fi
  if ! awk 'BEGIN { found=0 } tolower($0) ~ /^cache-control:[[:space:]]*no-store\r?$/ { found=1 } END { exit !found }' "${headers}"; then
    printf '%s %s: Cache-Control: no-store is missing\n' "${label}" "${path}" >&2
    return 1
  fi
  if ! awk 'BEGIN { found=0 } tolower($0) ~ /^strict-transport-security:/ { found=1 } END { exit !found }' "${headers}"; then
    printf '%s %s: Strict-Transport-Security is missing\n' "${label}" "${path}" >&2
    return 1
  fi
  if awk 'tolower($0) ~ /^access-control-allow-origin:/ { found=1 } END { exit !found }' "${headers}"; then
    printf '%s %s: unexpected CORS response header\n' "${label}" "${path}" >&2
    return 1
  fi
  if [[ "${expected_status}" == *'|'* ]]; then
    printf '%s: HTTP %s (accepted: %s)\n' "${path}" "${status}" "${expected_status}"
  fi
}

# Verify the same route inventory that the Worker and generated view tests use.
contract="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../contracts" && pwd)/routes.json"
route_lines="$(node -e '
const { computed, routes, independent } = require(process.argv[1]);
for (const path of [...computed, ...Object.keys(routes)]) {
  console.log(path, independent.includes(path) ? "200|404" : "200");
}
' "${contract}")"
mapfile -t paths <<< "${route_lines}"

for route in "${paths[@]}"; do
  read -r path expected <<<"${route}"
  request "${path}" '' missing 401
  request "${path}" 'definitely-not-the-view-password' wrong 401
  request "${path}" "${password}" correct "${expected}"
done

# Keep a deployed negative check for private reports and raw storage. The Worker
# suite owns the retired URL inventory; ordinary acceptance follows current routes.
request /api/investment-proposals '' missing 401
request /api/investment-proposals 'definitely-not-the-view-password' wrong 401
request /api/investment-proposals "${password}" correct 404
request /api/lake/current "${password}" correct 404

http_status="$(http_code 'HTTP origin' --max-redirs 0 "${base_url/https:/http:}/")"
if [[ "${http_status}" != 308 ]]; then
  printf 'HTTP origin: expected redirect 308, got %s\n' "${http_status}" >&2
  exit 1
fi

printf 'HTTP smoke verified status and headers for %s API paths and negative probes; HTTP origin returned 308. Redirect target and response bodies not checked.\n' "${#paths[@]}"
