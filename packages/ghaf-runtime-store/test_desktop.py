# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import base64
import io
import json
import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import Mock, patch

from desktop import sync_launchers
from metadata import ICON_SIZE, clean_metadata, package_metadata
from transport import read_command, serve


class DesktopTests(unittest.TestCase):
    def test_launcher_and_icon_follow_the_installed_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "applications"
            directory.mkdir()
            foreign = directory / "other.desktop"
            foreign.touch()
            icons = Path(tmp) / "icons/hicolor/32x32/apps"
            app = {
                "id": "editor",
                "name": "Editor\nExec=bad",
                "state": "installing",
                "vm": "rtapp-12-vm",
            }
            sync_launchers(directory, [app])
            self.assertEqual(list(directory.iterdir()), [foreign])
            app["state"] = "installed"
            sync_launchers(directory, [app])
            path = directory / "ghaf-runtime-editor.desktop"
            self.assertIn("Icon=application-x-executable", path.read_text())
            self.assertNotIn("\nExec=bad", path.read_text())
            app["desktop"] = {
                "name": "Package Editor",
                "icon": "package-editor",
                "categories": "Utility;TextEditor;Bad\nKey=1;",
                "Exec": "bad",
                "MimeType": "text/plain;",
                "pixels": base64.b64encode(
                    bytes((15, 97, 54, 255)) * ICON_SIZE**2
                ).decode(),
            }
            sync_launchers(directory, [app])
            asset = icons / "ghaf-runtime-editor.png"
            from PIL import Image

            with Image.open(asset) as image:
                self.assertEqual(image.getpixel((0, 0)), (15, 97, 54, 255))
            original = (path.stat().st_ino, asset.stat().st_ino)
            sync_launchers(directory, [app])
            self.assertEqual(original, (path.stat().st_ino, asset.stat().st_ino))
            entry = ConfigParser(interpolation=None)
            entry.read(path)
            self.assertEqual(
                dict(entry["Desktop Entry"]),
                {
                    "type": "Application",
                    "name": "Package Editor",
                    "exec": "/run/current-system/sw/bin/ghaf-runtime-store launch editor",
                    "icon": "ghaf-runtime-editor",
                    "categories": "Utility;TextEditor;",
                    "x-ghaf-vm": "rtapp-12",
                    "x-ghaf-vm-icon": "ghaf-vm-rtapp-12",
                },
            )
            app["state"] = "deleting"
            other_icon = icons / "other.png"
            other_icon.touch()
            sync_launchers(directory, [app])
            self.assertEqual(list(directory.iterdir()), [foreign])
            self.assertEqual(list(icons.iterdir()), [other_icon])

    def test_package_metadata_selects_main_desktop_entry_and_renders_svg(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            applications = output / "share/applications"
            applications.mkdir(parents=True)
            data = "[Desktop Entry]\nType=Application\nName=Mousepad\nIcon=org.xfce.mousepad\nExec=mousepad %U\nCategories=GTK;Utility;\n"
            (applications / "org.xfce.mousepad-settings.desktop").write_text(
                data.replace("Mousepad", "Settings").replace("%U", "--preferences")
            )
            (applications / "org.xfce.mousepad.desktop").write_text(data)
            icon = output / "share/icons/hicolor/scalable/apps/org.xfce.mousepad.svg"
            icon.parent.mkdir(parents=True)
            icon.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect width="32" height="32" fill="#006600"/></svg>'
            )
            metadata = package_metadata(
                {"outPath": tmp, "entryPoint": str(output / "bin/mousepad")}
            )
            self.assertEqual(metadata["name"], "Mousepad")
            self.assertEqual(metadata["icon"], "org.xfce.mousepad")
            self.assertEqual(metadata["categories"], "GTK;Utility")
            self.assertEqual(
                base64.b64decode(metadata["pixels"])[:4], bytes((0, 102, 0, 255))
            )

    def test_rejects_malformed_guest_metadata(self):
        self.assertEqual(
            clean_metadata(
                {
                    "name": "\ud800",
                    "icon": "../bad",
                    "pixels": "!" * 5464,
                    "Exec": "bad",
                    "MimeType": "text/plain;",
                }
            ),
            {},
        )
        self.assertEqual(
            clean_metadata({"name": "A\nExec=bad", "pixels": "A" * 5464}), {}
        )

    def test_install_diagnostics_go_only_to_journal(self):
        with (
            patch("transport.socket.socket") as sock,
            patch("transport.subprocess.run") as run,
            patch("transport.sys.stderr", new_callable=io.StringIO) as journal,
        ):
            conn = sock.return_value.__enter__.return_value
            conn.getpeername.return_value = (5, 1234)
            conn.makefile.return_value = io.BytesIO(b'["install","mousepad"]\n')
            run.return_value = Mock(
                returncode=1,
                stderr="Certificate request self-signature ok\nruntime AppVM: binary cache: unreachable\n",
            )
            serve(5)
            self.assertIn("self-signature", journal.getvalue())
            self.assertEqual(
                json.loads(conn.sendall.call_args.args[0]),
                {"error": "binary cache: unreachable"},
            )

    def test_peer_and_request_boundary(self):
        conn = Mock()
        conn.getpeername.return_value = (6, 1234)
        with self.assertRaisesRegex(ValueError, "Unauthorized"):
            read_command(conn, 5)
        conn.makefile.assert_not_called()
        conn.getpeername.return_value = (5, 1234)

        def command(args):
            conn.makefile.return_value = io.BytesIO(json.dumps(args).encode() + b"\n")
            return read_command(conn, 5)

        self.assertEqual(command(["check", "pkgs.app"]), ["check", "pkgs.app"])
        out = "/nix/store/" + "a" * 32 + "-calculator"
        self.assertEqual(
            command(["install", "calculator", out]),
            ["install", "calculator", "--expect-output", out],
        )
        for args in [
            "list",
            ["recover"],
            ["launch", "../x"],
            ["delete", "--all"],
            ["install", "a", "b"],
            ["check", "a", "/nix/store/" + "a" * 512],
        ]:
            with self.assertRaises(ValueError):
                command(args)
