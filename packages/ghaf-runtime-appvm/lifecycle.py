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

from metadata import clean_metadata, package_metadata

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
MAX_RESPONSE_BYTES = 8192


def verify_app(app, system):
    if not APP_ID.fullmatch(app["id"]) or app["system"] != system:
        raise ValueError("invalid application identifier or guest architecture")
    out = app["outPath"]
    if not STORE_PATH.fullmatch(out) or out.endswith(".drv"):
        raise ValueError("expected an exact output store path")
    entry = re.fullmatch(
        re.escape(out) + r"/bin/([a-zA-Z0-9+._=-]+)", app["entryPoint"]
    )
    if entry is None or entry.group(1) in (".", ".."):
        raise ValueError("invalid application entry point")


def read_catalog(path, system):
    catalog = json.loads(path.read_text())
    if (
        not isinstance(catalog, dict)
        or catalog.get("schemaVersion") != 1
        or not isinstance(catalog.get("apps"), list)
    ):
        raise ValueError("unsupported application catalog")
    apps = {}
    for app in catalog["apps"]:
        fields = (
            "id",
            "name",
            "description",
            "version",
            "system",
            "outPath",
            "entryPoint",
        )
        if not isinstance(app, dict) or not all(
            isinstance(app.get(k), str) for k in fields
        ):
            raise ValueError("invalid catalog entry")
        verify_app(app, app["system"])
        if app["id"] in apps:
            raise ValueError("duplicate application identifier")
        apps[app["id"]] = {k: app[k] for k in fields}
    return {key: app for key, app in apps.items() if app["system"] == system}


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
            data = stream.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("oversized guest response")
        return json.loads(data)
    finally:
        os.close(fd)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


@contextmanager
def locked(path, *, wait=True):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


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


