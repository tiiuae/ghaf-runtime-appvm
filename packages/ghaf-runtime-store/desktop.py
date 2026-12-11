# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import base64
import fcntl
import io
import os
import re
import sys
import tempfile
from pathlib import Path

from metadata import ICON_SIZE, clean_metadata
from transport import APP_ID, request


def write_asset(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
    os.replace(temp.name, path)


def encode_png(pixels):
    from PIL import Image

    # Decode fixed-size raw pixels from the guest and create the PNG locally.
    image = Image.frombytes("RGBA", (ICON_SIZE, ICON_SIZE), base64.b64decode(pixels))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def sync_launchers(directory, apps):
    directory.mkdir(parents=True, exist_ok=True)
    icons = directory.parent / "icons/hicolor/32x32/apps"
    icons.mkdir(parents=True, exist_ok=True)
    keep = set()
    for app in apps:
        if app["state"] != "installed" or not APP_ID.fullmatch(app["id"]):
            continue
        metadata = clean_metadata(app.get("desktop"))
        name = " ".join(metadata.get("name", app["name"]).splitlines()).replace(
            "\\", "\\\\"
        )
        app_id = app["id"]
        target = directory / f"ghaf-runtime-{app_id}.desktop"
        icon = metadata.get("icon", "application-x-executable")
        if "pixels" in metadata:
            icon = f"ghaf-runtime-{app_id}"
            asset = icons / f"{icon}.png"
            write_asset(asset, encode_png(metadata["pixels"]))
            keep.add(asset)
        data = (
            f"[Desktop Entry]\nType=Application\nName={name}\n"
            f"Exec=/run/current-system/sw/bin/ghaf-runtime-store launch {app_id}\n"
            f"Icon={icon}\n"
        )
        if metadata.get("categories"):
            data += f"Categories={metadata['categories']};\n"
        badge = re.fullmatch(r"(rtapp-[1-9][0-9]*)-vm", app.get("vm") or "")
        if badge:
            data += f"X-Ghaf-VM={badge[1]}\nX-Ghaf-VM-Icon=ghaf-vm-{badge[1]}\n"
        write_asset(target, data.encode())
        keep.add(target)
    for pattern, root in (
        ("ghaf-runtime-*.desktop", directory),
        ("ghaf-runtime-*.png", icons),
    ):
        for path in root.glob(pattern):
            if path not in keep:
                path.unlink(missing_ok=True)


def inventory():
    directory = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".ghaf-runtime-launchers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = request("list")
        sync_launchers(directory / "applications", data["apps"])
    return data


if __name__ == "__main__":
    if sys.argv[1:] == ["sync"]:
        inventory()
    elif len(sys.argv) == 3 and sys.argv[1] == "launch":
        request("launch", sys.argv[2])
    else:
        from window import run

        run()
