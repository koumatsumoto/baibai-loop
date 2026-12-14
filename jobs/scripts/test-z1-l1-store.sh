#!/usr/bin/env bash
set -euo pipefail
script="$(dirname "$0")/z1-l1-store.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin" "$work/input" "$work/bucket"
export PATH="$work/bin:$PATH" FAKE_BUCKET="$work/bucket" FAKE_EVENTS="$work/events"
export R2_ACCOUNT_ID=test R2_ACCESS_KEY_ID=test R2_SECRET_ACCESS_KEY=test
cat >"$work/bin/aws" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
operation=$2
shift 2
while (( $# )); do
  case $1 in
    --key) key=$2; shift 2 ;;
    --body) body=$2; shift 2 ;;
    --if-none-match) [[ "$2" == '*' ]]; conditional=true; shift 2 ;;
    --*) shift 2 ;;
    *) output=$1; shift ;;
  esac
done
dest="$FAKE_BUCKET/$key"
printf '%s %s\n' "$operation" "${key##*/}" >>"$FAKE_EVENTS"
case "$operation" in
  put-object)
    [[ "${conditional:-}" == true && ! -e "$dest" && "${key##*/}" != "${FAIL_OBJECT:-}" ]]
    mkdir -p "$(dirname "$dest")"
    cp -- "$body" "$dest"
    ;;
  get-object) cp -- "$dest" "$output" ;;
  *) exit 91 ;;
esac
MOCK
chmod +x "$work/bin/aws"
printf stock >"$work/input/stock.html"
printf flow >"$work/input/flow.html"
write_manifest() {
  jq -n --arg s "$(sha256sum "$work/input/stock.html"|cut -d' ' -f1)" \
    --arg f "$(sha256sum "$work/input/flow.html"|cut -d' ' -f1)" --arg time "$1" \
    '{releaseDate:"2026-12-10", tables:[], originals:[{file:"stock.html",sha256:$s,retrievedAt:$time},{file:"flow.html",sha256:$f,retrievedAt:$time}]}' >"$work/input/release.json"
}
write_manifest first
bash "$script" "$work/input"
readarray -t receipts < <(find "$FAKE_BUCKET" -name release.json)
test "${#receipts[@]}" -eq 1
cmp -- "${receipts[0]}" "$work/input/release.json"
test "$(tail -n2 "$FAKE_EVENTS")" = $'put-object release.json\nget-object release.json'
write_manifest repeated
bash "$script" "$work/input"
test "$(jq -r '.originals[0].retrievedAt' "${receipts[0]}")" = first
printf corrected >"$work/input/flow.html"
write_manifest amended
if FAIL_OBJECT=flow.html bash "$script" "$work/input"; then
  printf 'Unexpected success for a half-write\n' >&2
  exit 1
fi
test "$(find "$FAKE_BUCKET" -name release.json | wc -l)" -eq 1
bash "$script" "$work/input"
test "$(find "$FAKE_BUCKET" -name release.json | wc -l)" -eq 2