class InstallCancelled(ValueError):
    pass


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
            source = self.catalog
            if (
                self.config.get("useOnlineCatalog")
                and self.online
                and self.online.exists()
            ):
                source = self.online
            return read_catalog(source, self.config["system"])
        except FileNotFoundError:
            return {}

    def free_slot(self, records):
        used = {item["vm"] for item in records.values()}
        return next((vm for vm in self.config["slots"] if vm not in used), None)

    def check(self, app, records):
        rec = records.get(app["id"])
        vm = rec["vm"] if rec else self.free_slot(records)
        if vm is None:
            return {
                "availability": "unknown",
                "closureSize": None,
                "downloadSize": None,
                "requiredBytes": None,
                "freeBytes": None,
                "enoughSpace": False,
                "slotAvailable": False,
            }
        if rec and rec["state"] == "needs repair":
            reply = self.guest_request(app, rec["vm"], "check")["check"]
            result = check_summary(reply)
            capacity = reply["freeBytes"]
        else:
            if self.config.get("perSlotInventory"):
                inventory = CONFIG / "bases" / vm
                references, sizes_file = (
                    inventory / "references.json",
                    inventory / "sizes.json",
                )
            else:
                references, sizes_file = (
                    CONFIG / "base-references.json",
                    CONFIG / "base-sizes.json",
                )
            result = checked_closure(app, references)
            result.pop("paths")
            local = result.pop("localPaths")
            sizes = json.loads(sizes_file.read_text())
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
            "slotAvailable": True,
        }

    def request(self, vm, message):
        write_json(self.root / "requests" / vm / "request.json", message, 0o644)

    def current_request(self, vm):
        try:
            return json.loads(
                (self.root / "requests" / vm / "request.json").read_text()
            )
        except FileNotFoundError:
            return {}

    def guest_status(self, vm, filename, token):
        if not token:
            return {}
        try:
            reply = read_response(self.root / "responses" / vm / filename)
        except FileNotFoundError:
            return {}
        if isinstance(reply, dict) and reply.get("token") == token:
            return reply
        return {}

    def guest_request(self, app, vm, action):
        pending = self.root / "requests" / vm / "pending"
        pending.parent.mkdir(parents=True, exist_ok=True)
        previous = self.current_request(vm)
        token = previous.get("token")
        same = previous.get("action") == action and previous.get("app") == app
        reply = self.guest_status(vm, "result.json", token) if same else {}
        if (
            action == "install"
            and reply.get("closurePreserved") is True
            and reply.get("ok") is True
        ):
            return reply
        # Reattach after a host timeout/restart. Only a terminal guest outcome
        # permits replacing an install token while its worker may still be active.
        resume = same and token and not reply
        if not pending.exists():
            run("ghaf-runtime-slot", "stop", vm, stdout=sys.stderr)
        if not resume:
            token = uuid.uuid4().hex
            message = {"action": action, "token": token, "app": app}
            if action == "install":
                message["hostFreeBytes"] = shutil.disk_usage(self.root).free
            self.request(vm, message)
        pending.touch()
        run("ghaf-runtime-slot", "start", vm, stdout=sys.stderr)
        end = time.monotonic() + 1800
        while time.monotonic() < end:
            if action == "install" and self.records()[app["id"]]["state"] == "deleting":
                raise InstallCancelled("installation cancelled")
            reply = self.guest_status(vm, "result.json", token)
            if reply:
                if reply.get("ok") is not True:
                    raise ValueError(
                        str(reply.get("error", "guest installation failed"))[:2048]
                    )
                return reply
            time.sleep(1)
        raise ValueError("guest request timed out; retry to resume")

    def mark_ready(self, app, vm, token):
        self.request(vm, {"action": "ready", "app": app, "token": token})
        (self.root / "requests" / vm / "pending").unlink(missing_ok=True)

    def install_guest(self, app, vm):
        reply = self.guest_request(app, vm, "install")
        if reply.get("closurePreserved") is not True:
            raise ValueError("restart the slot with the updated guest installer")
        self.mark_ready(app, vm, reply["token"])
        return clean_metadata(reply.get("desktop"))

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

    def app_lock(self, app_id):
        return self.root / f"app-{app_id}.lock"

    def install_status(self, app_id):
        # The owner holds the app lock from allocation through the final state
        # write. A free lock distinguishes a disconnected caller from a live one.
        with locked(self.app_lock(app_id), wait=False) as owner_absent:
            rec = self.records().get(app_id)
            if not rec or rec["state"] not in ("installing", "failed"):
                return rec
            vm = rec["vm"]
            request = self.current_request(vm)
            token = request.get("token")
            same = request.get("app") == rec["app"] and request.get("action") in (
                "install",
                "ready",
            )
            try:
                progress = self.guest_status(vm, "progress.json", token) if same else {}
            except (OSError, ValueError):
                progress = {}
            if rec["state"] == "installing" and progress.get("phase") in INSTALL_PHASES:
                rec["phase"] = progress["phase"]
            size = progress.get("downloadSize")
            if type(size) is int and size >= 0:
                rec["downloadSize"] = size
            try:
                if owner_absent:
                    reply = self.guest_status(vm, "result.json", token) if same else {}
                    if (
                        reply.get("ok") is True
                        and reply.get("closurePreserved") is True
                    ):
                        self.mark_ready(rec["app"], vm, token)
                        rec["desktop"] = clean_metadata(reply.get("desktop"))
                        self.installed(app_id, rec)
                    elif rec["state"] == "installing":
                        self.failed(
                            app_id,
                            rec,
                            reply.get("error")
                            or "installation interrupted; retry to resume",
                        )
            except InstallCancelled:
                return self.records().get(app_id)
            except (OSError, ValueError) as error:
                if owner_absent and rec["state"] == "installing":
                    self.failed(app_id, rec, error)
            return rec

    def run(self, action, app_id=None, expect_output=None):
        self.root.mkdir(parents=True, exist_ok=True)
        records = self.records()
        if action == "list":
            catalog = self.catalog_apps()
            apps = {
                name: {**app, "vm": None, "state": "available", "downloadSize": None}
                for name, app in catalog.items()
            }
            for name, rec in records.items():
                if rec["vm"] not in self.config["slots"] and rec["state"] != "deleting":
                    rec = dict(
                        rec,
                        state="slot unavailable",
                        error="Restore the previous slot count to keep your data, or uninstall and reinstall.",
                    )
                elif rec["state"] in ("installing", "failed"):
                    rec = self.install_status(name)
                if rec:
                    fields = {
                        k: rec[k]
                        for k in (
                            "vm",
                            "state",
                            "phase",
                            "error",
                            "downloadSize",
                            "desktop",
                        )
                        if k in rec
                    }
                    update = (
                        rec["state"] == "installed"
                        and name in catalog
                        and catalog[name]["outPath"] != rec["app"]["outPath"]
                    )
                    row = {
                        **rec["app"],
                        "downloadSize": None,
                        **fields,
                        "updateAvailable": update,
                    }
                    if update:
                        row["availableVersion"] = catalog[name].get("version")
                    apps[name] = row
            return {
                "schemaVersion": 1,
                "baseRevision": self.base_revision,
                "slotCount": len(self.config["slots"]),
                "apps": list(apps.values()),
            }
        if action == "recover":
            for name, rec in records.items():
                if rec["state"] == "deleting":
                    self.run_slot("recover", name, rec, None)
                elif rec["vm"] not in self.config["slots"]:
                    print(
                        f"{name}: slot {rec['vm']} is absent from this image",
                        file=sys.stderr,
                    )
                elif rec["state"] in ("installing", "failed"):
                    self.install_status(name)
            return {"recovered": True}
        if action not in ("check", "install", "launch", "delete"):
            raise ValueError("unknown operation")
        rec = records.get(app_id)
        if action == "delete" and rec and rec["state"] == "installing":
            # Signal the installer before waiting on its lock. Recover can finish
            # this deletion even if either caller disconnects during cancellation.
            with locked(self.root / "lock"):
                latest = self.records()
                current = latest.get(app_id)
                if (
                    current
                    and current["vm"] == rec["vm"]
                    and current.get("generation") == rec.get("generation")
                    and current["state"] == "installing"
                ):
                    current["state"] = "deleting"
                    current.pop("phase", None)
                    write_json(self.state, latest)
        if action == "check" and rec:
            self.allow_check(rec)
        if not rec:
            if action == "delete":
                return {"id": app_id, "state": "available", "vm": None}
            if action == "launch":
                raise ValueError("application must be installed before launch")
            app = self.lookup(records, app_id, expect_output)
            if action == "check":
                return self.check(app, records)
            expect_output = app["outPath"]
        return self.run_slot(action, app_id, rec, expect_output)

    @staticmethod
    def allow_check(rec):
        if rec["state"] in ("installing", "failed"):
            raise ValueError(
                "installation owns this slot; retry Install or delete the application"
            )

    @staticmethod
    def require_available(check):
        if not check["slotAvailable"]:
            raise ValueError("no free AppVM slots")
        if check["availability"] != "available":
            raise ValueError("binary cache: " + check["availability"])
        if not check["enoughSpace"]:
            raise ValueError("insufficient space")

    def save_record(self, app_id, record):
        with locked(self.root / "lock"):
            records = self.records()
            if record is None:
                del records[app_id]
            elif (
                records[app_id]["state"] == "deleting" and record["state"] != "deleting"
            ):
                raise InstallCancelled("installation cancelled")
            else:
                records[app_id] = record
            write_json(self.state, records)

    def installed(self, app_id, rec):
        rec.update(state="installed", closurePreserved=True)
        rec.pop("phase", None)
        rec.pop("error", None)
        self.save_record(app_id, rec)

    def failed(self, app_id, rec, error):
        rec.update(state="failed", error=str(error)[:2048])
        rec.pop("phase", None)
        self.save_record(app_id, rec)

    def allocate(self, app_id, expect_output, records):
        while True:
            vm = self.free_slot(records)
            if vm is None:
                raise ValueError("no free AppVM slots")
            app = self.lookup(records, app_id, expect_output)
            check = self.check(app, records)
            self.require_available(check)
            with locked(self.root / "lock"):
                records = self.records()
                app = self.lookup(records, app_id, app["outPath"])
                # Another app may have taken the checked slot during preflight.
                # A different slot can have a different immutable base.
                if any(rec["vm"] == vm for rec in records.values()):
                    continue
                rec = records[app_id] = {
                    "app": app,
                    "state": "installing",
                    "phase": "Starting AppVM",
                    "vm": vm,
                    "generation": uuid.uuid4().hex,
                    "downloadSize": check.get("downloadSize"),
                }
                write_json(self.state, records)
                return rec

    def run_slot(self, action, app_id, assignment, expect_output):
        with locked(self.app_lock(app_id)):
            records = self.records()
            rec = records.get(app_id)
            if assignment and (
                not rec
                or rec["vm"] != assignment["vm"]
                or rec.get("generation") != assignment.get("generation")
            ):
                if action == "recover" or (action == "delete" and not rec):
                    return {"id": app_id, "state": "available", "vm": None}
                raise ValueError("slot assignment changed; retry the operation")
            if not rec and action == "install":
                rec = self.allocate(app_id, expect_output, records)
                records[app_id] = rec
            if not rec:
                if action == "delete":
                    return {"id": app_id, "state": "available", "vm": None}
                raise ValueError("application must be installed before launch")
            vm = rec["vm"]
            if action in ("recover", "delete"):
                if action == "recover" and rec["state"] != "deleting":
                    return
                rec["state"] = "deleting"
                self.save_record(app_id, rec)
                self.destroy(vm)
                self.save_record(app_id, None)
                return {"id": app_id, "state": "available", "vm": None}
            if vm not in self.config["slots"]:
                raise ValueError("slot unavailable in this image")
            if rec["state"] == "deleting":
                raise ValueError("application is being deleted and is not installed")
            app = self.lookup(records, app_id, expect_output)
            if action == "check":
                self.allow_check(rec)
                if self.current_request(vm).get("action") == "install":
                    raise ValueError("installation owns this slot")
                return self.check(app, records)
            if rec["state"] in ("installing", "failed") and action != "install":
                raise ValueError("application must be installed before launch")
            if rec["state"] != "installed":
                if rec["state"] != "installing":
                    rec.update(state="installing", phase="Starting AppVM")
                    rec.pop("error", None)
                    self.save_record(app_id, rec)
                try:
                    rec["desktop"] = self.install_guest(app, vm)
                except InstallCancelled:
                    raise
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    subprocess.SubprocessError,
                ) as error:
                    self.failed(app_id, rec, error)
                    raise
                self.installed(app_id, rec)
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
    if not snapshot.exists():
        return False
    if (snapshot / "output").read_text() != output:
        raise ValueError("saved dependencies belong to a different application output")
    return True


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


