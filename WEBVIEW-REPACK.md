# Cromite System WebView repack — provenance and procedure

`MefesWebView-153.0.8010.37-arm64.apk` is the one third-party
binary this project redistributes in modified form. It is
GPL-3.0 (Cromite, a Chromium fork by uazo). The GPL-3.0 text is
in `licenses/GPL-3.0-only.txt`.

## Upstream

- Project: https://github.com/uazo/cromite
- Release: `v153.0.8010.37-11507ac1061b5ea227806f5e84db5a57df6ccf6a`
- Asset: `arm64_SystemWebView.apk`
  (https://github.com/uazo/cromite/releases/download/v153.0.8010.37-11507ac1061b5ea227806f5e84db5a57df6ccf6a/arm64_SystemWebView.apk)
- Upstream SHA-256:
  `dcb233a86d58ca922f8aa08dd4216c9158450866286d727a1358e502e935baa3`
- Package `com.android.webview`, versionName 153.0.8010.37,
  versionCode 801003701. Despite the name, the upstream APK
  contains both `arm64-v8a` and `armeabi-v7a` native libraries.

Corresponding source is the Cromite repository at the release
tag above (Chromium source plus the Cromite patch set).

## Modification (verified 2027-01-01)

Entry-by-entry comparison of the upstream APK against the
repacked APK shows exactly three changes; every other entry is
byte-identical (same CRC):

1. Removed `lib/armeabi-v7a/libwebviewchromium.so` and
   `lib/armeabi-v7a/libcrashpad_handler_trampoline.so`
   (the target device is arm64-only; this is the whole
   305 MB → 196 MB size difference).
2. Removed the upstream signature (`META-INF/CERT.*`,
   `META-INF/MANIFEST.MF`).
3. Zipaligned and re-signed with the Mefes overlay key
   (`META-INF/MEFES-OV.*`), the same key that signs the
   in-image WebView stub, so Android accepts the APK as an
   update to the stub provider.

No code, resource, or manifest changes.

Result SHA-256 (pinned in `manifest.json`):
`dad07d8f98aaf7182f581b2184430c6554d0ebf688a0e742403caaf9cc2ab5d8`

## Reproduce

`packaging/repack_webview.py` performs steps 1–3:

    python3 packaging/repack_webview.py \
        --upstream arm64_SystemWebView.apk \
        --keystore <mefes-overlay.keystore> \
        --ks-pass <password> \
        --out MefesWebView-153.0.8010.37-arm64.apk

It verifies the upstream SHA-256 before touching anything and
refuses to run on a mismatch. zipalign/apksigner are taken from
`--build-tools` (default: `zipalign`/`apksigner` on PATH).
The signing key itself is not distributed; a differently-signed
repack is equivalent except for the signature.
