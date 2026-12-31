# Third-party notices

Mefes Tools itself is MIT-licensed (see LICENSE). The following are
not part of this repository; the installer fetches them from their
official distribution points at runtime and verifies SHA-256.

- PySide6 / Qt — LGPLv3 (bundled into release binaries by PyInstaller)
- Android platform-tools (adb/fastboot) — Android SDK License;
  fetched from Google, never redistributed here
- Firefox — MPL 2.0 (Mozilla)
- Lawnchair — Apache License 2.0
- Material Files — GPL-3.0
- Cromite System WebView 153 (optional app, arm64-only repack,
  re-signed to match the Mefes WebView stub) — GPL-3.0;
  source: https://github.com/uazo/cromite
- Fossify Clock / Gallery — GPL-3.0
- Magisk (optional root, currently disabled) — GPL-3.0-or-later
- TrebleApp (phh, in the system image) — GPL-3.0; corresponding
  source is available from its official repository. Material Files
  (GPL-3.0) likewise. See SYSTEM-LICENSES.md for the full audit.
- M PLUS 1p font (in the system image) — SIL Open Font License 1.1
- Android / AOSP components in the system image — Apache License 2.0
  and other licenses as noted in the image

vendor.img and vbmeta.img contain proprietary binaries and are
**not distributed** by this project. They are extracted from the
user's own device or supplied by the user.
