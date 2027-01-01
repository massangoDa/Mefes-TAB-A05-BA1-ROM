# Mefes Installer — Windows / Linux

TAB-A05-BA1 向け。Windows 10/11 x64 と Linux x86_64 で動きます
(Windows on ARM / Linux ARM64 は不可: Google platform-tools と
MediaTek VCOMドライバにARM64版がありません)。

## 初回実行で自動で行うこと (手作業なし)

Googleの platform-tools (adb/fastboot) とUSBドライバは、
Android SDKライセンスの再配布制限のため同梱していません。
代わりに初回実行時に公式配布元から版固定で取得し、
SHA-256を検証してユーザーキャッシュに置きます。

- platform-tools 37.0.1: dl.google.com
- Google USB Driver r13: dl.google.com (Windowsのみ)
- MediaTek VCOM 3.0.1504.0: Microsoft Update Catalog (Windowsのみ)

キャッシュ場所:
- Windows: `%LOCALAPPDATA%\Mefes\cache`
- Linux: `~/.cache/mefes` (XDG_CACHE_HOME尊重)

2回目以降はキャッシュを使います。初回にネット接続がない場合は、
ここで止まります (理由を表示します)。

## Windows

- 管理者権限が必要なのはドライバ導入時だけです。インストーラー本体は
  通常権限で動き、ドライバのときだけUACプロンプトが出ます。
- preloader/BROM (0E8D:2000/0003) はMediaTek VCOMドライバ、
  adb/fastboot (0E8D:201C) はGoogle USBドライバの
  Android Bootloader Interfaceを紐付けます。
- 自動で紐付けられなかった場合は、デバイスマネージャーでの
  手順をインストーラーが表示します。ドライバー署名の無効化や
  Zadigでの差し替えは不要です。
- SmartScreen警告が出る場合があります (未署名のため)。

## Linux

- カーネルドライバの導入は不要です。USB権限だけを udev ルールで設定します。
- 初回に一度だけ sudo/pkexec で
  `/etc/udev/rules.d/51-mefes-android.rules` を置き、
  plugdevグループへ追加します。インストーラー本体はrootで動かしません。
- ルール導入後は端末を抜き差ししてください。plugdevは再ログイン後に有効になります
  (systemd-logindのuaccessが効く環境では再ログインなしでも使えます)。
- AppImageではなく onedir フォルダ配布。フォルダごと置いて
  `MefesInstaller` を実行してください。

## 配布パッケージの形

```
MefesInstaller-<os>/
  MefesInstaller(.exe) + _internal/
  manifest.json
  images/vbmeta.img / vendor.img / system.img
  apps/                  (任意。同梱APKが無ければ取得+SHA検証)
  README-crossplatform.md
```

platform-tools/ やドライバがこのフォルダに入っていたら
それは誤りです (assemble_package.py が自動的に拒否します)。
