# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
from threading import Thread

import gi

gi.require_version("Gtk", "4.0")
from desktop import inventory
from gi.repository import GLib, Gtk, Pango
from transport import request


def size(value):
    return "unknown" if value is None else GLib.format_size(value)


def check_status(result):
    if not result.get("slotAvailable", True):
        return "No AppVM slot available."
    if result["availability"] == "unreachable":
        return "Binary cache unreachable."
    if result["availability"] != "available":
        return "A required binary is missing."
    if not result["enoughSpace"]:
        return f"Insufficient space. {size(result['freeBytes'])} available."
    return f"Ready to install. Download {size(result['downloadSize'])}."


def background(work, done):
    def worker():
        try:
            result = work()
        except (OSError, ValueError, KeyError) as error:
            GLib.idle_add(done, None, str(error))
        else:
            GLib.idle_add(done, result, None)

    Thread(target=worker, daemon=True).start()


class AppRow(Gtk.ListBoxRow):
    def __init__(self, catalog, app):
        super().__init__(selectable=False, activatable=False)
        self.catalog = catalog
        self.app = app
        self.pending = None
        self.sequence = 0
        self.message = ""
        self.failed_action = None
        line = Gtk.Box(
            spacing=12, margin_start=8, margin_end=8, margin_top=8, margin_bottom=8
        )
        self.set_child(line)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        line.append(details)
        self.name = Gtk.Label(xalign=0)
        self.metadata = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.status = Gtk.Label(xalign=0, wrap=True)
        for label in (self.name, self.metadata, self.status):
            details.append(label)
        self.progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        self.pulse_id = 0
        line.append(self.progress)
        self.buttons = {}
        for verb, label in [
            ("install", "Install"),
            ("check", "Check availability"),
            ("launch", "Launch"),
            ("cancel", "Cancel installation…"),
            ("delete", "Uninstall…"),
        ]:
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda _, action=verb: self.action(action))
            line.append(button)
            self.buttons[verb] = button

    def render(self):
        app = self.app
        state = app["state"]
        self.name.set_text(app["name"])
        meta = f"Version {app['version']} · {app['description']}"
        if app.get("downloadSize") is not None:
            meta += f" · Download {size(app['downloadSize'])}"
        if app.get("updateAvailable"):
            meta += f" · Version {app['availableVersion']} available on reinstall"
        self.metadata.set_text(meta)
        self.metadata.set_tooltip_text(meta)

        installing = self.pending == "install" or state == "installing"
        if self.pending == "cancel":
            status = "Cancelling installation…"
        elif self.pending == "delete" or state == "deleting":
            status = "Uninstalling…"
        elif self.pending == "launch":
            status = "Launching…"
        elif self.pending == "check":
            status = "Checking availability…"
        elif installing:
            status = app.get("phase") or (
                "Preparing installation…" if not app.get("vm") else "Installing…"
            )
        else:
            status = state.capitalize()
        detail = self.message or (app.get("error") if not self.pending else None)
        self.status.set_text(f"{status} · {detail}" if detail else status)
        busy = bool(self.pending or state in ("installing", "deleting"))
        self.progress.set_visible(busy)
        if busy and not self.pulse_id:
            self.progress.pulse()
            self.pulse_id = GLib.timeout_add(100, self.pulse)
        elif not busy and self.pulse_id:
            GLib.source_remove(self.pulse_id)
            self.pulse_id = 0

        actions = set()
        if installing:
            if app.get("vm"):
                actions.add("cancel")
            # An interrupted install from an older host can lack a recorded phase.
            if not self.pending and not app.get("phase"):
                actions.add("install")
        elif state == "installed":
            actions.update(("launch", "delete"))
        elif state in ("deleting", "slot unavailable"):
            actions.add("delete")
        else:
            actions.add("install")
            if state in ("available", "needs repair"):
                actions.add("check")
            if app.get("vm"):
                actions.add("delete")
        retry = self.failed_action == "install" or state in (
            "failed",
            "needs repair",
            "installing",
        )
        self.buttons["install"].set_label("Retry install" if retry else "Install")
        for verb, button in self.buttons.items():
            button.set_visible(verb in actions)
            button.set_sensitive(
                verb in actions
                and (
                    not self.pending or (verb == "cancel" and self.pending == "install")
                )
            )

    def pulse(self):
        if self.catalog.closed or self.get_parent() is None:
            self.pulse_id = 0
            return GLib.SOURCE_REMOVE
        self.progress.pulse()
        return GLib.SOURCE_CONTINUE

    def action(self, verb):
        if (
            not self.buttons[verb].get_visible()
            or not self.buttons[verb].is_sensitive()
        ):
            return
        if verb in ("cancel", "delete"):
            cancel = verb == "cancel"
            label = "Cancel installation" if cancel else "Uninstall"
            detail = "This removes the application and its private files. Shared files are preserved."
            if cancel:
                detail += " If installation finishes first, the application will still be removed."
            dialog = Gtk.AlertDialog(
                message=f"{label} of {self.app['name']}?"
                if cancel
                else f"Uninstall {self.app['name']}?",
                detail=detail,
                buttons=["Keep application", label],
                cancel_button=0,
                default_button=0,
            )

            def confirmed(dialog, result):
                if (
                    dialog.choose_finish(result) == 1
                    and self.buttons[verb].is_sensitive()
                ):
                    self.execute(verb)

            dialog.choose(self.catalog, None, confirmed)
        else:
            self.execute(verb)

    def execute(self, verb):
        app_id = self.app["id"]
        selected = (self.app["outPath"],) if verb in ("install", "check") else ()
        self.pending = verb
        self.sequence += 1
        sequence = self.sequence
        self.message = ""
        self.failed_action = None
        self.render()
        self.catalog.schedule_poll()

        def finished(result, error):
            # A confirmed cancellation supersedes the install response.
            if sequence != self.sequence:
                return
            self.pending = None
            self.message = error or ""
            self.failed_action = verb if error else None
            if verb == "check" and error is None:
                self.message = check_status(result)
            elif error is None:
                self.app.update(state=result["state"], vm=result["vm"])
                self.app.pop("error", None)
                self.app.pop("phase", None)
            self.render()
            self.catalog.refresh()

        command = "delete" if verb == "cancel" else verb
        background(lambda: request(command, app_id, *selected), finished)


