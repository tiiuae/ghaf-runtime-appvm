# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  lib,
  coreutils,
  makeWrapper,
  nix,
  python3,
  librsvg,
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
    mkdir -p "$out/bin" "$out/lib"
    cp ${./lifecycle.py} "$out/lib/lifecycle.py"
    cp ${./metadata.py} "$out/lib/metadata.py"
    wrap() {
      makeWrapper "$3/bin/python3" "$out/bin/$1" \
        --add-flags "$out/lib/lifecycle.py $2" \
        --prefix PATH : ${
          lib.makeBinPath [
            coreutils
            nix
            ghaf-app-catalog
          ]
        }:''${4:+$4:}/run/current-system/sw/bin
    }
    wrap ghaf-runtime-appvm host ${python3}
    wrap ghaf-runtime-guest-install guest ${
      python3.withPackages (ps: [ ps.pillow ])
    } ${lib.getBin librsvg}/bin
    wrap ghaf-runtime-launch launch ${python3}
    wrap ghaf-runtime-base-inventory base-inventory ${python3}
  ''
