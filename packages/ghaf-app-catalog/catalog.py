#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import argparse
import concurrent.futures
import functools
import graphlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

STORE_PATH = re.compile(
    r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[a-zA-Z0-9+._?=-]{1,211}"
)
RESOLVE = """
{ ref, locked, system, ids }:
let
  source = builtins.getFlake (if ref == "" then
    builtins.flakeRefToString (builtins.fromJSON locked) else ref);
  pkgs = source.legacyPackages.${system};
  resolve = id:
    let
      pkg = builtins.foldl' (set: key: set.${key}) pkgs
        (builtins.filter builtins.isString (builtins.split "[.]" id));
      bin = pkgs.lib.getBin pkg;
    in {
      inherit id system;
      name = pkg.meta.fullName or pkg.pname;
      description = pkg.meta.description or "";
      version = pkg.version;
      sourceRevision = source.rev;
      storePath = bin.outPath;
      entryPoint = pkgs.lib.getExe' pkg (pkg.meta.mainProgram or (throw "No declared main program for ${id}"));
    };
in { apps = map resolve (builtins.fromJSON ids); }
"""


def validate_path(path):
    if not STORE_PATH.fullmatch(path):
        raise ValueError(f"invalid Nix store path {path!r}")
    return path


def resolve(args):
    locked = {}
    if not args.nixpkgs:
        lock = json.loads(Path("flake.lock").read_text())
        node = lock["nodes"][lock["root"]]["inputs"]["nixpkgs"]
        locked = lock["nodes"][node]["locked"]
    return json.loads(
        subprocess.check_output(
            [
                "nix",
                "eval",
                "--json",
                "--expr",
                RESOLVE,
                "apps",
                "--option",
                "pure-eval",
                "true",
                "--option",
                "allow-import-from-derivation",
                "false",
                "--max-jobs",
                "0",
                "--option",
                "builders",
                "",
                "--no-accept-flake-config",
                "--argstr",
                "ref",
                args.nixpkgs or "",
                "--argstr",
                "locked",
                json.dumps(locked),
                "--argstr",
                "system",
                args.system,
                "--argstr",
                "ids",
                json.dumps(args.apps),
            ]
        )
    )