def registered_closure(output):
    result = run(*NIX, "path-info", "--recursive", output, stdout=subprocess.PIPE)
    return result.stdout.splitlines()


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
        closure = registered_closure(app["outPath"])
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


INSTALL_PHASES = (
    "Checking dependencies",
    "Downloading dependencies",
    "Verifying dependencies",
    "Saving base dependencies",
    "Activating application",
)


def install_output(app, progress=lambda *_: None, host_free=None):
    progress("Checking dependencies")
    result = guest_closure(app)
    # network-online can precede working DNS on a cold guest boot.
    for delay in (1, 2, 4):
        if result["availability"] != "unreachable":
            break
        time.sleep(delay)
        result = guest_closure(app)
    if result["availability"] != "available":
        raise ValueError("binary cache: " + result["availability"])
    if host_free is not None and result["requiredBytes"] > host_free:
        raise ValueError("insufficient free space on the host")
    if result["requiredBytes"] > shutil.disk_usage(PRIVATE_STORE).free:
        raise ValueError("insufficient free space in guest Nix store")
    progress("Downloading dependencies", result["downloadSize"])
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
    progress("Verifying dependencies")
    closure = registered_closure(app["outPath"])
    # Older guests kept the Nix database across upgrades even when base files disappeared.
    missing = [path for path in closure if not os.path.lexists(path)]
    if missing:
        run(*NIX, "store", "repair", *missing)
        if any(not os.path.lexists(path) for path in missing):
            raise ValueError("installed dependency is missing after repair")
    progress("Saving base dependencies")
    preserve_base_paths(app["outPath"], closure)
    progress("Activating application")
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
            progress = {"token": token}

            def update(phase, size=None):
                progress["phase"] = phase
                if size is not None:
                    progress["downloadSize"] = size
                write_json(RESPONSE.with_name("progress.json"), progress, 0o644)

            install_output(app, update, request.get("hostFreeBytes"))
            result["closurePreserved"] = True
            result["desktop"] = package_metadata(app)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        result = {"token": token, "ok": False, "error": str(error)[:2048]}
        # JSON may expand a Unicode character to a surrogate pair.
        while result["error"] and len(json.dumps(result)) > MAX_RESPONSE_BYTES:
            result["error"] = result["error"][: len(result["error"]) // 2]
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
            choices=[
                "list",
                "check",
                "install",
                "launch",
                "delete",
                "recover",
                "validate",
            ],
        )
        parser.add_argument("id", nargs="?")
        parser.add_argument("--expect-output", metavar="PATH")
        args = parser.parse_args()
        if args.expect_output is not None and args.action not in ("check", "install"):
            parser.error("--expect-output applies only to check or install")
        config = json.loads((CONFIG / "config.json").read_text())
        if args.action == "validate":
            if not args.id:
                parser.error("expected a catalog file")
            if not read_catalog(Path(args.id), config["system"]):
                raise ValueError("catalog has no apps for this architecture")
            return
        if args.action in ("list", "recover"):
            if args.id is not None:
                parser.error("this operation takes no application id")
        elif args.id is None or not APP_ID.fullmatch(args.id):
            parser.error("expected a valid application id")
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
