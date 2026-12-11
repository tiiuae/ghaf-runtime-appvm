# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  writeShellApplication,
  coreutils,
  diffutils,
  systemd,
  openssl,
  e2fsprogs,
  jq,
  util-linux,
}:
writeShellApplication {
  name = "ghaf-runtime-slot";
  runtimeInputs = [
    coreutils
    diffutils
    systemd
    openssl
    e2fsprogs
    jq
    util-linux
  ];
  text = builtins.readFile ./slot.sh;
}