def cache_fields(url):
    request = urllib.request.Request(url, headers={"User-Agent": "ghaf-app-catalog/1"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        if error.code == 404 or error.code == 410:
            raise FileNotFoundError(url) from error
        raise
    except urllib.error.URLError as error:
        if isinstance(error.reason, FileNotFoundError):
            raise FileNotFoundError(url) from error
        raise
    if len(data) > 1024 * 1024:
        raise ValueError("oversized cache metadata")
    return dict(
        line.split(": ", 1) for line in data.decode().splitlines() if ": " in line
    )


class BinaryCaches:
    def __init__(self, urls):
        self.urls = urls
        self.caches = None
        self.offline = False
        self.lookup = functools.cache(self._lookup)

    def connect(self):
        if not self.urls:
            raise ValueError("no binary caches configured")
        self.caches = []
        for url in dict.fromkeys(url.rstrip("/") for url in self.urls):
            parsed = urllib.parse.urlsplit(url)
            if (
                parsed.scheme not in {"https", "http", "file"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"expected an HTTP(S) or file binary cache URL: {url}")
            try:
                if cache_fields(url + "/nix-cache-info")["StoreDir"] != "/nix/store":
                    raise ValueError("incompatible cache StoreDir")
                self.caches.append(url)
            except (OSError, KeyError, ValueError) as error:
                print(f"{url}: {error}", file=sys.stderr)
                self.offline = True

    def _lookup(self, path):
        digest = Path(path).name.split("-", 1)[0]
        offline = self.offline
        for cache in self.caches:
            try:
                fields = cache_fields(f"{cache}/{digest}.narinfo")
                if fields["StorePath"] != path:
                    continue
                if not fields["URL"] or not fields["NarHash"]:
                    raise ValueError("incomplete NAR metadata")
                refs = [
                    validate_path("/nix/store/" + name)
                    for name in fields.get("References", "").split()
                ]
                size = int(fields["NarSize"])
                compressed = int(fields["FileSize"]) if "FileSize" in fields else None
                if size <= 0 or (compressed is not None and compressed <= 0):
                    raise ValueError("invalid NAR size")
                return "available", cache, refs, size, compressed
            except FileNotFoundError:
                continue
            except (OSError, KeyError, ValueError) as error:
                print(f"{cache} ({path}): {error}", file=sys.stderr)
                offline = True
        return ("unreachable" if offline else "missing"), None, [], 0, None

    def closure(self, root, base, local=None):
        def lookup(path):
            if local is not None and path in local:
                return "available", None, local[path], 0, 0
            return self.lookup(path)

        frontier = {validate_path(root)} - base
        graph = {}
        sources = {}
        size = 0
        compressed_sizes = []
        problems = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            while frontier:
                paths = sorted(frontier)
                if self.caches is None and (
                    local is None or any(p not in local for p in paths)
                ):
                    self.connect()
                frontier = set()
                for path, (status, cache, refs, nar_size, file_size) in zip(
                    paths, pool.map(lookup, paths)
                ):
                    if status != "available":
                        problems[path] = status
                    graph[path] = set(refs) - base - {path}
                    frontier.update(graph[path])
                    sources[path] = cache
                    size += nar_size
                    compressed_sizes.append(file_size)
                frontier.difference_update(graph)
        status = (
            "missing"
            if "missing" in problems.values()
            else "unreachable"
            if problems
            else "available"
        )
        result = {
            "availability": status,
            "closureSize": None if problems else size,
            "downloadSize": None
            if problems or None in compressed_sizes
            else sum(compressed_sizes),
            "paths": []
            if problems
            else [
                {"path": path, "cache": sources[path]}
                for path in graphlib.TopologicalSorter(graph).static_order()
                if sources[path] is not None
            ],
            "problems": problems,
        }
        if local is not None:
            result["localPaths"] = [path for path in graph if path in local]
        return result


def main():
    parser = argparse.ArgumentParser(
        description="Check exact Nix application closures against binary caches"
    )
    parser.add_argument("--system", choices=("x86_64-linux", "aarch64-linux"))
    parser.add_argument(
        "--nixpkgs",
        help="locked package flake reference (default: nixpkgs in ./flake.lock)",
    )
    parser.add_argument(
        "--cache",
        action="append",
        help="binary cache URL (repeatable, defaults to Nix substituters)",
    )
    parser.add_argument(
        "--check", metavar="OUT_PATH", help="recheck an already resolved output"
    )
    parser.add_argument(
        "--base-paths",
        type=Path,
        help="file of closure-complete base store paths, one per line",
    )
    parser.add_argument(
        "--local-references",
        type=Path,
        help="JSON map of paths present in the guest store to their registered references",
    )
    parser.add_argument(
        "--base-revision", help="AppVM base revision for launch evidence"
    )
    parser.add_argument(
        "--launch-evidence",
        type=Path,
        help="JSON array of test records with outPath, baseRevision, passed and evidence",
    )
    parser.add_argument(
        "apps", nargs="*", help="package attributes in the pinned package set"
    )
    args = parser.parse_args()
    if bool(args.base_revision) != bool(args.launch_evidence):
        parser.error("--base-revision and --launch-evidence must be specified together")
    if args.check:
        if args.apps or args.system or args.nixpkgs or args.launch_evidence:
            parser.error(
                "--check takes only a store path, --cache, --base-paths and --local-references"
            )
    elif not args.apps or not args.system or args.base_paths or args.local_references:
        parser.error("catalog generation requires --system and app attributes")
    urls = args.cache
    if urls is None:
        urls = json.loads(subprocess.check_output(["nix", "config", "show", "--json"]))[
            "substituters"
        ]["value"]
    caches = BinaryCaches(urls)
    if args.check:
        base = (
            set(map(validate_path, args.base_paths.read_text().splitlines()))
            if args.base_paths
            else set()
        )
        local = (
            {
                validate_path(path): list(map(validate_path, refs))
                for path, refs in json.loads(args.local_references.read_text()).items()
            }
            if args.local_references
            else None
        )
        result = caches.closure(args.check, base, local)
    else:
        apps = resolve(args)
        tests = (
            json.loads(args.launch_evidence.read_text()) if args.launch_evidence else []
        )
        passed = {
            test["outPath"]: test
            for test in tests
            if test["baseRevision"] == args.base_revision
            and test["passed"] is True
            and isinstance(test["evidence"], str)
            and test["evidence"].strip()
        }
        for app in apps:
            app["outPath"] = app.pop("storePath")
            app["launchTest"] = passed.get(app["outPath"])
            if not re.fullmatch(
                re.escape(app["outPath"]) + r"/bin/[a-zA-Z0-9+._=-]+", app["entryPoint"]
            ):
                raise ValueError(f"invalid package entry point for {app['id']}")
            check = caches.closure(app["outPath"], set())
            del check["paths"]
            app.update(check)
        result = {"schemaVersion": 1, "apps": apps}
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"ghaf-app-catalog: {error}")
