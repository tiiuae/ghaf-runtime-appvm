# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import unittest
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from window import Catalog, GLib


class AppRows(unittest.TestCase):
    def wait_for(self, condition):
        context = GLib.MainContext.default()
        deadline = monotonic() + 6
        while not condition():
            self.assertLess(monotonic(), deadline, "timed out waiting for GTK")
            context.iteration(False)
            sleep(0.005)

    def setUp(self):
        self.apps = {
            name: {
                "id": name,
                "name": name,
                "version": "1.2",
                "description": "GTK app",
                "outPath": f"/nix/store/{name}",
                "state": state,
                "vm": vm,
                "downloadSize": 128,
            }
            for name, state, vm in [
                ("galculator", "installed", "rtapp-1-vm"),
                ("mousepad", "available", None),
            ]
        }

    def open_store(self, request):
        def inventory():
            return {
                "apps": [app.copy() for app in self.apps.values()],
                "slotCount": 8,
            }

        self.enterContext(patch("window.inventory", inventory))
        self.enterContext(patch("window.request", request))
        ui = Catalog(None)
        self.addCleanup(ui.destroy)
        self.wait_for(lambda: len(ui.app_rows) == 2)
        return ui, ui.app_rows["galculator"], ui.app_rows["mousepad"]

    def test_direct_install_shows_phase_while_another_app_launches(self):
        release, launched = Event(), Event()
        second_app = self.apps["mousepad"]

        def request(action, app_id, *args):
            if (action, app_id, args) == (
                "install",
                "mousepad",
                (second_app["outPath"],),
            ):
                second_app.update(
                    state="installing", phase="Copying closure", vm="rtapp-2-vm"
                )
                if not release.wait(5):
                    raise ValueError("install timed out")
                second_app.update(state="installed", phase=None)
                return second_app.copy()
            if (action, app_id, args) == ("launch", "galculator", ()):
                launched.set()
                return self.apps[app_id].copy()
            raise ValueError("unexpected action")

        self.apps["galculator"].update(updateAvailable=True, availableVersion="2.0")
        ui, first, second = self.open_store(request)
        self.addCleanup(release.set)
        self.assertIn("1 / 8", ui.capacity.get_text())
        self.assertIn("2.0", first.metadata.get_text())
        self.assertEqual(first.buttons["delete"].get_label(), "Uninstall…")
        self.assertTrue(second.buttons["install"].get_visible())
        second.buttons["install"].emit("clicked")
        self.wait_for(lambda: "Copying closure" in second.status.get_text())
        self.assertTrue(second.pulse_id)
        self.assertTrue(ui.reload.is_sensitive())
        pulse = second.pulse_id
        ui.refresh()
        self.wait_for(lambda: not ui.refreshing)
        self.assertEqual(second.pulse_id, pulse)
        self.assertIn("2 / 8", ui.capacity.get_text())
        self.assertTrue(second.buttons["cancel"].is_sensitive())
        self.assertTrue(first.buttons["launch"].is_sensitive())
        first.buttons["launch"].emit("clicked")
        self.wait_for(launched.is_set)
        self.assertFalse(second.buttons["install"].is_sensitive())
        release.set()
        self.wait_for(
            lambda: second.buttons["launch"].is_sensitive() and not ui.refreshing
        )
        self.assertIn("Installed", second.status.get_text())
        self.assertFalse(second.pulse_id)

    def test_cancel_assigned_install_ignores_late_install_response(self):
        second_app = self.apps["mousepad"]
        release = Event()

        def request(action, app_id, *args):
            if action == "install":
                second_app.update(
                    state="installing", phase="Copying closure", vm="rtapp-2-vm"
                )
                if not release.wait(5):
                    raise ValueError("install timed out")
                raise ValueError("installation interrupted")
            if action == "delete":
                second_app.update(state="available", phase=None, vm=None)
                return second_app.copy()
            raise ValueError("unexpected action")

        ui, _, second = self.open_store(request)
        self.addCleanup(release.set)
        second.buttons["install"].emit("clicked")
        self.assertFalse(second.buttons["cancel"].get_visible())
        self.wait_for(lambda: second.buttons["cancel"].is_sensitive())

        with patch("window.Gtk.AlertDialog") as dialog:
            dialog.return_value.choose_finish.return_value = 1
            second.buttons["cancel"].emit("clicked")
            self.assertIn("private files", dialog.call_args.kwargs["detail"])
            self.assertEqual(
                dialog.call_args.kwargs["buttons"][1], "Cancel installation"
            )
            dialog.return_value.choose.call_args.args[2](dialog.return_value, None)

        self.wait_for(
            lambda: second.buttons["install"].is_sensitive() and not ui.refreshing
        )
        release.set()
        ui.refresh()
        self.wait_for(lambda: not ui.refreshing)
        self.assertEqual(second.status.get_text(), "Available")
        self.assertFalse(second.buttons["cancel"].get_visible())
        self.assertIn("1 / 8", ui.capacity.get_text())

    def test_install_failure_survives_refresh_and_can_be_retried(self):
        attempts = []
        app = self.apps["mousepad"]

        def request(action, app_id, *args):
            if action == "check":
                return {"availability": "unreachable"}
            attempts.append((action, app_id, args))
            if len(attempts) == 1:
                app.update(
                    state="failed", vm="rtapp-2-vm", error="Binary cache unreachable"
                )
                raise ValueError(app["error"])
            app.update(state="installed")
            app.pop("error")
            return app.copy()

        ui, _, second = self.open_store(request)
        second.buttons["install"].emit("clicked")
        self.wait_for(lambda: second.app["state"] == "failed" and not ui.refreshing)
        self.assertIn("Binary cache unreachable", second.status.get_text())
        self.assertEqual(second.buttons["install"].get_label(), "Retry install")
        self.assertFalse(second.buttons["cancel"].get_visible())
        self.assertTrue(second.buttons["delete"].is_sensitive())
        self.assertTrue(second.buttons["install"].is_sensitive())
        second.buttons["install"].emit("clicked")
        self.wait_for(lambda: second.app["state"] == "installed" and not ui.refreshing)
        self.assertEqual(attempts, [("install", "mousepad", (app["outPath"],))] * 2)
        self.assertTrue(second.buttons["launch"].get_visible())

    def test_opening_store_checks_only_available_apps(self):
        def request(action, app_id, *args):
            self.assertEqual(
                (action, app_id, args),
                ("check", "mousepad", (self.apps["mousepad"]["outPath"],)),
            )
            return {
                "slotAvailable": True,
                "availability": "available",
                "enoughSpace": True,
                "downloadSize": 1536,
            }

        ui, _, second = self.open_store(request)
        self.wait_for(
            lambda: "Ready to install" in second.status.get_text() and not ui.refreshing
        )
        self.assertIn(GLib.format_size(1536), second.status.get_text())
        self.assertTrue(second.buttons["install"].is_sensitive())
