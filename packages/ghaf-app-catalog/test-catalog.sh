#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

cli=${1:-ghaf-app-catalog}
system=$(nix eval --impure --raw --expr builtins.currentSystem)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/cache"
cache="file://$tmp/cache"
echo 'StoreDir: /nix/store' >"$tmp/cache/nix-cache-info"

catalog() {
  "$cli" --system "$system" --cache "$1" jq
}

root=$(catalog "$cache" | jq -er '.apps[0].outPath')
nix copy --to "$cache" "$root"
catalog "$cache" | jq -e '.apps[0] | .availability == "available" and .closureSize > 0 and .downloadSize > 0' >/dev/null
nix-store -qR "$root" | sort >"$tmp/full"
nix-store -q --references "$root" | sort >"$tmp/direct"
dep=$(comm -23 "$tmp/full" "$tmp/direct" | sed -n '1p')
test -n "$dep"
nix-store --check-validity "$dep"
digest=${dep##*/}
narinfo="$tmp/cache/${digest%%-*}.narinfo"
mv "$narinfo" "$tmp/removed"
catalog "$cache" | jq -e --arg dep "$dep" '.apps[0] | .availability == "missing" and .problems[$dep] == "missing"' >/dev/null
nix-store -qR "$dep" >"$tmp/base"
"$cli" --check "$root" --cache "$cache" --base-paths "$tmp/base" | jq -e --arg root "$root" '.availability == "available" and .paths[-1].path == $root' >/dev/null
nix path-info --recursive --json --json-format 1 "$dep" | jq 'map_values(.references)' >"$tmp/local.json"
"$cli" --check "$root" --cache "$cache" --local-references "$tmp/local.json" |
  jq -e --slurpfile local "$tmp/local.json" '.availability == "available" and (.localPaths | sort) == ($local[0] | keys) and .downloadSize > 0' >/dev/null
"$cli" --check "$dep" --cache file:///no-such-cache --local-references "$tmp/local.json" 2>"$tmp/cache-errors" |
  jq -e --slurpfile local "$tmp/local.json" '.availability == "available" and (.localPaths | sort) == ($local[0] | keys) and .downloadSize == 0 and .closureSize == 0' >/dev/null
test ! -s "$tmp/cache-errors"
mv "$tmp/removed" "$narinfo"
catalog "$cache" | jq -e '.apps[0].availability == "available"' >/dev/null
catalog http://127.0.0.1:1 | jq -e '.apps[0].availability == "unreachable"' >/dev/null

jq -n --arg path "$root" '[{outPath: $path, baseRevision: "tested", passed: true, evidence: "ci/run/42"}]' >"$tmp/evidence"
"$cli" --system "$system" --cache "$cache" --base-revision tested --launch-evidence "$tmp/evidence" jq |
  jq -e --arg path "$root" '.apps[0].launchTest | .outPath == $path and .evidence == "ci/run/42"' >/dev/null
"$cli" --system "$system" --cache "$cache" --base-revision different --launch-evidence "$tmp/evidence" jq |
  jq -e '.apps[0].launchTest == null' >/dev/null

mkdir "$tmp/fixture"
cat >"$tmp/fixture/flake.nix" <<'NIX'
{
  outputs = { self }: {
    legacyPackages = import (derivation {
      name = "catalog-test-forbidden-ifd";
      system = "x86_64-linux";
      builder = "/must-not-run";
    });
  };
}
NIX
ref="path:$tmp/fixture?narHash=$(nix hash path "$tmp/fixture")"
if "$cli" --nixpkgs "$ref" --system "$system" --cache "$cache" jq >/dev/null 2>"$tmp/error"; then
  exit 1
fi
grep -q 'allow-import-from-derivation.*disabled' "$tmp/error"
