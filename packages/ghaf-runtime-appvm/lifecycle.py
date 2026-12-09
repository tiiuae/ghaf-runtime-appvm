# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0

import argparse
import fcntl
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

CONFIG = Path("/etc/ghaf/runtime-appvm")
ROOT = Path("/persist/runtime-appvm")
ONLINE = Path("/persist/ghaf-runtime-catalog/catalog.json")
REQUEST = Path("/run/ghaf-runtime-request/request.json")
RESPONSE = Path("/run/ghaf-runtime-response/result.json")
PROFILE = Path("/nix/var/nix/profiles/ghaf-runtime-app")
BASE_STORE = Path("/nix/.ro-store")
PRIVATE_STORE = Path("/nix/.rw-store")
STORE_PATH = re.compile(
    r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[a-zA-Z0-9+._?=-]{1,211}"
)
APP_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}")


def verify_app(app, system):
    if not APP_ID.fullmatch(app["id"]) or app["system"] != system:
        raise ValueError("invalid application identifier or guest architecture")
    out = app["outPath"]
    if not STORE_PATH.fullmatch(out) or out.endswith(".drv"):
        raise ValueError("expected an exact output store path")
    entry = Path(app["entryPoint"])
    if (
        entry.parent != Path(out) / "bin"
        or not re.fullmatch(r"[a-zA-Z0-9+._=-]+", entry.name)
        or str(entry) != app["entryPoint"]
        or entry.name in (".", "..")
    ):
        raise ValueError("invalid application entry point")


