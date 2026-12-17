# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0

import base64
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import lifecycle as app


def row(name):
    path = "/nix/store/" + "a" * 32 + "-" + name
    return {
        "id": name,
        "name": name.title(),
        "version": "1",
        "description": "Test app",
        "system": "aarch64-linux",
        "outPath": path,
        "entryPoint": path + "/bin/" + name,
    }


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(
            json.dumps({"schemaVersion": 1, "apps": [row("inkscape"), row("krita")]})
        )
        self.config = {
            "system": "aarch64-linux",
            "slots": ["rtapp-1-vm", "rtapp-2-vm"],
            "guestCapacityBytes": 2**33,
            "givcArgs": [],
        }
        self.host = app.Host(self.root, self.config, self.catalog)
        check = patch.object(
            self.host,
            "check",
            return_value={
                "availability": "available",
                "enoughSpace": True,
                "slotAvailable": True,
            },
        )
        check.start()
        self.addCleanup(check.stop)

    def test_retired_slot_preserves_data_until_explicit_uninstall(self):
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "inkscape")
        original = self.host.state.read_bytes()
        self.config["slots"].remove("rtapp-1-vm")
        self.host.run("recover")
        self.assertEqual(self.host.run("list")["apps"][0]["state"], "slot unavailable")
        self.assertEqual(self.host.state.read_bytes(), original)
        for action in ("install", "launch", "check"):
            with self.assertRaisesRegex(ValueError, "slot unavailable"):
                self.host.run(action, "inkscape")
        self.config["slots"].append("rtapp-1-vm")
        self.assertEqual(self.host.run("list")["apps"][0]["state"], "installed")
        self.config["slots"].remove("rtapp-1-vm")
        with patch.object(self.host, "destroy") as destroy:
            self.host.run("delete", "inkscape")
            destroy.assert_called_once_with("rtapp-1-vm")
        self.assertEqual(self.host.records(), {})

    def test_guest_retries_only_unreachable_cache(self):
        checks = [{"availability": state} for state in ("unreachable", "missing")]
        with (
            patch.object(app, "guest_closure", side_effect=checks),
            patch.object(app.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(ValueError, "binary cache: missing"):
                app.install_output(row("inkscape"))
            sleep.assert_called_once_with(1)

    def test_reject_duplicate_catalog_entries(self):
        self.catalog.write_text(
            json.dumps({"schemaVersion": 1, "apps": [row("inkscape")] * 2})
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.host.run("list")

    def test_disabling_catalog_updates_ignores_persisted_download(self):
        online = self.root / "downloaded.json"
        online.write_text(json.dumps({"schemaVersion": 1, "apps": [row("old")]}))
        host = app.Host(self.root, self.config, self.catalog, online=online)
        self.assertEqual(set(host.catalog_apps()), {"inkscape", "krita"})

    def test_catalog_refresh_between_check_and_install(self):
        online = self.root / "downloaded.json"
        self.config["useOnlineCatalog"] = True
        self.host.online = online
        old = row("inkscape")["outPath"]
        selected = self.host.run("list")["apps"][0]
        self.host.run("check", selected["id"], old)
        new = row("updated-inkscape")
        new["id"] = selected["id"]
        online.write_text(json.dumps({"schemaVersion": 1, "apps": [new]}))
        with patch.object(self.host, "install_guest", return_value={}) as guest:
            for verb in ("check", "install"):
                with self.assertRaisesRegex(ValueError, "refresh"):
                    self.host.run(verb, selected["id"], old)
            guest.assert_not_called()
            self.assertEqual(self.host.records(), {})
            self.host.run("install", selected["id"], new["outPath"])
            online.unlink()
            self.host.run("install", selected["id"], new["outPath"])
            with self.assertRaisesRegex(ValueError, "refresh"):
                self.host.run("install", selected["id"], old)
            guest.assert_called_once_with(new, "rtapp-1-vm")

    def test_list_compares_installed_output_with_current_catalog(self):
        new = {
            **row("inkscape"),
            "version": "2",
            "outPath": row("inkscape2")["outPath"],
            "entryPoint": row("inkscape2")["entryPoint"],
        }
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "inkscape")
        self.catalog.write_text(json.dumps({"schemaVersion": 1, "apps": [new]}))
        status = self.host.run("list")
        self.assertEqual(status["slotCount"], 2)
        (old,) = status["apps"]
        self.assertTrue(old["updateAvailable"])
        self.assertEqual(old["availableVersion"], "2")
        self.assertEqual(old["outPath"], row("inkscape")["outPath"])
        self.catalog.unlink()
        (old,) = self.host.run("list")["apps"]
        self.assertFalse(old["updateAvailable"])
        self.assertNotIn("availableVersion", old)

    def test_interrupted_install_keeps_identity_and_is_not_launchable(self):
        with (
            patch.object(
                self.host,
                "install_guest",
                side_effect=ValueError("dependency disappeared"),
            ),
            self.assertRaisesRegex(ValueError, "dependency disappeared"),
        ):
            self.host.run("install", "inkscape")
        before = self.host.run("list")["apps"][0]
        self.assertEqual(before["state"], "failed")
        self.assertEqual(before["error"], "dependency disappeared")
        with self.assertRaisesRegex(ValueError, "installed"):
            self.host.run("launch", "inkscape")
        with patch.object(self.host, "install_guest", return_value={}):
            after = self.host.run("install", "inkscape")
        self.assertEqual(after["state"], "installed")
        self.assertEqual(before["vm"], after["vm"])

    def test_cold_launch_waits_for_guest_then_dispatches_once(self):
        with patch.object(self.host, "install_guest", return_value={}):
            vm = self.host.run("install", "inkscape")["vm"]
        probe = ("givc-cli", "get-status", vm, f"givc-{vm}.service")
        calls = []

        def run(*cmd, **_kwargs):
            calls.append(cmd)
            if cmd == probe and calls.count(probe) == 1:
                raise subprocess.CalledProcessError(1, cmd)

        with patch.object(app, "run", run), patch.object(app.time, "sleep"):
            self.host.run("launch", "inkscape")
        self.assertEqual(
            calls,
            [
                ("ghaf-runtime-slot", "start", vm),
                probe,
                probe,
                ("givc-cli", "start", "app", "--vm", vm, "runtime-app"),
            ],
        )

    def test_ambiguous_launch_failure_is_not_replayed(self):
        with patch.object(self.host, "install_guest", return_value={}):
            vm = self.host.run("install", "inkscape")["vm"]
        dispatch = ("givc-cli", "start", "app", "--vm", vm, "runtime-app")
        with (
            patch.object(
                app,
                "run",
                side_effect=[None, None, subprocess.CalledProcessError(1, dispatch)],
            ) as calls,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            self.host.run("launch", "inkscape")
        self.assertEqual(
            [call.args for call in calls.call_args_list].count(dispatch), 1
        )

    def test_guest_readiness_timeout_never_dispatches_application(self):
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "inkscape")

        def run(*cmd, **kwargs):
            if cmd[0] == "ghaf-runtime-slot":
                return
            self.assertEqual(cmd[1], "get-status")
            self.assertGreater(kwargs["timeout"], 0)
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with (
            patch.object(app, "run", run),
            patch.object(app.time, "monotonic", side_effect=[0, 0, 121, 121]),
            patch.object(app.time, "sleep"),
            self.assertRaisesRegex(ValueError, "GIVC agent"),
        ):
            self.host.run("launch", "inkscape")

    def test_deletion_recovery_preserves_other_instance_and_offline_listing(self):
        with patch.object(self.host, "install_guest", return_value={}):
            first = self.host.run("install", "inkscape")
            second = self.host.run("install", "krita")
        self.assertNotEqual(first["vm"], second["vm"])
        self.catalog.unlink()
        with (
            patch.object(self.host, "destroy", side_effect=ValueError("power loss")),
            self.assertRaisesRegex(ValueError, "power loss"),
        ):
            self.host.run("delete", "inkscape")
        with self.assertRaisesRegex(ValueError, "installed"):
            self.host.run("launch", "inkscape")
        with patch.object(self.host, "destroy") as destroy:
            self.host.run("recover")
            destroy.assert_called_once_with(first["vm"])
        (remaining,) = self.host.run("list")["apps"]
        self.assertEqual((remaining["id"], remaining["state"]), ("krita", "installed"))

    def test_catalog_entry_cannot_escape_pinned_output(self):
        bad = row("inkscape")
        bad["entryPoint"] = bad["outPath"] + "/bin/../../malicious"
        self.catalog.write_text(json.dumps({"schemaVersion": 1, "apps": [bad]}))
        with self.assertRaisesRegex(ValueError, "entry point"):
            self.host.run("install", "inkscape")

    def test_legacy_install_must_confirm_private_closure_before_launch(self):
        record = {"app": row("inkscape"), "state": "installed", "vm": "rtapp-1-vm"}
        app.write_json(self.host.state, {"inkscape": record})
        self.assertEqual(self.host.run("list")["apps"][0]["state"], "needs repair")
        with (
            patch.object(
                self.host, "check", side_effect=AssertionError("cache preflight")
            ),
            patch.object(
                self.host,
                "install_guest",
                side_effect=[ValueError("missing dependency"), {}],
            ) as repair,
            patch.object(self.host, "launch_app") as launch,
        ):
            with self.assertRaisesRegex(ValueError, "missing dependency"):
                self.host.run("launch", "inkscape")
            launch.assert_not_called()
            self.host.run("install", "inkscape")
            self.host.run("launch", "inkscape")
            self.assertEqual(repair.call_count, 2)
            launch.assert_called_once_with(record["vm"])

    def test_old_guest_acknowledgement_does_not_mark_install_ready(self):
        def old_guest(*args, **kwargs):
            if args[1] == "stop":
                return
            slot = args[2]
            request = json.loads(
                (self.root / "requests" / slot / "request.json").read_text()
            )
            app.write_json(
                self.root / "responses" / slot / "result.json",
                {"ok": True, "token": request["token"]},
            )

        with (
            patch.object(app, "run", old_guest),
            self.assertRaisesRegex(ValueError, "updated guest"),
        ):
            self.host.run("install", "inkscape")
        self.assertEqual(self.host.records()["inkscape"]["state"], "failed")

    def test_unrelated_launch_completes_while_deletion_cancels_an_install(self):
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "krita")
        copying, resume = threading.Event(), threading.Event()

        def slow_guest(*args):
            copying.set()
            self.assertTrue(resume.wait(10))
            return {}

        deleting = threading.Event()
        enter = self.host.run_slot

        def run_slot(action, *args):
            if action == "delete":
                deleting.set()
            return enter(action, *args)

        with (
            patch.object(self.host, "run_slot", run_slot),
            ThreadPoolExecutor(max_workers=3) as pool,
            patch.object(self.host, "install_guest", slow_guest),
            patch.object(self.host, "launch_app"),
            patch.object(self.host, "destroy") as destroy,
        ):
            install = pool.submit(self.host.run, "install", "inkscape")
            try:
                self.assertTrue(copying.wait(2))
                delete = pool.submit(self.host.run, "delete", "inkscape")
                self.assertTrue(deleting.wait(2))
                launch = pool.submit(self.host.run, "launch", "krita")
                self.assertEqual(launch.result(timeout=2)["state"], "installed")
                destroy.assert_not_called()
                self.assertEqual(self.host.records()["inkscape"]["state"], "deleting")
            finally:
                resume.set()
            with self.assertRaisesRegex(ValueError, "cancelled"):
                install.result()
            self.assertEqual(delete.result()["state"], "available")
        self.assertEqual(set(self.host.records()), {"krita"})

    def test_simultaneous_installs_allocate_different_slots_and_preserve_both_results(
        self,
    ):
        copying = threading.Barrier(2)

        def finish_together(*args):
            copying.wait(timeout=3)
            return {}

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(self.host, "install_guest", finish_together),
        ):
            results = list(
                pool.map(
                    lambda name: self.host.run("install", name), ["krita", "inkscape"]
                )
            )
        self.assertEqual({row["vm"] for row in results}, set(self.config["slots"]))
        self.assertEqual(
            {row["id"]: row["state"] for row in self.host.run("list")["apps"]},
            {"krita": "installed", "inkscape": "installed"},
        )

    def test_fresh_preflight_rejects_transitive_base_copy_before_allocation(self):
        output = row("inkscape")["outPath"]
        dependency = row("library")["outPath"]
        unrelated = row("unrelated")["outPath"]
        (self.root / "base-sizes.json").write_text(
            json.dumps({output: 4096, dependency: 8192, unrelated: 99999})
        )
        self.config["guestCapacityBytes"] = 3 * 4096 + 4096 + 8192 - 1
        with (
            patch.object(self.host, "check", app.Host.check.__get__(self.host)),
            patch.object(app, "CONFIG", self.root),
            patch.object(
                app,
                "checked_closure",
                side_effect=lambda *args: {
                    "availability": "available",
                    "closureSize": 0,
                    "downloadSize": 0,
                    "paths": [],
                    "localPaths": [output, dependency],
                },
            ),
        ):
            status = self.host.run("check", "inkscape")
            self.assertFalse(status["enoughSpace"])
            self.assertEqual(
                status["requiredBytes"], self.config["guestCapacityBytes"] + 1
            )
            self.assertEqual(status["downloadSize"], 0)
            with self.assertRaisesRegex(ValueError, "insufficient space"):
                self.host.run("install", "inkscape")
            self.assertEqual(self.host.records(), {})
            self.config["guestCapacityBytes"] += 1
            self.assertTrue(self.host.run("check", "inkscape")["enoughSpace"])

    def test_racing_allocation_rechecks_the_exact_slot_and_its_space(self):
        first, second = self.config["slots"]
        self.config["perSlotInventory"] = True
        dependency = row("lib")["outPath"]
        for vm, allocation in (
            (first, 4096),
            (second, self.config["guestCapacityBytes"]),
        ):
            inventory = self.root / "bases" / vm
            inventory.mkdir(parents=True)
            (inventory / "sizes.json").write_text(json.dumps({dependency: allocation}))
        calls = []

        def check(selection, references):
            slot = references.parent.name
            self.assertEqual(references, self.root / "bases" / slot / "references.json")
            calls.append((selection["id"], slot))
            if len(calls) == 1:
                self.assertEqual(self.host.run("install", "krita")["vm"], first)
            return {
                "availability": "available",
                "closureSize": 0,
                "downloadSize": 0,
                "paths": [],
                "localPaths": [dependency],
            }

        with (
            patch.object(self.host, "install_guest", return_value={}),
            patch.object(self.host, "check", app.Host.check.__get__(self.host)),
            patch.object(app, "CONFIG", self.root),
            patch.object(app, "checked_closure", check),
        ):
            with self.assertRaisesRegex(ValueError, "insufficient space"):
                self.host.run("install", "inkscape")
            self.assertEqual(
                calls, [("inkscape", first), ("krita", first), ("inkscape", second)]
            )
            self.assertEqual(set(self.host.records()), {"krita"})
            self.assertTrue(self.host.run("check", "krita")["enoughSpace"])
            self.assertEqual(calls[-1], ("krita", first))

    def test_full_host_check_does_not_read_an_unassigned_base(self):
        self.config["perSlotInventory"] = True
        self.config["slots"] = self.config["slots"][:1]
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "krita")
        with (
            patch.object(self.host, "check", app.Host.check.__get__(self.host)),
            patch.object(
                app, "checked_closure", side_effect=AssertionError("cache query")
            ),
        ):
            status = self.host.run("check", "inkscape")
            self.assertFalse(status["slotAvailable"])
            self.assertIsNone(status["downloadSize"])
            with self.assertRaisesRegex(ValueError, "no free AppVM slots"):
                self.host.run("install", "inkscape")

    def test_fully_local_install_checks_base_copy_before_writes(self):
        application = row("inkscape")
        output = application["outPath"]
        source = self.root / "base" / Path(output).name
        source.mkdir(parents=True)
        for i in range(24):
            (source / str(i)).write_text("a")
        private = self.root / "private"
        private.mkdir()
        (private / "app-base.new").mkdir()
        low_space = 24 * 4096 - 1
        with (
            patch.object(app, "BASE_STORE", source.parent),
            patch.object(app, "PRIVATE_STORE", private),
            patch.object(
                app.os.path,
                "lexists",
                side_effect=lambda p: str(p) == output or Path(p).exists(),
            ),
            patch.object(app, "run") as run,
            patch.object(
                app.shutil,
                "disk_usage",
                return_value=app.shutil._ntuple_diskusage(low_space, 0, low_space),
            ),
        ):
            run.side_effect = lambda *cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({output: {"references": []}})
                if "--all" in cmd
                else output + "\n",
            )
            with self.assertRaisesRegex(ValueError, "on the host"):
                app.install_output(application, host_free=1)
            with self.assertRaisesRegex(ValueError, "insufficient free space"):
                app.install_output(application)
            self.assertFalse((private / "app-base.new").exists())
            self.assertFalse((private / "app-base").exists())

    def test_orphaned_legacy_install_and_second_check(self):
        vm = self.config["slots"][0]
        record = {"app": row("inkscape"), "state": "installing", "vm": vm}
        app.write_json(self.host.state, {"inkscape": record})
        request = {"action": "install", "token": "original", "app": record["app"]}
        self.host.request(vm, request)
        pending = self.root / "requests" / vm / "pending"
        pending.touch()
        with self.assertRaisesRegex(ValueError, "owns this slot"):
            self.host.run("check", "inkscape")
        self.assertEqual(self.host.current_request(vm), request)
        self.assertEqual(self.host.run("list")["apps"][0]["state"], "failed")
        self.assertTrue(pending.exists())
        response = self.root / "responses" / vm / "result.json"

        def resume(*cmd, **kwargs):
            self.assertEqual(cmd, ("ghaf-runtime-slot", "start", vm))
            self.assertEqual(self.host.current_request(vm), request)
            app.write_json(
                response, {"token": "original", "ok": True, "closurePreserved": True}
            )

        with patch.object(app, "run", resume):
            self.assertEqual(self.host.run("install", "inkscape")["state"], "installed")
        self.assertEqual(self.host.current_request(vm)["action"], "ready")
        self.assertFalse(pending.exists())

    def test_install_failure_releases_caller_but_preserves_request_for_retry(self):
        vm = self.config["slots"][0]
        response = self.root / "responses" / vm / "result.json"
        tokens = []

        def slot(_command, action, _vm, **kwargs):
            if action != "start":
                return
            request = self.host.current_request(vm)
            self.assertEqual(request["action"], "install")
            tokens.append(request["token"])
            app.write_json(
                response,
                {
                    "token": tokens[-1],
                    "ok": len(tokens) == 2,
                    "closurePreserved": len(tokens) == 2,
                    "error": "cache offline",
                },
            )

        with patch.object(app, "run", slot):
            with self.assertRaisesRegex(ValueError, "cache offline"):
                self.host.run("install", "inkscape")
            status = self.host.run("list")["apps"][0]
            self.assertEqual(
                (status["state"], status["error"]), ("failed", "cache offline")
            )
            with self.assertRaisesRegex(ValueError, "owns this slot"):
                self.host.run("check", "inkscape")
            self.assertEqual(self.host.current_request(vm)["token"], tokens[0])
            self.assertEqual(self.host.run("install", "inkscape")["vm"], vm)
        self.assertEqual(len(set(tokens)), 2)

    def test_timeout_and_late_install_reply(self):
        vm = self.config["slots"][0]
        response = self.root / "responses" / vm / "result.json"
        with (
            patch.object(app, "run"),
            patch.object(app.time, "monotonic", side_effect=[0, 1801]),
            self.assertRaisesRegex(ValueError, "timed out"),
        ):
            self.host.run("install", "inkscape")
        token = self.host.current_request(vm)["token"]
        for stale in ("older-token", None):
            app.write_json(
                response, {"token": stale, "ok": True, "closurePreserved": True}
            )
            self.assertEqual(self.host.run("list")["apps"][0]["state"], "failed")
        app.write_json(
            response,
            {
                "token": token,
                "ok": True,
                "closurePreserved": True,
                "desktop": {
                    "name": "Inkscape",
                    "exec": "/bad",
                    "icon": "../../bad",
                    "pixels": "x",
                },
            },
        )
        recovered = self.host.run("list")["apps"][0]
        self.assertEqual(
            (recovered["state"], recovered["desktop"]),
            ("installed", {"name": "Inkscape"}),
        )
        self.assertEqual(self.host.current_request(vm)["action"], "ready")
        self.assertFalse((self.root / "requests" / vm / "pending").exists())

    def test_guest_install_metadata_and_error_fit_the_response_limit(self):
        request = self.root / "request.json"
        response = self.root / "result.json"
        metadata = app.clean_metadata(
            {
                "name": "🖋" * 64,
                "icon": "a" * 128,
                "categories": "a" * 127 + ";" + "b" * 128,
                "pixels": base64.b64encode(bytes(32 * 32 * 4)).decode(),
            }
        )
        with (
            patch.object(app, "REQUEST", request),
            patch.object(app, "RESPONSE", response),
            patch.object(
                app, "install_output", side_effect=[None, ValueError("🖋" * 2048)]
            ),
            patch.object(app, "package_metadata", return_value=metadata),
        ):
            for attempt in range(2):
                app.write_json(
                    request,
                    {
                        "action": "install",
                        "token": str(attempt) * 32,
                        "app": row("inkscape"),
                    },
                )
                app.guest()
                reply = app.read_response(response)
                self.assertEqual(reply["ok"], attempt == 0)
                if attempt == 0:
                    self.assertEqual(reply["desktop"], metadata)
                else:
                    self.assertTrue(reply["error"])
        response.write_bytes(b" " * (app.MAX_RESPONSE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "oversized"):
            app.read_response(response)

    def test_cancel_during_guest_wait_stops_worker_and_releases_slot(self):
        started = threading.Event()
        vm = self.config["slots"][0]
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(
                app,
                "run",
                side_effect=lambda *cmd, **kw: (
                    started.set() if cmd[1] == "start" else None
                ),
            ),
            patch.object(self.host, "destroy") as destroy,
        ):
            install = pool.submit(self.host.run, "install", "inkscape")
            self.assertTrue(started.wait(2))
            self.assertEqual(self.host.run("delete", "inkscape")["state"], "available")
            with self.assertRaisesRegex(ValueError, "cancelled"):
                install.result(timeout=2)
            destroy.assert_called_once_with(vm)
        self.assertEqual(self.host.records(), {})

    def test_check_during_active_install_leaves_token_and_progress_intact(self):
        vm = self.config["slots"][0]
        waiting, proceed = threading.Event(), threading.Event()

        def slot(_command, action, _vm, **kwargs):
            if action != "start":
                return
            token = self.host.current_request(vm)["token"]
            progress = self.root / "responses" / vm / "progress.json"
            app.write_json(
                progress,
                {
                    "token": token,
                    "phase": "Downloading dependencies",
                    "downloadSize": 49,
                },
            )
            waiting.set()
            self.assertTrue(proceed.wait(5))
            self.assertEqual(self.host.current_request(vm)["token"], token)
            app.write_json(
                progress.with_name("result.json"),
                {"token": token, "ok": True, "closurePreserved": True},
            )

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(app, "run", slot):
            result = pool.submit(self.host.run, "install", "inkscape")
            try:
                self.assertTrue(waiting.wait(2))
                status = self.host.run("list")["apps"][0]
                self.assertEqual(
                    (status["state"], status["phase"], status["downloadSize"]),
                    ("installing", "Downloading dependencies", 49),
                )
                with self.assertRaisesRegex(ValueError, "owns this slot"):
                    self.host.run("check", "inkscape")
            finally:
                proceed.set()
            self.assertEqual(result.result()["state"], "installed")

    def test_legacy_running_slot_activates_worker_for_repair(self):
        vm = self.config["slots"][0]
        record = {"app": row("inkscape"), "state": "installed", "vm": vm}
        app.write_json(self.host.state, {"inkscape": record})
        self.host.request(vm, {"action": "ready", "app": record["app"]})
        directory = self.root / "requests" / vm
        actions = []

        def slot(_command, action, slot, **kwargs):
            self.assertEqual(slot, vm)
            actions.append(action)
            request = json.loads((directory / "request.json").read_text())
            if action == "stop":
                self.assertEqual(request["action"], "ready")
                self.assertFalse((directory / "pending").exists())
            elif action == "start":
                self.assertEqual(request["action"], "install")
                self.assertTrue((directory / "pending").exists())
                app.write_json(
                    self.root / "responses" / vm / "result.json",
                    {"ok": True, "token": request["token"], "closurePreserved": True},
                )

        with patch.object(app, "run", slot):
            self.assertEqual(self.host.run("install", "inkscape")["state"], "installed")
        self.assertEqual(actions, ["stop", "start"])
        self.assertFalse((directory / "pending").exists())

    def test_first_request_arms_worker_on_slot_already_running_without_request(self):
        vm = self.config["slots"][0]
        requests = self.root / "requests" / vm
        running_without_worker = True

        def slot(_command, action, slot, **kwargs):
            nonlocal running_without_worker
            self.assertEqual(slot, vm)
            if action == "stop":
                self.assertFalse((requests / "pending").exists())
                running_without_worker = False
            if action == "start":
                self.assertFalse(running_without_worker)
                self.assertTrue((requests / "pending").exists())
                token = json.loads((requests / "request.json").read_text())["token"]
                app.write_json(
                    self.root / "responses" / vm / "result.json",
                    {
                        "token": token,
                        "ok": True,
                        "closurePreserved": True,
                        "desktop": {"name": "Vector editor", "MimeType": "image/png;"},
                    },
                )

        with patch.object(app, "run", slot):
            self.assertEqual(self.host.run("install", "inkscape")["state"], "installed")
        self.assertEqual(
            self.host.run("list")["apps"][0]["desktop"], {"name": "Vector editor"}
        )

    def test_waiting_delete_cannot_remove_reinstallation_on_the_same_slot(self):
        with patch.object(self.host, "install_guest", return_value={}):
            self.host.run("install", "inkscape")
        waiting, proceed = threading.Event(), threading.Event()
        enter = self.host.run_slot

        def delayed(*args, **kwargs):
            if threading.current_thread() is not threading.main_thread():
                waiting.set()
                self.assertTrue(proceed.wait(5))
            return enter(*args, **kwargs)

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(self.host, "run_slot", delayed),
            patch.object(self.host, "destroy") as destroy,
            patch.object(self.host, "install_guest", return_value={}),
        ):
            delete = pool.submit(self.host.run, "delete", "inkscape")
            try:
                self.assertTrue(waiting.wait(2))
                self.host.run("delete", "inkscape")
                self.host.run("install", "inkscape")
            finally:
                proceed.set()
            with self.assertRaisesRegex(ValueError, "assignment changed"):
                delete.result()
            self.assertEqual(destroy.call_count, 1)
        self.assertEqual(self.host.records()["inkscape"]["state"], "installed")

    def test_guest_response_symlink_is_rejected(self):
        secret = self.root / "secret"
        secret.write_text('{"token":"x","ok":true}')
        response = self.root / "response.json"
        response.symlink_to(secret)
        with self.assertRaises(OSError):
            app.read_response(response)


if __name__ == "__main__":
    unittest.main()
