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
