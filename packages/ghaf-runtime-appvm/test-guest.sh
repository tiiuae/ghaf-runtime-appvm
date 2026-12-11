#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

guest=${1:-ghaf-runtime-guest-install}
guest=$(realpath "$(command -v "$guest")")
catalog=${2:-ghaf-app-catalog}
tmp=$(mktemp -d)
worker=
cleanup() {
  rm -f "$tmp/request/pending"
  if [[ -n $worker ]]; then wait "$worker" || true; fi
  chmod -R u+w "$tmp"
  rm -rf "$tmp"
}
trap cleanup EXIT
mkdir -p "$tmp"/{cache,request,response,home,roots,profiles,base,private}
cache="file://$tmp/cache"
store="local?root=$tmp/store"
store_mounts=(--ro-bind /nix/store /nix/store)
app=$(readlink -f "$(command -v jq)")
out=${app%/bin/jq}
nix key generate-secret --key-name runtime-test-1 >"$tmp/key"
pub=$(nix key convert-secret-to-public <"$tmp/key")
nix copy --to "$cache?secret-key=$tmp/key" "$out" >/dev/null
"$catalog" --check "$out" --cache "$cache" | jq -e '.availability == "available"' >/dev/null
nix-store -qR "$out" | sort >"$tmp/all"
nix-store -q --references "$out" | sort >"$tmp/direct"
dep=$(comm -23 "$tmp/all" "$tmp/direct" | awk -v out="$out" '$0 != out && !seen++')
test -n "$dep"
digest=${dep##*/}
narinfo="$tmp/cache/${digest%%-*}.narinfo"
request() {
  jq -n --arg token "$1" --arg action "${2:-install}" --arg out "$out" --arg app "$app" \
    '{action:$action,token:$token,app:{id:"jq",system:"x86_64-linux",outPath:$out,entryPoint:$app}}' >"$tmp/request/new"
  mv "$tmp/request/new" "$tmp/request/request.json"
}
install() {
  local trusted_key=${1:-$pub}
  if (($#)); then shift; fi
  bwrap --ro-bind / / --dev /dev --proc /proc --bind "$tmp" "$tmp" --tmpfs /run \
    --tmpfs /nix "${store_mounts[@]}" --ro-bind /nix/var /nix/var \
    --ro-bind "$tmp/request" /run/ghaf-runtime-request \
    --bind "$tmp/response" /run/ghaf-runtime-response \
    --bind "$tmp/roots" /nix/var/nix/gcroots --bind "$tmp/profiles" /nix/var/nix/profiles \
    --ro-bind "$tmp/base" /nix/.ro-store --bind "$tmp/private" /nix/.rw-store \
    --setenv TMPDIR "$tmp" --setenv NIX_REMOTE "$store" --setenv HOME "$tmp/home" --setenv XDG_CACHE_HOME "$tmp/home/cache" \
    --setenv NIX_CONFIG "substituters = $cache
trusted-public-keys = $trusted_key
experimental-features = nix-command
narinfo-cache-negative-ttl = 0
narinfo-cache-positive-ttl = 0" "$guest" "$@"
}
await_response() {
  for _ in {1..300}; do
    if jq -e --arg token "$1" '.token == $token' "$tmp/response/result.json" >/dev/null 2>&1; then return; fi
    kill -0 "$worker" || return 1
    sleep 0.1
  done
  return 1
}
mv "$narinfo" "$tmp/removed"
request first
install
jq -e '.token == "first" and .ok == false and (.error | contains("missing"))' "$tmp/response/result.json" >/dev/null
test ! -L "$tmp/profiles/ghaf-runtime-app"
mv "$tmp/removed" "$narinfo"

request untrusted
wrong_key=$(nix key generate-secret --key-name runtime-wrong-1 | nix key convert-secret-to-public)
install "$wrong_key"
jq -e '.token == "untrusted" and .ok == false' "$tmp/response/result.json" >/dev/null
test ! -L "$tmp/profiles/ghaf-runtime-app"

# A second dependency can be served entirely by the guest base.
while read -r base; do
  if [[ $base != "$dep" && $base != "$out" ]] && [[ -z "$(nix-store -q --references "$base" | grep -Fxv "$base" || true)" ]]; then
    break
  fi
done <"$tmp/all"
nix --store "$store" --option trusted-public-keys "$pub" copy --from "$cache" "$base"
cp -a -- "$base" "$tmp/base/"
digest=${base##*/}
mv "$tmp/cache/${digest%%-*}.narinfo" "$tmp/from-base"
# Keep a partially copied private dependency even after the cache removes it.
nix --store "$store" --option trusted-public-keys "$pub" copy --from "$cache" "$dep"
mv "$narinfo" "$tmp/from-private"
"$catalog" --check "$out" --cache "$cache" | jq -e '.availability == "missing"' >/dev/null
request preflight check
touch "$tmp/request/pending"
install "$pub" --pending &
worker=$!
await_response preflight
jq -e --argjson baseBytes "$(du -s -B1 "$tmp/base/${base##*/}" | cut -f1)" '
  .ok and (.check | .availability == "available" and .closureSize > 0
    and .requiredBytes >= .closureSize + $baseBytes and .freeBytes > .requiredBytes)
' "$tmp/response/result.json" >/dev/null
test ! -L "$tmp/profiles/ghaf-runtime-app"
request retry
await_response retry
jq -e '.token == "retry" and .ok == true and .closurePreserved == true' "$tmp/response/result.json" >/dev/null
jq -e '.token == "retry" and .phase == "Activating application" and .downloadSize >= 0' "$tmp/response/progress.json" >/dev/null
rm "$tmp/request/pending"
request ready ready
wait "$worker"
worker=
# An installed cold start exits immediately, even when the previous result is absent.
rm "$tmp/response/result.json"
install "$pub" --pending
test ! -e "$tmp/response/result.json"
test "$(cat "$tmp/private/app-base/output")" = "$out"
diff -r --no-dereference "$base" "$tmp/private/app-base/store/${base##*/}"
test ! -e "$tmp/private/app-base/store/${out##*/}"
test "$(readlink "$tmp/profiles/ghaf-runtime-app")" = "$out"
test -x "$tmp/store$app"
nix --store "$store" path-info -r "$out" | sort | diff -u "$tmp/all" -

# Model a base upgrade that left a registered dependency absent from the mounted store.
nix-store -qR "${guest%/bin/*}" | sort >"$tmp/runtime"
missing=$(comm -23 "$tmp/all" "$tmp/runtime" | awk -v out="$out" -v dep="$dep" -v base="$base" '$0 != out && $0 != dep && $0 != base && !seen++')
test -n "$missing"
chmod u+w "$tmp/store/nix/store" "$tmp/store$missing"
mv "$tmp/store$missing" "$tmp/stale-dependency"
store_mounts=(--bind "$tmp/store/nix/store" /nix/store)
while read -r path; do store_mounts+=(--ro-bind "$path" "$path"); done <"$tmp/runtime"
digest=${out##*/}
mv "$tmp/cache/${digest%%-*}.narinfo" "$tmp/evicted-output"
digest=${missing##*/}
narinfo="$tmp/cache/${digest%%-*}.narinfo"
size=$(awk '$1 == "NarSize:" {print $2}' "$narinfo")
mv "$narinfo" "$tmp/missing-dependency"
request stale check
install
jq -e '.ok and .check.availability == "missing"' "$tmp/response/result.json" >/dev/null
mv "$tmp/missing-dependency" "$narinfo"
request repairable check
install
jq -e --argjson size "$size" '.ok and (.check | .availability == "available" and .closureSize == $size and .requiredBytes == $size)' "$tmp/response/result.json" >/dev/null
request repair
install
jq -e '.ok and .closurePreserved' "$tmp/response/result.json" >/dev/null
diff -r --no-dereference "$tmp/stale-dependency" "$tmp/store$missing"
