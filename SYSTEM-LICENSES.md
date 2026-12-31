# system.img 同梱物ライセンス監査 (avb31, 2027-01-01)

対象: `system-mefes13-avb31.img` (Mefes 2.2)。debugfsで実イメージを走査。

## 同梱アプリ
- AOSP系 (CaptivePortalLogin, CertInstaller, DocumentsUI, DownloadProvider,
  ExternalStorageProvider, IntentResolver, KeyChain, LatinIME, Browser2,
  MediaProviderLegacy, MtpService, NetworkStack, PackageInstaller,
  SettingsProvider, Shell, VpnDialogs, FusedLocation, InputDevices,
  ProxyHandler, ExtShared, ModuleMetadata, OneTimeInitializer)
  — Apache License 2.0 ほか。イメージ内 `/system/etc/NOTICE.xml.gz`
  に各コンポーネントの表記が同梱されている。
- Lawnchair — Apache License 2.0
- Material Files — GPL-3.0 (ソースは公式リポジトリで入手可能)
- Cromite System WebView 153 — GPL-3.0。インストーラーが任意アプリとして
  取得する arm64 のみの再パッケージ (stub と同署名に再署名)。
  ソースは https://github.com/uazo/cromite で入手可能
- TrebleApp (phh) — GPL-3.0。日本語化RROは自作
- WebViewStub — 自作 (MIT、インストーラーと同梱のLICENSE)

## フォント
- M PLUS 1p — SIL Open Font License 1.1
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
GPL-3.0 の Material Files / TrebleApp は、対応ソースが公式
リポジトリで入手可能である旨を NOTICE.md に明記する。
vendor.img / vbmeta.img はプロプライエタリのため配布しない
(端末抽出+ローカルパッチ方式)。
