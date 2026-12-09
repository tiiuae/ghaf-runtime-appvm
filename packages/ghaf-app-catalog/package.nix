# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  nix,
  python3,
  writeShellApplication,
}:
writeShellApplication {
  name = "ghaf-app-catalog";
  runtimeInputs = [
    nix
    python3
  ];
  text = ''
    exec python3 ${./catalog.py} "$@"
  '';
  meta.description = "Generate and recheck binary-cache availability for AppVM applications";
}
