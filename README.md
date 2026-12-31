# Mefes - TAB-A05-BA1 ROM

インストーラーは Mefes Tools。リポジトリ: `massangoDa/Mefes-TAB-A05-BA1-ROM-`

TAB-A05-BA1 に Mefes を入れるためのGUIツール。順番に確認して、
最後にボタンを押すだけ。確認のチェックと最終確認を通すまで
端末に何も書き込まない。

> **警告**: ブートローダーのアンロックと初回インストールでは
> データが全部消えます。保証やサービスの規約に触れる可能性が
> あります。自己責任で使ってください。

## 画面の流れ

1. **端末をつなぐ** — adb/fastboot 自動検出。機種 TAB-A05-BA1
   (fastboot product `a05ba`) とアンロック状態を確認。複数台は拒否。
   未解除ならアンロック用ウィザードが1画面1動作で案内する
   (EasyBLU工程と端末側の音量+確定は手作業、完了は自動検出)。
2. **ファイルを確認する** — SHA-256 / サイズ照合。
   - `system.img` はタグ固定のGitHub Releaseから取得する
     (同梱ファイルが一致すればダウンロードしない)。
     取得先は利用者キャッシュ `Mefes/rom/<version>/`。
     `.part` へ取得し、サイズとSHA-256が一致したものだけ使う。
   - `vendor.img` / `vbmeta.img` はプロプライエタリなバイナリを
     含むため**配布していない**。利用者自身の端末から取り出す
     (adb root が使える状態が必要) か、同梱ファイルを用意する。
     取り出した素のvendorには、ツールが同梱の `vendor-patch.json` で
     Mefes用パッチをローカル適用し、結果のSHA-256が一致したものだけ焼く。
     想定外の素イメージは拒否する。
3. **オプション** — 初回インストール / アップデート。
   端末確認時に自動判定し、手動選択は上書きされない。
   初回は初期化＋vendor/vbmeta/BCB確認が必須。
   root化 (Magisk) は既定OFF・準備中 (チェックボックス無効)。
4. **最初から入れるアプリ** — 既定ON:
   Firefox / Lawnchair / Material Files /
   Fossify Clock / Fossify Gallery。
   APKは書き込み前に公式配布元から取得しSHA-256を照合する。
   取得に失敗したアプリはスキップされ、OS導入は続行して
   「部分成功」として報告される。Lawnchairはホームアプリにも設定する。
5. **はじめる前の確認** — バックアップ確認 + 注意確認。
   実書き込みの直前に端末を再検出し、入れ替わりを検出する。
   Android起動中なら自動で fastboot へ遷移し、
   `product=a05ba` / `unlocked=yes` を実出力で判定してから焼く。

実行中は「100%になるまで、チャレンジタッチには触らないでください」
と表示する。中止はステップ間でのみ効く (書き込み途中で殺さない)。

## 安全ルール (実機で踏んだ地雷をコードに埋め込み済み)

- 焼いてよいのは **vbmeta / system / vendor だけ** (allowlist)。
- vbmeta は**純正をオプションなし**で焼く。`--disable-verity` /
  `--disable-verification` はこの端末で起動しなくなるので生成しない。
- **para は絶対に erase しない。** BCB は para 先頭2KiB、
  MTK ENV は 0x20000。クリアは先頭2048バイトのゼロ書き +
  sync + 読み戻し確認のみ。
- wipe は明示選択のときだけ。
- SHA-256が一致しないイメージ/APKは焼かない・入れない。

## 動かし方

```sh
pip install PySide6
python3 mefes_installer.py            # GUI
python3 mefes_installer.py --plan     # GUIなしで実行内容を表示
python3 mefes_installer.py --plan --profile first
python3 mefes_installer.py --selftest # 端末なしの自己検査
python3 -m pytest test_core.py test_wiring.py test_publish.py drivers/test_drivers.py -q
```

adb/fastboot、Google USBドライバ、MTK VCOMは同梱せず、
初回実行時に公式配布元から版固定＋SHA-256検証で取得する。

## 配布の形

- リポジトリ: ソース、README、LICENSE、NOTICE、manifest、テスト。
  ROMイメージやAPKは入れない。
- GitHub Release: `MefesTools-linux.zip` / `MefesTools-windows.zip`
  (ROMなし)、`system.img`、`manifest.json`、`SHA256SUMS.txt`。
  vendor/vbmetaはReleaseにも置かない。

## ビルド

```sh
# Linux
./packaging/build_linux.sh
python3 packaging/assemble_package.py --os linux \
    --dist dist/MefesInstaller --out dist/MefesInstaller-linux --no-images
# Windows (要 PyInstaller)
packaging\build_windows.bat
```

## 未検証

- Windows版の見た目と実機通し実行。
- vendor抽出→パッチ適用の自動化 (抽出とSHA判定まで実装済み)。
- root化 (Magisk) は設計と計画表示まで。版固定SHA確定と
  実機A/Bの後に有効化する。

## ライセンス

MIT (LICENSE参照)。第三者表記は NOTICE.md。
