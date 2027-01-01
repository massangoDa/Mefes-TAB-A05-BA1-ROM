# system.img 同梱物ライセンス監査 (avb41, 2027-01-01)

対象: `system-mefes13-avb41.img` (Mefes 3.2)。実イメージ展開
(`system-avb41-work/root2`) を走査。avb31 (2.2) 版からの更新点:
Browser2 は product/app に現存、MefesLauncherPartner 追加 (avb32)、
phh-su 除去 (avb38)、rw-system.sh の su プレースホルダ除去 (avb41)。
新たな第三者コンポーネントの追加はない。

## 同梱アプリ
- AOSP系 (CaptivePortalLogin, CertInstaller, DocumentsUI,
  DownloadProvider, ExternalStorageProvider, IntentResolver,
  KeyChain, LatinIME, Browser2, MediaProviderLegacy, MtpService,
  NetworkStack, PackageInstaller, SettingsProvider, Shell,
  VpnDialogs, FusedLocation, InputDevices, ProxyHandler, ExtShared,
  ModuleMetadata, OneTimeInitializer)
  — Apache License 2.0 ほか。イメージ内 `/system/etc/NOTICE.xml.gz`
  に各コンポーネントの表記が同梱されている。
- Lawnchair 15 Beta 3 — Apache License 2.0。公式リリースAPKと
  バイト一致 (SHA-256 は manifest.json)。ライセンス文は
  `licenses/Apache-2.0.txt`。
  ソース: https://github.com/LawnchairLauncher/lawnchair
- Material Files 1.7.5 — GPL-3.0。公式リリースAPK
  (app-release-fdroid.apk) とバイト一致 (SHA-256 は manifest.json)。
  ライセンス文は `licenses/GPL-3.0-only.txt`。
  ソース: https://github.com/zhanghai/MaterialFiles/releases/tag/v1.7.5
- TrebleApp 1.0 (me.phh.treble.app, versionCode 1) — GPL-3.0。
  TrebleDroid/phh GSI ベース由来。日本語化RROは自作。
  ソース: https://github.com/TrebleDroid/treble_app
- phh Treble スクリプト群 (`/system/bin/rw-system.sh`,
  `phh-on-boot.sh`, `phh-on-data.sh`, `phh-securize.sh`,
  `phh-prop-handler.sh`, `phh-remotectl.sh`, `phh-ota` ほか)
  — GPL-3.0。TrebleDroid/phh GSI ベース由来で、Mefes 側の改変あり
  (avb38: phh-su 除去、avb41: rw-system.sh の su プレースホルダ除去)。
  ソース: https://github.com/TrebleDroid/device_phh_treble
- Cromite System WebView 153.0.8010.37 — GPL-3.0。イメージ内には
  自作 stub のみで、本体はインストーラーが任意アプリとして
  配布する arm64 のみの再パッケージ (stub と同署名に再署名)。
  手順と出所は `WEBVIEW-REPACK.md`、ライセンス文は
  `licenses/GPL-3.0-only.txt`。
  ソース: https://github.com/uazo/cromite
- WebViewStub / MefesLauncherPartner — 自作 (MIT)。

## フォント
- M PLUS 1p (Regular/Medium/Bold) — SIL Open Font License 1.1。
  著作権表示込みのライセンス文は `licenses/OFL-1.1-MPLUS1p.txt`
  (リポジトリ同梱。次回ビルドでイメージ内
  `/system/fonts/` への同梱も検討)。
- Noto Sans CJK / Noto Color Emoji / Noto Serif / Noto Sans Symbols
  — SIL Open Font License 1.1
- Roboto / Source Sans Pro / Droid Sans Mono / AndroidClock
  — Apache License 2.0 / SIL OFL

## その他
- td13 (TrebleDroid AOSP 13 GSI) ベース。GMSなし。
- LOS20由来のapex部品 (conscrypt/tzdata等) — Apache License 2.0 系。
- bootanimation・壁紙・RRO・first-bootスクリプト — 自作 (MIT)。
- cacerts — Mozilla CA証明書ストア (MPL 2.0 系の配布物)。

## 結論
system.img は再配布可能なライセンスの物のみで構成される。
GPL-3.0 の Material Files / TrebleApp / phh スクリプト群は、
正確な版と対応ソースURLを NOTICE.md と本書に明記し、
ライセンス文を `licenses/` に同梱する。
vendor.img / vbmeta.img はプロプライエタリのため配布しない
(端末抽出+ローカルパッチ方式)。
