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
        {
          ghaf-app-catalog = pkgs.callPackage ./packages/ghaf-app-catalog/package.nix { };
        };

      packages = forSystems (system: self.lib.mkPackages { pkgs = nixpkgs.legacyPackages.${system}; });

      devShells = forSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShellNoCC {
            packages = [
              self.packages.${system}.ghaf-app-catalog
              pkgs.jq
              pkgs.nix
            ];
          };
        }
      );
    };
}
