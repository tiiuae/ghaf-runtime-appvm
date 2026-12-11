# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import base64
import configparser
import io
import re
import shlex
import subprocess
from pathlib import Path

ICON_SIZE = 32
PIXEL_BYTES = ICON_SIZE**2 * 4
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")


def clean_metadata(data):
    """Filter guest-supplied values before publishing them to the desktop."""
    if not isinstance(data, dict):
        return {}
    result = {}
    name = data.get("name")
    if isinstance(name, str) and name.isprintable() and 0 < len(name.encode()) <= 256:
        result["name"] = name
    icon = data.get("icon")
    if isinstance(icon, str) and IDENTIFIER.fullmatch(icon):
        result["icon"] = icon
    categories = data.get("categories")
    if isinstance(categories, str) and len(categories) <= 256:
        result["categories"] = ";".join(
            c for c in categories.split(";") if IDENTIFIER.fullmatch(c)
        )
    pixels = data.get("pixels")
    if isinstance(pixels, str) and len(pixels) == 4 * ((PIXEL_BYTES + 2) // 3):
        try:
            if len(base64.b64decode(pixels, validate=True)) == PIXEL_BYTES:
                result["pixels"] = pixels
        except ValueError:
            pass
    return result


def icon_pixels(output, icon):
    from PIL import Image

    if not IDENTIFIER.fullmatch(icon):
        return None
    share = output / "share"
    candidates = [
        share / "icons/hicolor" / size / "apps" / f"{icon}.png"
        for size in ("32x32", "48x48", "64x64", "128x128", "256x256", "24x24", "16x16")
    ]
    candidates.extend(
        [
            share / "icons/hicolor/scalable/apps" / f"{icon}.svg",
            share / "pixmaps" / f"{icon}.png",
            share / "pixmaps" / f"{icon}.svg",
            share / "pixmaps" / f"{icon}.xpm",
        ]
    )
    for path in candidates:
        if not path.is_file():
            continue
        source = path
        if path.suffix == ".svg":
            rendered = subprocess.run(
                [
                    "rsvg-convert",
                    "--width",
                    "32",
                    "--height",
                    "32",
                    "--keep-aspect-ratio",
                    path,
                ],
                capture_output=True,
                check=True,
                timeout=5,
            )
            source = io.BytesIO(rendered.stdout)
        try:
            image = Image.open(source)
        except Image.DecompressionBombError:
            continue
        with image:
            image.thumbnail((ICON_SIZE, ICON_SIZE))
            canvas = Image.new("RGBA", (ICON_SIZE, ICON_SIZE))
            canvas.paste(
                image.convert("RGBA"),
                ((ICON_SIZE - image.width) // 2, (ICON_SIZE - image.height) // 2),
            )
            return base64.b64encode(canvas.tobytes()).decode("ascii")
    return None


def package_metadata(app):
    output = Path(app["outPath"])
    selected = Path(app["entryPoint"]).name
    for path in sorted((output / "share/applications").glob("*.desktop")):
        try:
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            parser.read(path, encoding="utf-8")
            entry = parser["Desktop Entry"]
            command = shlex.split(entry.get("Exec", ""))
            if (
                not command
                or Path(command[0]).name != selected
                or any(arg not in ("%f", "%F", "%u", "%U") for arg in command[1:])
                or entry.get("Type") != "Application"
                or entry.getboolean("Hidden", False)
                or entry.getboolean("NoDisplay", False)
            ):
                continue
            data = clean_metadata(
                {
                    "name": entry.get("Name"),
                    "icon": entry.get("Icon"),
                    "categories": entry.get("Categories"),
                }
            )
            if "icon" in data:
                try:
                    pixels = icon_pixels(output, data["icon"])
                    if pixels:
                        data["pixels"] = pixels
                except (OSError, ValueError, SyntaxError, subprocess.SubprocessError):
                    pass
            return data
        except (OSError, ValueError, KeyError, configparser.Error):
            continue
    return {}
