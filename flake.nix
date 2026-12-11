# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  description = "Ghaf runtime AppVM tools";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      forSystems = nixpkgs.lib.genAttrs [
        "aarch64-linux"
        "x86_64-linux"
      ];
    in
    {
      lib.mkPackages =
        { pkgs }:
        let
          ghaf-app-catalog = pkgs.callPackage ./packages/ghaf-app-catalog/package.nix { };
        in
        {
          inherit ghaf-app-catalog;
          ghaf-runtime-store = pkgs.callPackage ./packages/ghaf-runtime-store/package.nix { };
          ghaf-runtime-slot = pkgs.callPackage ./packages/ghaf-runtime-slot/package.nix { };
          ghaf-runtime-transport = pkgs.writeShellScriptBin "ghaf-runtime-transport" ''
            exec ${pkgs.python3}/bin/python3 ${./packages/ghaf-runtime-store/transport.py} "$@"
          '';
          ghaf-runtime-appvm = pkgs.callPackage ./packages/ghaf-runtime-appvm/package.nix {
            inherit ghaf-app-catalog;
          };
        };

      packages = forSystems (system: self.lib.mkPackages { pkgs = nixpkgs.legacyPackages.${system}; });

      checks = forSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          desktop =
            pkgs.runCommand "runtime-appvm-desktop-test"
              {
                nativeBuildInputs = [
                  pkgs.gobject-introspection
                  pkgs.gtk4
                  pkgs.librsvg
                  pkgs.xvfb-run
                  (pkgs.python3.withPackages (ps: [
                    ps.pygobject3
                    ps.pillow
                  ]))
                ];
              }
              ''
                export HOME="$TMPDIR"
                export XDG_RUNTIME_DIR="$TMPDIR/runtime"
                mkdir -m 700 "$XDG_RUNTIME_DIR"
                export PYTHONPATH=${./packages/ghaf-runtime-appvm}
                xvfb-run -a python3 -m unittest discover -s ${./packages/ghaf-runtime-store}
                touch "$out"
              '';
          lifecycle = pkgs.runCommand "runtime-appvm-lifecycle-test" { } ''
            ${pkgs.python3}/bin/python3 -m unittest discover -s ${./packages/ghaf-runtime-appvm}
            touch "$out"
          '';
        }
      );

      devShells = forSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShellNoCC {
            packages = [
              self.packages.${system}.ghaf-app-catalog
              self.packages.${system}.ghaf-runtime-appvm
              pkgs.bubblewrap
              pkgs.jq
              pkgs.nix
            ];
          };
        }
      );
    };
}
