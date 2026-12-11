# SPDX-FileCopyrightText: 2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0
{
  lib,
  stdenvNoCC,
  python3,
  gtk4,
  wrapGAppsHook4,
  gobject-introspection,
  makeDesktopItem,
}:
let
  python = python3.withPackages (ps: [
    ps.pygobject3
    ps.pillow
  ]);
  launcher = makeDesktopItem {
    name = "ghaf-applications";
    desktopName = "Ghaf App Store";
    comment = "Install and manage applications in private AppVMs";
    exec = "ghaf-runtime-store";
    icon = "system-software-install";
    startupWMClass = "org.ghaf.Applications";
    categories = [
      "Settings"
      "PackageManager"
    ];
  };
in
stdenvNoCC.mkDerivation {
  name = "ghaf-runtime-store";
  dontUnpack = true;
  nativeBuildInputs = [
    wrapGAppsHook4
    gobject-introspection
  ];
  buildInputs = [ gtk4 ];
  meta.mainProgram = "ghaf-runtime-store";
  meta.license = lib.licenses.asl20;
  installPhase = ''
    mkdir -p "$out/bin" "$out/lib"
    cp ${./desktop.py} "$out/lib/desktop.py"
    cp ${../ghaf-runtime-appvm/metadata.py} "$out/lib/metadata.py"
    cp ${./window.py} "$out/lib/window.py"
    cp ${./transport.py} "$out/lib/transport.py"
    makeWrapper ${python}/bin/python3 "$out/bin/ghaf-runtime-store" --add-flags "$out/lib/desktop.py"
    ln -s ghaf-runtime-store "$out/bin/ghaf-applications"
    ln -s ${launcher}/share "$out/share"
  '';
}
