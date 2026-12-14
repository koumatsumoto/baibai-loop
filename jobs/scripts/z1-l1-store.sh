#!/usr/bin/env bash
set -euo pipefail
umask 077

dir=${1:?Usage: z1-l1-store.sh VALIDATED_OUTPUT_DIR}
release="$(jq -er '.releaseDate | select(test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$"))' "$dir/release.json")"
for name in stock.html flow.html; do
  expected="$(jq -er --arg name "$name" '.originals[] | select(.file == $name) | .sha256' "$dir/release.json")"
  actual="$(sha256sum "$dir/$name" | cut -d' ' -f1)"
  [[ "$expected" == "$actual" ]] || { echo "Original SHA mismatch: $name" >&2; exit 1; }
done

export AWS_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID:?}"
export AWS_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY:?}"
export AWS_DEFAULT_REGION=auto AWS_PAGER="" AWS_MAX_ATTEMPTS=1
endpoint="https://${R2_ACCOUNT_ID:?}.r2.cloudflarestorage.com"
bucket="${R2_STORES_BUCKET:-baibai-stores}"
pair="$(sha256sum "$dir/stock.html" "$dir/flow.html" | cut -d' ' -f1 | sha256sum | cut -d' ' -f1)"
prefix="economic-native/frb-z1/v1/releases/$release/$pair"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

store() {
  local name=$1 acknowledged=true
  # Conditional creates never alter an earlier receipt. A lost response is
  # accepted only if the subsequent GET proves exactly the requested bytes.
  aws s3api put-object --endpoint-url "$endpoint" --bucket "$bucket" \
    --key "$prefix/$name" --body "$dir/$name" --if-none-match '*' > /dev/null 2>"$work/put-error" ||
    { acknowledged=false; echo "PUT not acknowledged; checking immutable object: $name" >&2; }
  aws s3api get-object --endpoint-url "$endpoint" --bucket "$bucket" \
    --key "$prefix/$name" "$work/$name" > /dev/null
  if [[ "$name" == release.json && "$acknowledged" == false ]]; then
    # Sources/current routing and retrieval timestamps describe the first
    # verified receipt. Never overwrite them merely because it was re-fetched.
    filter='(.originals[] |= del(.retrievedAt, .url)) | (.tables[] |= del(.referenceUrl))'
    jq -S "$filter" "$dir/$name" >"$work/expected-receipt.json"
    jq -S "$filter" "$work/$name" >"$work/saved-receipt.json"
    cmp -- "$work/expected-receipt.json" "$work/saved-receipt.json"
  else
    cmp -- "$dir/$name" "$work/$name"
  fi
}

store stock.html
store flow.html
# Readers recognize a receipt only by this manifest, written after both
# originals have passed readback. Partial historical outputs are not receipts.
store release.json
printf 'FRB Z.1 receipt verified: %s (SHA256 %s)\n' "$prefix" "$(sha256sum "$work/release.json" | cut -d' ' -f1)"
# Only these public Fed observations are surfaced; never echo fetched HTML or credential material.
jq -c '{releaseDate,latestQuarter,originalSha256:[.originals[]|{file,sha256}],totalFlow: [.tables[] | select(.table == "F4.4.t") | .series[] | select(.code == "FA893067205") | .observations[]]}' "$work/release.json"
