# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  lib,
  coreutils,
  makeWrapper,
  nix,
  python3,
  runCommand,
  ghaf-app-catalog,
}:
runCommand "ghaf-runtime-appvm"
  {
    nativeBuildInputs = [ makeWrapper ];
    meta = {
      description = "Install, launch, and remove applications in dedicated Ghaf AppVMs";
      mainProgram = "ghaf-runtime-appvm";
      license = lib.licenses.asl20;
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    wrap() {
      makeWrapper ${python3}/bin/python3 "$out/bin/$1" \
        --add-flags "${./lifecycle.py} $2" \
        --prefix PATH : ${
          lib.makeBinPath [
            coreutils
            nix
            ghaf-app-catalog
          ]
        }:/run/current-system/sw/bin
    }
    wrap ghaf-runtime-appvm host
    wrap ghaf-runtime-guest-install guest
    wrap ghaf-runtime-launch launch
    wrap ghaf-runtime-base-inventory base-inventory
  ''
