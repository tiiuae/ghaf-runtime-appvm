# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
import json
import re
import socket
import subprocess
import sys
from contextlib import suppress

PORT = 13651
APP_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}")


def read_command(conn, gui_cid):
    if conn.getpeername()[0] != gui_cid:
        raise ValueError("Unauthorized guest")
    with conn.makefile("rb") as stream:
        raw = stream.readline(512)
    if not raw.endswith(b"\n"):
        raise ValueError("Invalid request length")
    args = json.loads(raw)
    match args:
        case ["list"]:
            return args
        case ["check" | "install" | "launch" | "delete", str(app_id)]:
            if APP_ID.fullmatch(app_id):
                return args
        case [("check" | "install") as verb, str(app_id), str(output)]:
            if APP_ID.fullmatch(app_id) and output.startswith("/nix/store/"):
                return [verb, app_id, "--expect-output", output]
    raise ValueError("Invalid application command")


def request(*args):
    with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as conn:
        conn.connect((socket.VMADDR_CID_HOST, PORT))
        conn.sendall(json.dumps(args).encode() + b"\n")
        with conn.makefile("rb") as stream:
            reply = json.load(stream)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply


def serve(gui_cid):
    with socket.socket(fileno=0) as conn:
        conn.settimeout(10)
        try:
            args = read_command(conn, gui_cid)
            result = subprocess.run(
                ["ghaf-runtime-appvm", *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode:
                print(result.stderr, file=sys.stderr, end="")
                message = result.stderr.strip().splitlines()
                if message and message[-1].startswith("runtime AppVM: "):
                    raise ValueError(message[-1].removeprefix("runtime AppVM: ")[:512])
                raise ValueError("Operation failed. See the host journal.")
            reply = json.loads(result.stdout)
        except (OSError, ValueError) as error:
            reply = {"error": str(error)}
        # A window can close while the host finishes installing or deleting an app.
        with suppress(BrokenPipeError, ConnectionResetError):
            conn.sendall(json.dumps(reply).encode())


if __name__ == "__main__":
    serve(int(sys.argv[1]))