def write_json(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            json.dump(data, tmp)
            tmp.flush()
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            name.replace(path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            name.unlink(missing_ok=True)


def read_response(path):
    # A guest controls this directory. Never follow links, open devices, or block on a FIFO.
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("invalid guest response file")
        with open(f"/proc/self/fd/{fd}", "rb") as stream:
            data = stream.read(8193)
        if len(data) > 8192:
            raise ValueError("oversized guest response")
        return json.loads(data)
    finally:
        os.close(fd)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


@contextmanager
def locked(path):
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def checked_closure(app, local, *, input_json=None):
    return json.loads(
        run(
            "ghaf-app-catalog",
            "--check",
            app["outPath"],
            "--local-references",
            local,
            input=input_json,
            stdout=subprocess.PIPE,
        ).stdout
    )


def check_summary(result):
    return {
        key: result[key]
        for key in ("availability", "closureSize", "downloadSize", "requiredBytes")
    }


class Host:
    def __init__(self, root, config, catalog, base_revision=None, online=None):
        self.root = root
        self.config = config
        self.base_revision = base_revision
        self.catalog = catalog
        self.online = online
        self.state = root / "applications.json"

    def records(self):
        try:
            records = json.loads(self.state.read_text())
            for record in records.values():
                if record["state"] == "installed" and not record.get(
                    "closurePreserved"
                ):
                    record["state"] = "needs repair"
            return records
        except FileNotFoundError:
            return {}

    def catalog_apps(self):
        try:
            source = (
                self.online if self.online and self.online.exists() else self.catalog
            )
            catalog = json.loads(source.read_text())
        except FileNotFoundError:
            return {}
        if catalog["schemaVersion"] != 1:
            raise ValueError("unsupported application catalog")
        return {
            row["id"]: row
            for row in catalog["apps"]
            if row["system"] == self.config["system"]
        }

    def slots(self, records):
        used = {item["vm"] for item in records.values()}
        return [vm for vm in self.config["slots"] if vm not in used]

    def check(self, app, records):
        rec = records.get(app["id"])
        if rec and rec["state"] in ("installing", "needs repair"):
            reply = self.guest_request(app, rec["vm"], "check")["check"]
            result = check_summary(reply)
            capacity = reply["freeBytes"]
        else:
            result = checked_closure(app, CONFIG / "base-references.json")
            result.pop("paths")
            local = result.pop("localPaths")
            sizes = json.loads((CONFIG / "base-sizes.json").read_text())
            result["requiredBytes"] = snapshot_requirement(
                result, (sizes[path] for path in local)
            )
            capacity = self.config["guestCapacityBytes"]
        free = min(shutil.disk_usage(self.root).free, capacity)
        return {
            **result,
            "freeBytes": free,
            "enoughSpace": result["requiredBytes"] is not None
            and free >= result["requiredBytes"],
            "slotAvailable": app["id"] in records or bool(self.slots(records)),
        }

    def request(self, vm, message):
        write_json(self.root / "requests" / vm / "request.json", message, 0o644)

    def guest_request(self, app, vm, action):
        pending = self.root / "requests" / vm / "pending"
        pending.parent.mkdir(parents=True, exist_ok=True)
        if not pending.exists():
            # A running legacy or ready guest has no pending-request worker.
            run("ghaf-runtime-slot", "stop", vm, stdout=sys.stderr)
            pending.touch()
        token = uuid.uuid4().hex
        self.request(vm, {"action": action, "token": token, "app": app})
        run("ghaf-runtime-slot", "start", vm, stdout=sys.stderr)
        end = time.monotonic() + 1800
        while time.monotonic() < end:
            try:
                reply = read_response(self.root / "responses" / vm / "result.json")
            except FileNotFoundError:
                reply = {}
            if reply.get("token") == token:
                if reply.get("ok") is not True:
                    raise ValueError(
                        str(reply.get("error", "guest installation failed"))[:2048]
                    )
                return reply
            time.sleep(1)
        raise ValueError("guest request timed out; retry to resume")

    def install_guest(self, app, vm):
        reply = self.guest_request(app, vm, "install")
        if reply.get("closurePreserved") is not True:
            raise ValueError("restart the slot with the updated guest installer")
        (self.root / "requests" / vm / "pending").unlink()
        self.request(vm, {"action": "ready", "app": app})

    def launch_app(self, vm):
        run("ghaf-runtime-slot", "start", vm, stdout=sys.stderr)
        cli = ["givc-cli", *self.config["givcArgs"]]
        deadline = time.monotonic() + 120
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                # The admin forwards this request to the registered guest user agent.
                run(
                    *cli,
                    "get-status",
                    vm,
                    f"givc-{vm}.service",
                    timeout=min(remaining, 5),
                    stdout=subprocess.DEVNULL,
                )
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                time.sleep(min(2, max(0, deadline - time.monotonic())))
        else:
            raise ValueError(
                f"GIVC agent on {vm} did not become ready within 120 seconds"
            )
        run(*cli, "start", "app", "--vm", vm, "runtime-app", stdout=sys.stderr)

    def destroy(self, vm):
        self.request(vm, {"action": "delete"})
        run("ghaf-runtime-slot", "destroy", vm, stdout=sys.stderr)

    def run(self, action, app_id=None, expect_output=None):
        self.root.mkdir(parents=True, exist_ok=True)
        if action == "list":
            apps = {
                name: {**app, "vm": None, "state": "available"}
                for name, app in self.catalog_apps().items()
            }
            for name, rec in self.records().items():
                apps[name] = {**rec["app"], "vm": rec["vm"], "state": rec["state"]}
            return {
                "schemaVersion": 1,
                "baseRevision": self.base_revision,
                "apps": list(apps.values()),
            }
        records = self.records()
        if action == "recover":
            for name, rec in records.items():
                if rec["state"] == "deleting":
                    self.run_slot("recover", name, rec, None)
            return {"recovered": True}
        if action not in ("check", "install", "launch", "delete"):
            raise ValueError("unknown operation")
        fresh = False
        rec = records.get(app_id)
        if rec is None and action in ("install", "check"):
            app = self.lookup(records, app_id, expect_output)
            check = self.check(app, records)
            if action == "check":
                return check
            self.require_available(check)
            with locked(self.root / "lock"):
                records = self.records()
                rec = records.get(app_id)
                app = self.lookup(records, app_id, app["outPath"])
                if rec is None:
                    slots = self.slots(records)
                    if not slots:
                        raise ValueError("no free AppVM slots")
                    rec = records[app_id] = {
                        "app": app,
                        "state": "installing",
                        "vm": slots[0],
                        "generation": uuid.uuid4().hex,
                    }
                    write_json(self.state, records)
                    fresh = True
        if not rec:
            if action == "delete":
                return {"id": app_id, "state": "available", "vm": None}
            raise ValueError("application must be installed before launch")
        return self.run_slot(action, app_id, rec, expect_output, fresh)

    @staticmethod
    def require_available(check):
        if check["availability"] != "available":
            raise ValueError("binary cache: " + check["availability"])
        if not check["enoughSpace"]:
            raise ValueError("insufficient space")
        if not check["slotAvailable"]:
            raise ValueError("no free AppVM slots")

    def save_record(self, app_id, record):
        with locked(self.root / "lock"):
            records = self.records()
            if record is None:
                del records[app_id]
            else:
                records[app_id] = record
            write_json(self.state, records)

    def run_slot(self, action, app_id, assignment, expect_output, fresh=False):
        vm = assignment["vm"]
        with locked(self.root / f"{vm}.lock"):
            records = self.records()
            rec = records.get(app_id)
            if (
                not rec
                or rec["vm"] != vm
                or rec.get("generation") != assignment.get("generation")
            ):
                if action == "recover" or (action == "delete" and not rec):
                    return {"id": app_id, "state": "available", "vm": None}
                raise ValueError("slot assignment changed; retry the operation")
            if action in ("recover", "delete"):
                if action == "recover" and rec["state"] != "deleting":
                    return
                rec["state"] = "deleting"
                self.save_record(app_id, rec)
                self.destroy(vm)
                self.save_record(app_id, None)
                return {"id": app_id, "state": "available", "vm": None}
            if rec["state"] == "deleting":
                raise ValueError("application is being deleted and is not installed")
            app = self.lookup(records, app_id, expect_output)
            if action == "check":
                return self.check(app, records)
            if rec["state"] == "installing":
                if action != "install":
                    raise ValueError("application must be installed before launch")
                if not fresh:
                    self.require_available(self.check(app, records))
            if rec["state"] != "installed":
                self.install_guest(app, vm)
                rec.update(state="installed", closurePreserved=True)
                self.save_record(app_id, rec)
            if action == "launch":
                self.launch_app(vm)
            return {"id": app_id, "state": rec["state"], "vm": vm}

    def lookup(self, records, app_id, expect_output):
        app = (
            records[app_id]["app"]
            if app_id in records
            else self.catalog_apps().get(app_id)
        )
        if app is not None:
            verify_app(app, self.config["system"])
        if expect_output is not None and (
            app is None or app["outPath"] != expect_output
        ):
            raise ValueError(
                "application selection changed; refresh the catalog and select it again"
            )
        if app is None:
            raise ValueError("unknown application")
        return app


def copy_bytes(path):
    # EROFS allocation cannot predict ext4 usage. Round every entry to a 4 KiB
    # block and allow for its directory entry, including when cp breaks hard links.
    info = path.lstat()
    size = 512 + max(4096, (info.st_size + 4095) // 4096 * 4096)
    if stat.S_ISDIR(info.st_mode):
        size += sum(copy_bytes(child) for child in path.iterdir())
    return size


def snapshot_requirement(result, sizes):
    if result["closureSize"] is None:
        return None
    # Staging directory, store subdirectory and output marker.
    return result["closureSize"] + 3 * 4096 + sum(sizes)


def snapshot_complete(output):
    snapshot = PRIVATE_STORE / "app-base"
    if snapshot.exists():
        if (snapshot / "output").read_text() != output:
            raise ValueError(
                "saved dependencies belong to a different application output"
            )
        return True
    return False


def base_paths(closure):
    for path in closure:
        source = BASE_STORE / Path(path).name
        if os.path.lexists(source):
            yield source


def preserve_base_paths(output, closure):
    if snapshot_complete(output):
        return
    staging = PRIVATE_STORE / "app-base.new"
    store = staging / "store"
    store.mkdir(parents=True)
    try:
        for source in base_paths(closure):
            run("cp", "-a", "--", source, store)
        (staging / "output").write_text(output)
        os.sync()
        staging.rename(PRIVATE_STORE / "app-base")
    finally:
        if staging.exists():
            shutil.rmtree(staging)


NIX = (
    "nix",
    "--extra-experimental-features",
    "nix-command",
    "--max-jobs",
    "0",
    "--option",
    "builders",
    "",
    "--option",
    "require-sigs",
    "true",
)


def guest_closure(app):
    # A previous interrupted copy is discarded before measuring the free space for its retry.
    staging = PRIVATE_STORE / "app-base.new"
    if staging.exists():
        shutil.rmtree(staging)
    registered = json.loads(
        run(
            *NIX,
            "path-info",
            "--all",
            "--json",
            "--json-format",
            "1",
            stdout=subprocess.PIPE,
        ).stdout
    )
    local = {
        path: info["references"]
        for path, info in registered.items()
        if os.path.lexists(path)
    }
    if app["outPath"] in local:
        closure = run(
            *NIX, "path-info", "--recursive", app["outPath"], stdout=subprocess.PIPE
        ).stdout.splitlines()
        if all(path in local for path in closure):
            result = {
                "availability": "available",
                "closureSize": 0,
                "downloadSize": 0,
                "paths": [],
            }
            return guest_requirement(app, result, closure)
    result = checked_closure(app, "/dev/stdin", input_json=json.dumps(local))
    paths = itertools.chain(
        result.pop("localPaths"), (item["path"] for item in result["paths"])
    )
    return guest_requirement(app, result, paths)


def guest_requirement(app, result, paths):
    result["requiredBytes"] = result["closureSize"]
    if result["availability"] == "available" and not snapshot_complete(app["outPath"]):
        result["requiredBytes"] = snapshot_requirement(
            result, (copy_bytes(path) for path in base_paths(paths))
        )
    return result


def install_output(app):
    result = guest_closure(app)
    if result["availability"] != "available":
        raise ValueError("binary cache: " + result["availability"])
    if result["requiredBytes"] > shutil.disk_usage(PRIVATE_STORE).free:
        raise ValueError("insufficient free space in guest Nix store")
    for cache, paths in itertools.groupby(
        result["paths"], key=lambda item: item["cache"]
    ):
        run(
            *NIX,
            "copy",
            "--no-recursive",
            "--from",
            cache,
            "--stdin",
            input="\n".join(item["path"] for item in paths),
        )
    closure = run(
        *NIX, "path-info", "--recursive", app["outPath"], stdout=subprocess.PIPE
    ).stdout.splitlines()
    # Older guests kept the Nix database across upgrades even when base files disappeared.
    missing = [path for path in closure if not os.path.lexists(path)]
    if missing:
        run(*NIX, "store", "repair", *missing)
        if any(not os.path.lexists(path) for path in missing):
            raise ValueError("installed dependency is missing after repair")
    preserve_base_paths(app["outPath"], closure)
    entry = Path(app["entryPoint"])
    if not entry.is_file() or not os.access(entry, os.X_OK):
        raise ValueError("application entry point is missing or not executable")
    # Keep a direct store GC root even on guests without the default gcroots/profiles link.
    root = Path("/nix/var/nix/gcroots/ghaf-runtime-app")
    for link in (root, PROFILE):
        tmp = link.with_name(link.name + ".new")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(app["outPath"])
        tmp.replace(link)
    # Persist the store, its database and the profile before acknowledging installation.
    os.sync()


def guest():
    if not REQUEST.exists():
        return
    request = json.loads(REQUEST.read_text())
    if request["action"] not in ("check", "install"):
        return
    token = request["token"]
    if RESPONSE.exists() and read_response(RESPONSE).get("token") == token:
        return
    try:
        app = request["app"]
        verify_app(app, app["system"])
        result = {"token": token, "ok": True}
        if request["action"] == "check":
            result["check"] = check_summary(guest_closure(app))
            result["check"]["freeBytes"] = shutil.disk_usage(PRIVATE_STORE).free
        else:
            install_output(app)
            result["closurePreserved"] = True
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        result = {"token": token, "ok": False, "error": str(error)[:2048]}
    write_json(RESPONSE, result, 0o644)


def launch():
    request = json.loads(REQUEST.read_text())
    if request["action"] != "ready":
        raise ValueError("application is not ready")
    app = request["app"]
    verify_app(app, app["system"])
    if str(PROFILE.readlink()) != app["outPath"]:
        raise ValueError("installed profile differs from assigned application")
    entry = app["entryPoint"]
    os.execl(entry, entry)


def main():
    command = sys.argv.pop(1)
    if command == "base-inventory":
        paths = json.loads(Path(sys.argv[1]).read_text())["closure"]
        directory = Path(sys.argv[2])
        (directory / "references.json").write_text(
            json.dumps({p["path"]: p["references"] for p in paths})
        )
        (directory / "sizes.json").write_text(
            json.dumps({p["path"]: copy_bytes(Path(p["path"])) for p in paths})
        )
    elif command == "guest":
        if sys.argv[1:] == ["--pending"]:
            while (REQUEST.parent / "pending").exists():
                guest()
                time.sleep(2)
        else:
            guest()
    elif command == "launch":
        launch()
    else:
        parser = argparse.ArgumentParser(prog="ghaf-runtime-appvm")
        parser.add_argument(
            "action",
            choices=["list", "check", "install", "launch", "delete", "recover"],
        )
        parser.add_argument("id", nargs="?")
        parser.add_argument("--expect-output", metavar="PATH")
        args = parser.parse_args()
        if args.expect_output is not None and args.action not in ("check", "install"):
            parser.error("--expect-output applies only to check or install")
        if args.action in ("list", "recover"):
            if args.id is not None:
                parser.error("this operation takes no application id")
        elif args.id is None or not APP_ID.fullmatch(args.id):
            parser.error("expected a valid application id")
        config = json.loads((CONFIG / "config.json").read_text())
        host = Host(
            ROOT,
            config,
            CONFIG / "catalog.json",
            (CONFIG / "base-revision").read_text().strip(),
            ONLINE,
        )
        print(json.dumps(host.run(args.action, args.id, args.expect_output)))


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.CalledProcessError,
    ) as error:
        sys.exit(f"runtime AppVM: {error}")