class Catalog(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(
            application=application,
            title="Ghaf App Store",
            default_width=1000,
            default_height=510,
        )
        self.app_rows = {}
        self.base = None
        self.refreshing = False
        self.refresh_pending = False
        self.poll_id = 0
        self.closed = False
        self.connect("destroy", self.stop_poll)
        self.connect("close-request", self.stop_poll)
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=16,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        self.set_child(box)
        toolbar = Gtk.Box(spacing=8)
        box.append(toolbar)
        self.search = Gtk.SearchEntry(
            placeholder_text="Search by name or description", hexpand=True
        )
        toolbar.append(self.search)
        self.capacity = Gtk.Label()
        toolbar.append(self.capacity)
        self.reload = Gtk.Button(label="Refresh")
        self.reload.connect("clicked", lambda _: self.refresh())
        toolbar.append(self.reload)
        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.rows.set_filter_func(self.matches)
        self.search.connect("search-changed", lambda _: self.rows.invalidate_filter())
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(self.rows)
        box.append(scroll)
        self.status = Gtk.Label(xalign=0, wrap=True, label="Loading applications…")
        box.append(self.status)
        self.refresh()

    def matches(self, row):
        query = self.search.get_text().casefold()
        return query in (row.app["name"] + " " + row.app["description"]).casefold()

    def stop_poll(self, *_):
        self.closed = True
        if self.poll_id:
            GLib.source_remove(self.poll_id)
            self.poll_id = 0

    def schedule_poll(self):
        if self.closed or self.poll_id:
            return
        if any(
            row.pending in ("install", "cancel", "delete")
            or row.app["state"] in ("installing", "deleting")
            for row in self.app_rows.values()
        ):

            def poll():
                self.poll_id = 0
                self.refresh()
                return GLib.SOURCE_REMOVE

            self.poll_id = GLib.timeout_add(1000, poll)

    def check_next(self, rows):
        # Serialize cache lookups without blocking Install or an already installed app.
        if self.closed:
            return
        for row in rows:
            if row.app["state"] == "available" and not row.pending and not row.sequence:
                break
        else:
            return
        app_id = row.app["id"]
        output = row.app["outPath"]
        base = self.base

        def checked(result, error):
            if (
                not self.closed
                and self.app_rows.get(app_id) is row
                and not row.sequence
                and row.app["state"] == "available"
                and row.app["outPath"] == output
                and self.base == base
            ):
                row.message = error or check_status(result)
                row.render()
            self.check_next(rows)

        background(lambda: request("check", app_id, output), checked)

    def refresh(self):
        if self.closed:
            return
        if self.refreshing:
            self.refresh_pending = True
            return
        self.refreshing = True

        def loaded(data, error):
            self.refreshing = False
            if self.closed:
                return
            if self.refresh_pending:
                self.refresh_pending = False
                self.refresh()
                return
            if error is None:
                apps = {app["id"]: app for app in data["apps"]}
                checks = []
                for app_id in self.app_rows.keys() - apps.keys():
                    self.rows.remove(self.app_rows.pop(app_id))
                for app_id, app in apps.items():
                    row = self.app_rows.get(app_id)
                    if row is None:
                        row = self.app_rows[app_id] = AppRow(self, app)
                        self.rows.append(row)
                        if app["state"] == "available":
                            checks.append(row)
                    elif (
                        self.base != data.get("baseRevision")
                        or row.app["outPath"] != app["outPath"]
                    ):
                        row.message = ""
                        row.failed_action = None
                        if app["state"] == "available":
                            checks.append(row)
                    elif row.app["state"] != app["state"] and row.failed_action is None:
                        row.message = ""
                    row.app = app
                    row.render()
                used = sum(
                    bool(app.get("vm")) and app["state"] != "slot unavailable"
                    for app in apps.values()
                )
                self.capacity.set_text(
                    f"{used} / {data['slotCount']} AppVM slots used"
                    if "slotCount" in data
                    else ""
                )
                self.base = data.get("baseRevision")
                self.check_next(iter(checks))
                self.rows.invalidate_filter()
            self.status.set_text(
                error or ("" if self.app_rows else "No applications in the catalog.")
            )
            self.schedule_poll()

        background(inventory, loaded)


def run():
    app = Gtk.Application(application_id="org.ghaf.Applications")

    def activate(application):
        window = application.get_active_window() or Catalog(application)
        window.present()

    app.connect("activate", activate)
    app.run([])
