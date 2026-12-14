<!--
SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
SPDX-License-Identifier: Apache-2.0
-->

# Ghaf runtime AppVM tools

These tools let a Ghaf device install a desktop application in its own persistent crosvm VM. Installation uses prebuilt Nix packages and saves the runtime dependencies on the app’s private disk. The app can then launch offline and keep its home directory across reboots. Deleting the app removes its VM and private files and frees the slot for reuse.

The [Ghaf project](https://github.com/tiiuae/ghaf) supplies the VM images and target-specific COSMIC integration. For the desktop workflow, see [Install and test runtime AppVMs](https://github.com/tiiuae/ghaf/blob/b48d9eb996d4f19d1da42ecda3fddec252c35d32/docs/src/content/docs/ghaf/dev/guides/runtime-appvms.mdx).

## Packages

| Package | What it does |
| --- | --- |
| `ghaf-app-catalog` | Resolves app names against a pinned Nixpkgs revision and checks whether the configured binary caches contain each app and all its runtime dependencies. The JSON output distinguishes missing packages from unreachable caches. |
| `ghaf-runtime-appvm` | Provides the host command to list, check, install, launch and delete apps or recover an interrupted deletion. It also packages the guest installer, guest launcher and build-time base inventory tool. |

The [App Store and slot manager PR](https://github.com/tiiuae/ghaf-runtime-appvm/pull/4) adds the desktop, transport and slot packages used by the updated Ghaf integration.

On a Ghaf host with runtime AppVMs enabled, use `sudo ghaf-runtime-appvm list` to see each app’s state and assigned VM. To check a bundled app’s cache availability and disk space before installing it, run `sudo ghaf-runtime-appvm check galculator`.

## Build and test

Run these commands from a checkout on `x86_64-linux` or `aarch64-linux` with Nix flakes enabled.

```sh
nix build --no-link .#ghaf-app-catalog .#ghaf-runtime-appvm
nix flake check
```

Run the integration tests from the same directory. The catalog test uses a local binary cache. The guest test uses Bubblewrap and a temporary Nix store.

```sh
nix develop -c bash packages/ghaf-app-catalog/test-catalog.sh
nix develop -c bash packages/ghaf-runtime-appvm/test-guest.sh
```

Downstream flakes can build the tools with their own Nixpkgs by calling `inputs.ghaf-runtime-appvm.lib.mkPackages { inherit pkgs; }`.
