#!/usr/bin/env python3
"""Mefes GUI installer.

Nothing is written until the user checks the confirmations and
accepts the final confirmation dialog.  --plan prints the plan
without a GUI and installs nothing.

Run:  python3 mefes_installer.py [--manifest manifest.json]
CLI:  python3 mefes_installer.py --plan [--wipe]   # print plan, no GUI
      python3 mefes_installer.py --selftest        # core checks, no device
      python3 mefes_installer.py --install-drivers # Windows driver step
        (elevated; --dry-run prints the plan without installing)
"""
from __future__ import annotations

import argparse
import getpass
import math
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootseq
import hidden_process
import installer_core as core
import ui_theme
from drivers import artifacts, linux_udev, platform_support, windows_drivers

# Frozen onedir: __file__ points into _internal/, so the manifest and
# images next to the executable are found via installer_base_dir().
HERE = platform_support.installer_base_dir()


DO_NOT_TOUCH_TEXT = (
    "100%になるまで、チャレンジタッチには触らないでください。")


def confirm_dialog_text(first, wipe, root):
    """Final confirmation: a few lines, nothing else."""
    if first:
        lines = ["初回インストールです。データは全部消えます。"]
    elif wipe:
        lines = ["アップデートです。データは全部消えます。"]
    else:
        lines = ["アップデートです。データは残ります。"]
    if root:
        lines.append("root化します。セキュリティは下がります。")
    lines.append(DO_NOT_TOUCH_TEXT)
    lines.append("続けますか？")
    return "\n".join(lines)


# Lines the GUI log does not need: command echoes, raw fastboot
# chatter, repeated waits, and details already shown elsewhere in
# the window.  Failures and step progress always stay.  The full
# log is still written to the log file by installer_core.
_LOG_DROP_PREFIXES = (
    "$ ", "(dry-run", "(案内)",
    "[tools] adb/fastbootを確認しています",
    "[device] 実行直前に再確認:",
    "Sending ", "Writing ", "Resizing ", "Checking ",
    "OKAY", "Finished.", "Erasing ",
    "fastboot確認済み:", "fastboot到達:",
    "BCBクリア確認:", "同梱APKを使用:", "公式配布元から取得:",
    "起動待ち中…",
)
_LOG_DROP_CONTAINS = (
    "platform-tools取得中", "完了を検出", "(SHA-256照合済み)",
    "SHA-256 一致",
)


def display_log_lines(text):
    """Trim a log message to the lines worth showing in the GUI."""
    kept = []
    for line in str(text).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(_LOG_DROP_PREFIXES):
            continue
        if any(part in stripped for part in _LOG_DROP_CONTAINS):
            continue
        # Device state is already in the device card; only a
        # detection failure is news.
        if stripped.startswith("[device]") and "失敗" not in stripped:
            continue
        if line[:1] in (" ", "\t") and not any(
                word in stripped
                for word in ("失敗", "エラー", "起動完了", "中止",
                             "ください", "確認して", "選んで",
                             "アンロック", "再試行", "ケーブル")):
            continue
        kept.append(line.rstrip())
    return kept


class ToolSetupError(RuntimeError):
    """adb/fastboot could not be prepared; message is user-facing."""


def resolve_tools(base_dir=HERE, fetch=True, log=None, os_name=None,
                  ensure=None, find=None):
    """Return {'adb': str, 'fastboot': str} before device detection.

    fetch=True (real detect/install): first run downloads the pinned
    official platform-tools into the per-user cache (never bundled,
    Android SDK License) and verifies SHA-256.  Failure raises
    ToolSetupError with the reason so the caller stops instead of
    detecting with missing tools.
    fetch=False (plan preview / --plan / --selftest): never downloads;
    existing cache / next-to-installer / PATH tools are used, with
    plain names as placeholders for display.
    """
    os_name = os_name or platform_support.detect_os()
    if os_name not in ("windows", "linux"):
        raise ToolSetupError(
            f"このOS ({sys.platform}) には対応していません。"
            "WindowsかLinuxで実行してください。")
    if not platform_support.arch_supported(os_name):
        raise ToolSetupError(
            "このCPUアーキテクチャではGoogle公式platform-toolsが"
            "動きません (x86_64専用)。x86_64のPCで実行してください。")
    if fetch:
        ensure = ensure or platform_support.ensure_platform_tools
        shown = {"pct": -1}

        def _progress(done, size):
            # artifacts.download calls progress(done_bytes, total).
            if not log or not size:
                return
            pct = int(done * 100 / size)
            if pct >= shown["pct"] + 25 or pct == 100:
                shown["pct"] = pct
                log(f"[tools] platform-tools取得中 {pct}% "
                    f"({done // 1048576}/{size // 1048576}MB)")

        try:
            if log:
                log("[tools] adb/fastbootを確認しています"
                    " (初回だけ公式platform-toolsを取得・検証)")
            tools = ensure(os_name, Path(base_dir),
                           progress=_progress if log else None)
        except Exception as exc:
            raise ToolSetupError(
                "adb/fastboot (platform-tools) の準備に失敗しました: "
                f"{exc}\n初回だけ公式配布元からの取得が必要です。"
                "ネットワーク接続を確認して、もう一度試してください。"
            ) from exc
        return {name: str(path) for name, path in tools.items()}
    find = find or platform_support.find_tools
    found = find(os_name, Path(base_dir), artifacts.cache_dir_for(os_name))
    return {name: str(path) if path else name
            for name, path in found.items()}


def safe_detect_device(adb, fastboot, detect=None):
    """detect_device that never raises into a Qt slot.

    USB contention (another tool flashing), a missing/hung adb, or
    a decode error must come back as a plain "not found" message,
    not kill the installer window.
    """
    detect = detect or core.detect_device
    try:
        return detect(adb, fastboot)
    except Exception as exc:
        return core.DeviceInfo(
            mode="none",
            detail=("端末を確認できませんでした。"
                    "USBケーブルと、他のツールが端末を使っていないか"
                    f"確認して、もう一度押してください。({exc})"))


def _hvci_on(hvci_check=None):
    """Memory integrity definitely on?  Unknown counts as no."""
    check = hvci_check or windows_drivers.memory_integrity_enabled
    try:
        return check() is True
    except Exception:
        return False


def offer_windows_drivers(confirm, log, fetch=None, relaunch=None,
                          cache_dir=None, hvci_check=None):
    """Unelevated fetch, then elevated --install-drivers relaunch.

    Returns True if the elevated step was launched.  The driver
    install itself runs in the elevated copy; this process only
    guides.  Declining UAC or a fetch failure shows the manual
    fallback instead of pretending success.  If memory integrity
    (HVCI) is on, the guidance is shown BEFORE confirming or
    installing: staging would succeed but usb2ser.sys cannot load.
    The user still decides; we never turn HVCI off ourselves.
    """
    if _hvci_on(hvci_check):
        log("[drivers] " + windows_drivers.HVCI_GUIDANCE_JA)
    if not confirm():
        log("[drivers] ドライバ導入を見送りました。")
        return False
    cache = cache_dir or artifacts.cache_dir_for("windows")
    fetch = fetch or windows_drivers.fetch_driver_packages
    try:
        log("[drivers] 公式ドライバパッケージを取得・検証しています…")
        fetch(cache)
    except Exception as exc:
        log(f"[drivers] ドライバ取得に失敗しました: {exc}")
        log(windows_drivers.MANUAL_FALLBACK_JA)
        return False
    relaunch = relaunch or windows_drivers.relaunch_elevated
    try:
        launched = relaunch(["--install-drivers"])
    except Exception as exc:
        log(f"[drivers] 管理者権限での再起動に失敗しました: {exc}")
        log(windows_drivers.MANUAL_FALLBACK_JA)
        return False
    if not launched:
        log("[drivers] 管理者権限の許可が得られませんでした (UAC)。")
        log(windows_drivers.MANUAL_FALLBACK_JA)
        return False
    log("[drivers] 管理者権限でドライバ導入を開始しました。"
        "終わったら自動で端末を探します。")
    return True


def run_windows_driver_install(log, offer=None, hvci_check=None,
                               find_ports=None, without_driver=None,
                               wait=None):
    """Verify-time automatic driver install (Windows).

    Returns True once the VCOM driver binds (or the preloader
    instance is gone), False if it never binds.  If memory
    integrity (HVCI) is on, usb2ser.sys cannot load no matter
    what gets installed, and turning it off needs a reboot
    anyway: show the guidance and raise ValueError with it
    instead of burning the bind wait on a certain failure.
    installer_core surfaces that message as-is.
    """
    if _hvci_on(hvci_check):
        log(windows_drivers.HVCI_GUIDANCE_JA)
        raise ValueError(
            "MediaTekドライバを導入しても読み込めない状態です。\n"
            + windows_drivers.HVCI_GUIDANCE_JA
            + "\n切って再起動したら、もう一度「ファイルを確認する」"
              "を押してください。")
    if offer is None:
        # Already checked above; do not warn twice.
        offer = lambda: offer_windows_drivers(
            confirm=lambda: True, log=log, hvci_check=lambda: False)
    if not offer():
        return False
    log("MediaTekドライバを導入しています…")
    find_ports = find_ports or bootseq.find_preloader_ports
    without_driver = without_driver or bootseq.preloader_without_driver
    wait = wait or (lambda: threading.Event().wait(2))
    for _ in range(60):
        if find_ports():
            return True
        wait()
    # Instance disappearing only means the 3s window ended; that is
    # not proof the driver bound.  Caller surfaces replug guidance.
    return False


def offer_linux_udev(confirm, log, status=None, install=None,
                     username=None):
    """Offer one-time udev rules install when permission is missing.

    Returns True if rules were installed (caller should re-detect).
    The installer itself never runs as root; only the four commands
    in linux_udev.install_plan run via pkexec/sudo.
    """
    status = status or linux_udev.check_status()
    if status.ok:
        return False
    if not confirm():
        log("[udev] udevルール導入を見送りました。"
            "端末が見えない場合は権限不足の可能性があります。")
        return False
    install = install or linux_udev.install_rules
    user = username or getpass.getuser()
    try:
        for line in install(user):
            log(f"[udev] {line}")
    except Exception as exc:
        log(f"[udev] udevルール導入に失敗しました: {exc}")
        return False
    return True


def cli_install_drivers(args, os_name=None, runner=None, fetch=None,
                        is_admin=None, relaunch=None, force_bind=None,
                        cache_dir=None, out=print,
                        hvci_check=None) -> int:
    """--install-drivers: the elevated Windows driver step.

    --dry-run prints the exact plan and installs nothing (also how
    this is tested off-Windows).  Without admin rights it relaunches
    itself elevated (UAC) and the main installer stays unelevated.
    """
    os_name = os_name or platform_support.detect_os()
    cache = cache_dir or artifacts.cache_dir_for("windows")
    if out is print:
        _orig_out = out
        def out(message, _orig=_orig_out):
            try:
                _orig(message)
            except Exception:
                pass
            try:
                cache.mkdir(parents=True, exist_ok=True)
                with open(cache / "driver-install.log", "a",
                          encoding="utf-8") as fh:
                    fh.write(str(message) + "\n")
            except OSError:
                pass
    plan = windows_drivers.driver_install_plan(cache)
    if _hvci_on(hvci_check):
        # Before installing: staging succeeds under HVCI but
        # usb2ser.sys will not load until it is turned off and
        # the PC rebooted.  Guidance only; never change it here.
        out(windows_drivers.HVCI_GUIDANCE_JA)
    if getattr(args, "dry_run", False):
        out("ドライバ導入計画 (dry-run: 何も導入しません)")
        for step in plan:
            out(f"- {step.title}")
            out(f"  {' '.join(step.argv)}")
            if step.note:
                out(f"  ({step.note})")
        return 0
    if os_name != "windows":
        out("--install-drivers はWindows専用です。"
            "Linuxではudevルールで権限を付けます。")
        return 2
    admin = (is_admin or windows_drivers.is_admin)()
    if not admin:
        relaunch = relaunch or windows_drivers.relaunch_elevated
        if relaunch(["--install-drivers"]):
            out("管理者権限でドライバ導入を開始しました (UAC)。")
            return 0
        out("管理者権限の許可が得られませんでした (UAC)。")
        out(windows_drivers.MANUAL_FALLBACK_JA)
        return 1
    fetch = fetch or windows_drivers.fetch_driver_packages
    try:
        fetch(cache)
    except Exception as exc:
        out(f"ドライバ取得に失敗しました: {exc}")
        out(windows_drivers.MANUAL_FALLBACK_JA)
        return 1
    run = runner or hidden_process.run
    bind = force_bind or windows_drivers.force_bind_google_inf
    failures = []
    for step in plan:
        out(f"- {step.title}")
        if step.argv and step.argv[0].startswith("<UpdateDriver"):
            ok, err = bind(step.argv[1], Path(step.argv[2]))
            out(f"  force-bind: ok={ok} error={err}")
            if not ok:
                failures.append(step.title)
            continue
        result = run(step.argv, capture_output=True, text=True,
                     encoding="cp932", errors="replace", timeout=180)
        out(f"  rc={result.returncode}")
        for stream in (getattr(result, "stdout", ""),
                       getattr(result, "stderr", "")):
            if stream and stream.strip():
                out("  " + stream.strip())
        # 3010 = success, reboot required.
        if result.returncode not in (0, 3010):
            failures.append(step.title)
    if failures:
        out("一部失敗しました: " + ", ".join(failures))
        out(windows_drivers.MANUAL_FALLBACK_JA)
        out(windows_drivers.HVCI_POSSIBILITY_JA)
        return 1
    out("ドライバ導入が完了しました。"
        "インストーラーに戻ると自動で端末を探します。")
    return 0


def load_all(manifest_path: Path):
    manifest = core.Manifest.load(manifest_path)
    apps = core.load_apps(manifest_path)
    return manifest, apps


def full_plan(manifest, apps, base_dir, options, selected_apps, serial="",
              tools=None, apk_dir=None):
    tools = tools or {}
    adb = tools.get("adb") or core.find_tool("adb", HERE) or "adb"
    fastboot = (tools.get("fastboot")
                or core.find_tool("fastboot", HERE) or "fastboot")
    # Apps are fetched+verified BEFORE any destructive step; a fetch
    # failure is partial success, never an OS-install failure.
    apk_dir = Path(apk_dir) if apk_dir else core.default_apk_cache_dir()
    steps = core.app_prefetch_steps(apps, selected_apps, apk_dir)
    steps += core.image_prefetch_steps(manifest, options)
    # Flash paths: bundled/cache copies that already match; release
    # images fetched by the prefetch step land in the ROM cache.
    cache = core.default_rom_cache_dir(manifest)
    image_paths = {}
    for img in manifest.images:
        try:
            image_paths[img.partition] = core.resolve_image(
                manifest, img, base_dir, cache, fetch=False)
        except (FileNotFoundError, ValueError):
            image_paths[img.partition] = (core.extracted_image_path(img, cache)
                if img.source == "device"
                else cache / Path(img.file).name)
    steps += core.build_plan(manifest, base_dir, options,
                             adb=adb, fastboot=fastboot, serial=serial,
                             image_paths=image_paths)
    steps += core.app_install_steps(apps, selected_apps, apk_dir,
                                    adb=adb, serial=serial,
                                    include_boot_wait=False,
                                    include_fetch=False)
    return steps


def cli_plan(args) -> int:
    manifest_path = Path(args.manifest)
    manifest, apps = load_all(manifest_path)
    options = core.InstallOptions(
        wipe=args.wipe or args.profile == "first", profile=args.profile)
    selected = core.default_selected_apps(apps)
    print(f"{manifest.name} {manifest.version} / {manifest.model} "
          f"/ profile={args.profile}")
    print(f"任意アプリ(既定): {', '.join(selected) or 'なし'}")
    print(core.plan_text(full_plan(manifest, apps, manifest_path.parent,
                                   options, selected)))
    return 0


def cli_selftest(args) -> int:
    manifest_path = Path(args.manifest)
    manifest, apps = load_all(manifest_path)
    assert manifest.model == core.SUPPORTED_MODEL
    steps = full_plan(manifest, apps, manifest_path.parent,
                      core.InstallOptions(wipe=True),
                      core.default_selected_apps(apps))
    text = core.plan_text(steps)
    assert "--disable-verity" not in text and "--disable-verification" not in text
    assert not any("erase para" in " ".join(st.argv) for st in steps if st.argv)
    for part in ("vbmeta", "vendor", "system"):
        assert f"flash {part}" in text, part
    assert core.bcb_is_dirty(b"boot-recovery\x00" + b"\x00" * 100)
    assert not core.bcb_is_dirty(b"\x00" * 2048)
    assert core.parse_adb_devices("List of devices attached\nABC\tdevice\n") == [("ABC", "device")]
    assert core.parse_getvar("(bootloader) product: a05ba", "product") == "a05ba"
    kinds = [st.kind for st in steps]
    assert kinds.index("app_prefetch") < kinds.index("enter_fastboot")
    assert kinds.count("getvar_assert") == 2
    first_flash = next(i for i, st in enumerate(steps) if st.destructive)
    assert all(kinds.index(k) < first_flash
               for k in ("app_prefetch", "enter_fastboot", "getvar_assert"))
    events = []
    ok = core.execute_plan(steps, dry_run=True,
                           on_event=lambda e: events.append(e.message))
    assert ok and any("dry-run" in m for m in events)
    print("selftest OK")
    print(text)
    return 0


# --------------------------------------------------------------------- GUI
def run_gui(args) -> int:
    try:
        from PySide6.QtCore import (QObject,
                            Qt, QThread, QTimer, Signal)
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import (
            QApplication, QButtonGroup, QCheckBox, QDialog, QGraphicsDropShadowEffect,
            QGroupBox, QHBoxLayout, QLabel,
            QFileDialog, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
            QPushButton, QRadioButton, QScrollArea, QSizePolicy,
            QVBoxLayout, QWidget,
        )
    except ImportError:
        print("PySide6 がありません: pip install PySide6", file=sys.stderr)
        return 2

    from done_banner import DoneBanner

    manifest_path = Path(args.manifest)
    manifest, apps = load_all(manifest_path)
    base_dir = manifest_path.parent

    class Worker(QObject):
        event = Signal(object)
        finished = Signal(bool)

        def __init__(self, steps, context=None):
            super().__init__()
            self.steps = steps
            self.context = context or {}
            self.cancelled = threading.Event()

        def run(self):
            ok = False
            try:
                ok = core.execute_plan(
                    self.steps, dry_run=False,
                    should_cancel=self.cancelled.is_set,
                    on_event=lambda e: self.event.emit(e),
                    context=self.context,
                )
            except Exception as exc:
                self.event.emit(core.ExecEvent(
                    "error", f"予期しないエラー: {exc}"))
            finally:
                self.finished.emit(ok)

    class UnlockWizard(QDialog):
        """Step-by-step unlock assist.

        One action per screen, in plain words.  Steps whose
        completion can be seen read-only (adb/fastboot appearance,
        product, unlocked) advance by themselves via polling;
        steps that cannot (EasyBLU, on-device keys) wait for the
        できたら次へ button.  An already-unlocked device gets the
        done screen only: no warnings page, nothing runs.
        """
        detected = Signal(object)
        action_done = Signal(object)

        def __init__(self, parent, info, tools, log, cache_dir=None):
            super().__init__(parent)
            self.setWindowTitle("ブートローダーのアンロック")
            self.setMinimumSize(560, 460)
            self.tools = tools or {}
            self.log = log
            self.steps = core.build_unlock_wizard(
                info, self.tools.get("adb", "adb"),
                self.tools.get("fastboot", "fastboot"))
            self.index = -1            # -1 = warnings page
            self._detect_busy = False
            self._action_busy = False
            self._action_sent = False
            self._primary_mode = "ack"
            self.cache_dir = cache_dir
            self._setup_server = None
            self.detected.connect(self._on_detected)
            self.action_done.connect(self._on_action_done)

            layout = QVBoxLayout(self)
            layout.setContentsMargins(24, 20, 24, 20)
            layout.setSpacing(8)
            self.step_label = QLabel("")
            self.step_label.setObjectName("note")
            layout.addWidget(self.step_label)
            self.title_label = QLabel("")
            self.title_label.setWordWrap(True)
            self.title_label.setStyleSheet(
                "font-size:20px;font-weight:bold")
            layout.addWidget(self.title_label)
            self.instruction_label = QLabel("")
            self.instruction_label.setWordWrap(True)
            self.instruction_label.setStyleSheet("font-size:15px")
            layout.addWidget(self.instruction_label)
            self.ack_check = QCheckBox(
                "上の内容を理解しました（データが全部消えます）")
            self.ack_check.toggled.connect(self._refresh_primary)
            layout.addWidget(self.ack_check)
            self.status_label = QLabel("")
            self.status_label.setWordWrap(True)
            self.status_label.setObjectName("note")
            layout.addWidget(self.status_label)
            layout.addStretch(1)
            row = QHBoxLayout()
            row.setSpacing(8)
            self.back_btn = QPushButton("戻る")
            self.back_btn.clicked.connect(self._back)
            row.addWidget(self.back_btn)
            self.close_btn = QPushButton("やめる")
            self.close_btn.clicked.connect(self.reject)
            row.addWidget(self.close_btn)
            row.addStretch(1)
            self.primary_btn = QPushButton("")
            self.primary_btn.setObjectName("primary")
            self.primary_btn.clicked.connect(self._primary)
            row.addWidget(self.primary_btn)
            layout.addLayout(row)
            self.timer = QTimer(self)
            self.timer.setInterval(1500)
            self.timer.timeout.connect(self._poll)
            if core.unlock_gate(info) == "already":
                # Already unlocked: straight to the done screen.
                # No warnings page to click through, no polling.
                self.index = 0
                self._show_step()
            else:
                self._show_warnings()

        # -- pages ---------------------------------------------------
        def _show_warnings(self):
            self.index = -1
            self.step_label.setText("はじめる前に")
            self.title_label.setText("アンロックの前に確認してください")
            lines = ["・" + w for w in core.UNLOCK_WARNINGS]
            self.instruction_label.setText("\n".join(lines))
            self.ack_check.setVisible(True)
            self.status_label.setText("")
            self.back_btn.setEnabled(False)
            self._primary_mode = "ack"
            self.cache_dir = cache_dir
            self._setup_server = None
            self.primary_btn.setText("理解して始める")
            self._refresh_primary()

        def _show_step(self):
            step = self.steps[self.index]
            self._action_sent = False
            self.step_label.setText(
                f"ステップ {self.index + 1} / {len(self.steps)}")
            self.title_label.setText(step.title)
            self.instruction_label.setText(step.instruction)
            self.ack_check.setVisible(False)
            self.back_btn.setEnabled(
                self.index > 0 and not self._action_busy)
            if step.detect == "done":
                self.status_label.setText("")
                self._primary_mode = "close"
                self.primary_btn.setText("閉じる")
            elif step.action_kind == "first_install_prepare":
                self.status_label.setText(
                    "端末とPCが同じWi-Fiにつながっているか"
                    "確認してください。")
                self._primary_mode = "action"
                self.primary_btn.setText(step.action_label)
            elif step.detect == "manual":
                self.status_label.setText(
                    "終わったら下のボタンを押してください。")
                self._primary_mode = "manual"
                self.primary_btn.setText("できたら次へ")
            elif step.action:
                self.status_label.setText("自動で確認中…")
                self._primary_mode = "action"
                self.primary_btn.setText(step.action_label)
            else:
                self.status_label.setText("自動で確認中…")
                self._primary_mode = "waiting"
                self.primary_btn.setText("自動で確認中…")
            self._refresh_primary()
            if step.detect != "done":
                self._poll()

        def _refresh_primary(self):
            if self._primary_mode == "ack":
                self.primary_btn.setEnabled(self.ack_check.isChecked())
            elif self._primary_mode == "waiting" or self._action_busy:
                self.primary_btn.setEnabled(False)
            else:
                self.primary_btn.setEnabled(True)

        def _advance(self):
            if self.index + 1 >= len(self.steps):
                self.accept()
                return
            self.index += 1
            self._show_step()

        def _back(self):
            if self._action_busy or self.index <= 0:
                return
            self.index -= 1
            self._show_step()

        def _primary(self):
            try:
                self._primary_inner()
            except Exception as exc:
                self.status_label.setText(
                    f"? 失敗しました。もう一度試してください。({exc})")
                self.log(f"[unlock-wizard] 失敗: {exc!r}")

        def _primary_inner(self):
            mode = self._primary_mode
            if mode == "ack":
                self.timer.start()
                self.index = 0
                self._show_step()
            elif mode == "manual":
                self._advance()
            elif mode == "close":
                self.accept()
            elif mode in ("action", "retry"):
                self._run_action()

        # -- detection (read-only polling) ---------------------------
        def _poll(self):
            if (self._detect_busy
                    or self._action_busy or self.index < 0):
                return
            self._detect_busy = True
            adb = self.tools.get("adb", "adb")
            fastboot = self.tools.get("fastboot", "fastboot")

            def work():
                info = safe_detect_device(adb, fastboot)
                self.detected.emit(info)

            threading.Thread(target=work, daemon=True).start()

        def _on_detected(self, info):
            self._detect_busy = False
            if self.index < 0 or self._action_busy:
                return
            step = self.steps[self.index]
            if info.unlocked is True and step.detect != "done":
                # Turned out to be unlocked already (e.g. it was
                # unknown in Android): stop here, run nothing.
                self.log("[unlock-wizard] 解除済みを検出: 作業不要")
                self.timer.stop()
                self.index = len(self.steps) - 1
                self._show_step()
                return
            done = core.wizard_step_done(step, info)
            if done:
                self.log(f"[unlock-wizard] {step.id}: 完了を検出")
                self._advance()
                return
            if step.detect == "product" and info.mode == "fastboot" \
                    and info.product not in ("", core.SUPPORTED_PRODUCT):
                self.status_label.setText(
                    f"✕ 対象端末ではありません"
                    f"（product={info.product}）。"
                    "ケーブルを抜いて中止してください。")
                return
            if step.detect != "manual":
                self.status_label.setText(
                    f"自動で確認中…（{info.detail or info.mode}）")

        # -- actions (only on the user's button press) ---------------
        def _run_action(self):
            step = self.steps[self.index]
            if step.action_kind == "first_install_prepare":
                self._run_first_install_prepare()
                return
            if not step.action or self._action_busy:
                return
            self._action_busy = True
            self._action_sent = True
            self.back_btn.setEnabled(False)
            self._refresh_primary()
            if step.id == "unlock":
                self.status_label.setText(
                    "端末画面に確認が出たら、音量+キーで"
                    "確定してください…")
            else:
                self.status_label.setText("実行中…")
            self.log(f"[unlock-wizard] {step.id}: "
                     f"{' '.join(step.action)}")
            argv = list(step.action)
            timeout = 300 if step.id == "unlock" else 60

            adb = self.tools.get("adb", "adb")
            fastboot = self.tools.get("fastboot", "fastboot")

            def work():
                # Last check before anything is sent, off the GUI
                # thread: already unlocked -> send nothing.
                info = safe_detect_device(adb, fastboot)
                if info.unlocked is True:
                    self.action_done.emit((-2, "already-unlocked"))
                    return
                try:
                    r = hidden_process.run(argv, capture_output=True,
                                       text=True, timeout=timeout)
                    out = ((r.stdout or "") + (r.stderr or "")).strip()
                    self.action_done.emit((r.returncode, out))
                except Exception as exc:
                    self.action_done.emit((-1, str(exc)))

            threading.Thread(target=work, daemon=True).start()

        def _on_action_done(self, result):
            self._action_busy = False
            rc, out = result
            if rc == -2:
                self.log("[unlock-wizard] 解除済みのため実行しません")
                self.timer.stop()
                self.index = len(self.steps) - 1
                self._show_step()
                return
            step = self.steps[self.index]
            if out:
                self.log(f"[unlock-wizard] {step.id} 結果: {out}")
            self.back_btn.setEnabled(self.index > 0)
            if rc != 0:
                self.status_label.setText(
                    "✕ うまくいきませんでした。端末画面の表示を"
                    "確認して、もう一度試してください。"
                    + (f"（{out.splitlines()[-1]}）" if out else ""))
                self._primary_mode = "retry"
                self.primary_btn.setText("もう一度試す")
                self._refresh_primary()
                return
            if step.action_kind == "first_install_prepare":
                self.status_label.setText(out)
                self._primary_mode = "manual"
                self.primary_btn.setText("できたら次へ")
                self._refresh_primary()
                return
            # Command sent: completion is recognised by polling
            # (fastboot appearance / unlocked: yes), not assumed.
            self.status_label.setText("自動で確認中…")
            self._primary_mode = "waiting"
            self.primary_btn.setText("自動で確認中…")
            self._refresh_primary()
            self._poll()

        def _run_first_install_prepare(self):
            if self._action_busy:
                return
            self._action_busy = True
            self.back_btn.setEnabled(False)
            self._refresh_primary()
            self.status_label.setText(
                "配信サーバーを立てて、設定ファイルを置いています…")
            cache = self.cache_dir

            def work():
                try:
                    if cache is None:
                        raise ValueError("キャッシュ場所が不明です")
                    result = core.prepare_first_install(cache)
                    self._setup_server = result["server"]
                    self.action_done.emit(
                        (0, result["note"] + "。この画面は開いたまま"
                         "にしてください（配信中です）。"))
                except Exception as exc:
                    self.action_done.emit((-1, str(exc)))

            threading.Thread(target=work, daemon=True).start()

        def closeEvent(self, event):
            self.timer.stop()
            if self._setup_server is not None:
                self._setup_server.stop()
                self._setup_server = None
            super().closeEvent(event)

    class Window(QMainWindow):
        auto_detected = Signal(object)
        verify_done = Signal(object)
        verify_progress = Signal(object)
        verify_status = Signal(object)
        tools_done = Signal(object)
        manual_detected = Signal(object)
        log_line = Signal(object)

        def __init__(self, auto_detect=True):
            super().__init__()
            self.setWindowTitle(f"Mefes Tools {manifest.version}")
            self.resize(936, 640)
            self.setMinimumWidth(430 + 48 + 360)
            self.device = core.DeviceInfo()
            self.tools = None
            self.os_name = platform_support.detect_os()
            self.verified = False
            self.verifying = False
            self.verify_done.connect(self._on_verified)
            self.verify_progress.connect(self._on_verify_progress)
            self.verify_status.connect(self._on_verify_status)
            self.thread = None
            self.worker = None
            self._auto_detect_enabled = auto_detect
            self._detect_busy = False
            self._detect_signature = None
            self._auto_tools_failed = False
            self._data_before_first = True
            self._profile_was_first = False
            self.state_dir = core.default_state_dir()
            self.apk_dir = core.default_apk_cache_dir()
            self._tools_busy = False
            self._tools_callbacks = []
            self.tools_done.connect(self._on_tools_done)
            self.manual_detected.connect(self._on_manual_detected)
            self.log_line.connect(self.append_log)

            root = QWidget()
            # Left: main flow. Right: options panel, always shown
            # next to it (mass: 隣に付けっぱで良い).
            outer = QHBoxLayout(root)
            outer.setContentsMargins(16, 14, 16, 14)
            outer.setSpacing(16)
            main_panel = QWidget()
            main_panel.setMinimumWidth(430)
            layout = QVBoxLayout(main_panel)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(12)
            outer.addWidget(main_panel, 1)
            title = QLabel(f"<b><span style='font-size:22px'>Mefes Tools</span></b>"
                           f" &nbsp;{manifest.version} / {manifest.model} 専用")
            layout.addWidget(title)
            # No guidance banner: the next thing to press pulses
            # gently instead (refresh_summary picks the target).
            self._pulse_target = None
            self._pulse_effect = None
            self._pulse_phase = 0.0
            self._pulse_timer = QTimer(self)
            self._pulse_timer.setInterval(40)
            self._pulse_timer.timeout.connect(self._pulse_tick)

            # Device and file check side by side, to keep the
            # first screen short.
            status_row = QVBoxLayout()
            status_row.setSpacing(8)
            layout.addLayout(status_row)

            # 1. device
            box = QGroupBox("1. 端末をつなぐ")
            self.step_boxes = [(box, box.title())]
            v = QVBoxLayout(box)
            self.device_label = QLabel(
                "端末を探しています…\nUSBケーブルでつないでください。"
                if auto_detect else
                "USBケーブルで端末をつないでください。")
            self.device_label.setWordWrap(True)
            # Two wrapped lines must always fit; a compressed label
            # overlaps its own lines when the window is short.
            self.device_label.setMinimumHeight(44)
            v.addWidget(self.device_label)
            # Detection is automatic (startup + polling); this is
            # only a manual retry, e.g. to get the driver setup
            # offer, so it stays quiet and never pulses.
            btn = QPushButton("もう一度探す")
            btn.setObjectName("quiet")
            self.detect_btn = btn
            btn.clicked.connect(lambda: self.detect(manual=True))
            v.addWidget(btn)
            status_row.addWidget(box)

            # 2. package
            box = QGroupBox("2. ファイルを確認する")
            self.step_boxes.append((box, box.title()))
            v = QVBoxLayout(box)
            self.pkg_label = QLabel("まだ確認していません。")
            self.pkg_label.setWordWrap(True)
            self.pkg_label.setMinimumHeight(30)
            v.addWidget(self.pkg_label)
            self.pkg_progress = QProgressBar()
            self.pkg_progress.setFormat("%p%")
            self.pkg_progress.setMaximumHeight(20)
            self.pkg_progress.setVisible(False)
            v.addWidget(self.pkg_progress)
            btn = QPushButton("ファイルを確認する")
            btn.setObjectName("step")
            self.verify_btn = btn
            btn.clicked.connect(self.verify)
            v.addWidget(btn)
            status_row.addWidget(box)

            # Options stay visible on the right; no toggle.
            self.options_panel = QWidget()
            self.options_panel.setMinimumWidth(0)
            self.options_panel.setMaximumWidth(360)
            options_layout = QVBoxLayout(self.options_panel)
            options_layout.setContentsMargins(0, 0, 0, 0)
            options_layout.setSpacing(12)
            self.options_scroll = QScrollArea()
            self.options_scroll.setObjectName("side")
            options_layout.setContentsMargins(16, 0, 16, 12)
            self.options_scroll.setWidgetResizable(True)
            self.options_scroll.setWidget(self.options_panel)
            self.options_scroll.setMinimumWidth(360)
            self.options_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.options_scroll.setMaximumWidth(360)
            self.options_scroll.setVisible(True)
            outer.addWidget(self.options_scroll)

            # 3. options
            box = QGroupBox("オプション")
            v = QVBoxLayout(box)
            self.update_radio = QRadioButton(
                "アップデート（データ保持）")
            self.first_radio = QRadioButton(
                "初回インストール（初期化あり）")
            # Two separate groups: without them Qt makes all four
            # radios one exclusive set (same parent), so picking
            # 初回 cleared データを残す and vice versa.
            self.profile_group = QButtonGroup(self)
            self.profile_group.addButton(self.update_radio)
            self.profile_group.addButton(self.first_radio)
            self.update_radio.setChecked(True)
            self._profile_chosen_by_user = False
            for radio in (self.update_radio, self.first_radio):
                radio.toggled.connect(
                    lambda checked: checked and self.apply_profile())
                # clicked only fires for real user clicks, not for
                # programmatic setChecked during detection.
                radio.clicked.connect(
                    lambda _checked=False:
                    setattr(self, "_profile_chosen_by_user", True))
            v.addWidget(self.update_radio)
            v.addWidget(self.first_radio)
            v.addWidget(QLabel("<b>データ</b>"))
            self.keep_radio = QRadioButton("データを残す")
            self.wipe_radio = QRadioButton(
                "初期化する（全部消えます）")
            self.data_group = QButtonGroup(self)
            self.data_group.addButton(self.keep_radio)
            self.data_group.addButton(self.wipe_radio)
            self.keep_radio.setChecked(True)
            for radio in (self.keep_radio, self.wipe_radio):
                radio.toggled.connect(
                    lambda checked: checked and self.refresh_summary())
            v.addWidget(self.keep_radio)
            v.addWidget(self.wipe_radio)
            # Write targets are not a choice: vendor and vbmeta
            # are always written (see options()), so there is no
            # button or checkbox for them.  BCB clearing is the
            # same; the hidden widget only carries its value into
            # options().
            self.bcb_check = QCheckBox(
                "再起動の指示を掃除する（BCB・自動）")
            self.bcb_check.setChecked(True)
            self.bcb_check.setVisible(False)
            self.unlock_btn = QPushButton("ブートローダーをアンロックする…")
            self.unlock_btn.clicked.connect(self.unlock_flow)
            v.addWidget(self.unlock_btn)
            ready, why = core.root_ready(manifest)
            self.root_check = QCheckBox(
                "root化する (Magisk)" if ready
                else "root化する (Magisk・準備中)")
            self.root_check.setChecked(False)  # default OFF, opt-in only
            self.root_check.setEnabled(ready)
            self.root_check.setToolTip(
                core.ROOT_WARNING_JA + ((" " + why) if why else ""))
            v.addWidget(self.root_check)
            self.root_label = QLabel(core.ROOT_WARNING_JA)
            self.root_label.setWordWrap(True)
            self.root_label.setVisible(False)
            self.root_check.toggled.connect(self.root_label.setVisible)
            v.addWidget(self.root_label)
            # Status lines only: hidden until there is something
            # to say, instead of permanent explanations.
            self.unlock_label = QLabel("")
            self.unlock_label.setWordWrap(True)
            self.unlock_label.setVisible(False)
            v.addWidget(self.unlock_label)
            self.profile_label = QLabel("")
            self.profile_label.setWordWrap(True)
            self.profile_label.setVisible(False)
            v.addWidget(self.profile_label)
            options_layout.addWidget(box)

            # 4. optional apps
            box = QGroupBox("最初から入れるアプリ")
            v = QVBoxLayout(box)
            v.setSpacing(8)
            self.app_checks: dict[str, QCheckBox] = {}
            # Short labels: the panel is 360px wide and checkbox
            # text does not wrap, so long names/notes clip off
            # the right edge instead of folding.
            short_labels = {
                "webview": ("WebView", ""),
                "aurorastore": ("Aurora Store", "Playストア用"),
            }
            for app in apps:
                name, note = short_labels.get(
                    app.id,
                    (app.name,
                     app.note.split(chr(40))[0].strip() if app.note
                     else ""))
                label = f"{name} ({app.size // 1048576}MB)"
                if note:
                    label += f" — {note}"
                check = QCheckBox(label)
                check.setObjectName("appRow")
                check.setChecked(app.default_checked)
                check.setMinimumHeight(46)
                check.setCursor(Qt.PointingHandCursor)
                check.setSizePolicy(QSizePolicy.Expanding,
                                    QSizePolicy.Fixed)
                check.toggled.connect(self.refresh_summary)
                self.app_checks[app.id] = check
                v.addWidget(check)
            options_layout.addWidget(box)

            # 5. confirmations
            box = QGroupBox("3. はじめる前の確認")
            self.step_boxes.append((box, box.title()))
            v = QVBoxLayout(box)
            self.backup_check = QCheckBox(
                "大事なデータはバックアップ済み（または消えてもよい）")
            self.understand_check = QCheckBox(
                "終わるまでケーブルを抜かない")
            for w in (self.backup_check, self.understand_check):
                v.addWidget(w)
            self.backup_check.toggled.connect(self.refresh_summary)
            self.understand_check.toggled.connect(self.refresh_summary)
            layout.addWidget(box)

            self.choice_label = QLabel("")
            self.choice_label.setWordWrap(True)
            self.choice_label.setObjectName("choice")
            layout.addWidget(self.choice_label)
            # Interrupted previous run: on screen, not only in the
            # hidden log, with its settings restored below.
            self.resume_label = QLabel("")
            self.resume_label.setWordWrap(True)
            self.resume_label.setObjectName("warning")
            self.resume_label.setVisible(False)
            layout.addWidget(self.resume_label)
            row = QHBoxLayout()
            row.setSpacing(8)
            self.plan_btn = QPushButton("実行内容を見る")
            self.plan_btn.setObjectName("plan")
            self.plan_btn.clicked.connect(self.show_plan)
            self.install_btn = QPushButton("インストールする")
            self.install_btn.setObjectName("primary")
            self.install_btn.clicked.connect(self.install)
            self.cancel_btn = QPushButton("中止")
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.clicked.connect(self.cancel)
            self.retry_apps_btn = QPushButton("アプリ再試行")
            self.retry_apps_btn.setEnabled(False)
            self.retry_apps_btn.clicked.connect(self.retry_apps)
            self.export_log_btn = QPushButton("ログを保存")
            self.export_log_btn.clicked.connect(self.export_log)
            row.addWidget(self.plan_btn, 1)
            row.addWidget(self.install_btn, 1)
            layout.addLayout(row)
            row2 = QHBoxLayout()
            row2.setSpacing(8)
            # 中止/再試行 only exist while relevant; an always-visible
            # disabled button just raises questions.
            self.cancel_btn.setVisible(False)
            self.retry_apps_btn.setVisible(False)
            self.export_log_btn.setObjectName("quiet")
            row2.addWidget(self.cancel_btn)
            row2.addWidget(self.retry_apps_btn)
            row2.addStretch(1)
            row2.addWidget(self.export_log_btn)
            layout.addLayout(row2)

            self.do_not_touch_label = QLabel(DO_NOT_TOUCH_TEXT)
            self.do_not_touch_label.setWordWrap(True)
            self.do_not_touch_label.setObjectName("warning")
            self.do_not_touch_label.setVisible(False)
            layout.addWidget(self.do_not_touch_label)
            self.done_banner = DoneBanner()
            layout.addWidget(self.done_banner)
            self.progress = QProgressBar()
            self.progress.setFormat("%p%")
            self.progress.setMaximumHeight(20)
            self.progress.setVisible(False)
            layout.addWidget(self.progress)
            self.log_toggle = QPushButton("実行ログ")
            self.log_toggle.setObjectName("quiet")
            self.log_toggle.setCheckable(True)
            self.log_toggle.toggled.connect(self.set_log_visible)
            layout.addWidget(self.log_toggle)
            self.log = QPlainTextEdit()
            self.log.setReadOnly(True)
            self.log.setMaximumHeight(180)
            self.log.setVisible(False)
            layout.addWidget(self.log)
            self.setCentralWidget(root)
            self.failed_app_ids: list[str] = []
            self.refresh_summary()
            self._detect_timer = QTimer(self)
            self._detect_timer.setInterval(2000)
            self._detect_timer.timeout.connect(self._auto_detect_tick)
            self.auto_detected.connect(self._on_auto_detected)
            if self._auto_detect_enabled:
                QTimer.singleShot(300, self._start_auto_detect)
            incomplete = core.incomplete_journal(
                base_dir, state_dir=self.state_dir)
            if incomplete:
                self._restore_journal_settings(incomplete)
                advice = (core.resume_advice(incomplete) + "\n"
                          + core.restore_guidance()
                          + "\n前回の設定を復元しました。"
                          "確認チェックだけ入れ直してください。")
                self.resume_label.setText(advice)
                self.resume_label.setVisible(True)
                self.append_log("[journal] " + advice)

        # -- actions ------------------------------------------------------
        PANEL_W = 360
        BASE_W = 560

        def _panel_target(self):
            # Fit inside the screen: shrink the panel (it scrolls)
            # rather than letting it clip off the window edge.
            screen = self.screen()
            avail = screen.availableGeometry().width() if screen else 1280
            return max(300, min(self.PANEL_W, avail - 430 - 48))

        def _fit_window(self):
            width = self.BASE_W + self._panel_target() + 16
            height = 640
            if self.log.isVisible():
                height += 190
            self.setMinimumWidth(430 + 48 + self._panel_target())
            self.resize(width, min(height, 920))

        def _show_running(self, steps):
            self._stop_pulse()
            self._set_busy(True)
            self.done_banner.hide()
            self.log_toggle.setChecked(True)
            self.do_not_touch_label.setVisible(True)
            self.progress.setRange(0, len(steps))
            self.progress.setValue(0)
            self.progress.setVisible(True)

        def _set_busy(self, busy):
            # 書き込み中は設定変更や手動検出をさせない。
            for w in (self.options_panel, self.detect_btn,
                      self.verify_btn, self.plan_btn, self.unlock_btn):
                w.setEnabled(not busy)

        def closeEvent(self, event):
            if getattr(self, "verifying", False):
                QMessageBox.warning(
                    self, "確認中です",
                    "端末からファイルを取り出している間は閉じられません。"
                    "\n終わるまで待ってください。")
                event.ignore()
                return
            if self.thread is not None and self.thread.isRunning():
                QMessageBox.warning(
                    self, "書き込み中です", DO_NOT_TOUCH_TEXT
                    + "\n終わるまで閉じられません。")
                event.ignore()
                return
            super().closeEvent(event)

        def run_steps(self, steps):
            self._show_running(steps)
            self.install_btn.setEnabled(False)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            context = {"adb": (self.tools or {}).get("adb", "adb"),
                       "fastboot": (self.tools or {}).get("fastboot", "fastboot"),
                       "serial": self.device.serial,
                       "apps_by_id": {a.id: a for a in apps},
                       "apk_dir": self.apk_dir,
                       "log_path": core.log_path(state_dir=self.state_dir)}
            self.worker = Worker(steps, context)
            self.thread = QThread()
            self.worker.moveToThread(self.thread)
            self.thread.started.connect(self.worker.run)
            self.worker.event.connect(self.on_event)
            self.worker.finished.connect(self.on_finished)
            self.thread.start()

        def _set_unlock_label(self, text):
            self.unlock_label.setText(text)
            self.unlock_label.setVisible(bool(text))

        def _restore_journal_settings(self, data):
            """Restore profile/data/root/apps from an interrupted run.

            Confirmation checkboxes are NOT restored: the user must
            re-check them before anything can run again.
            """
            if data.get("profile") == "first":
                self.first_radio.setChecked(True)
            else:
                self.update_radio.setChecked(True)
                if data.get("wipe"):
                    self.wipe_radio.setChecked(True)
                else:
                    self.keep_radio.setChecked(True)
            self._profile_chosen_by_user = True
            self.apply_profile()
            if getattr(self, "root_check", None) is not None:
                self.root_check.setChecked(
                    bool(data.get("root_magisk"))
                    and self.root_check.isEnabled())
            selected = set(data.get("selected_apps") or [])
            for app_id, check in self.app_checks.items():
                check.setChecked(app_id in selected)
            self.refresh_summary()

        def unlock_flow(self):
            """Guided bootloader unlock."""
            try:
                self._unlock_flow()
            except Exception as exc:
                self._set_unlock_label(
                    f"? アンロック確認に失敗しました。({exc})")
                self.append_log(f"[unlock] 失敗: {exc!r}")

        def _unlock_flow(self):
            """Open the step-by-step unlock assist wizard.

            The device is re-detected first, every time: if it is
            already unlocked, this stops here and the wizard (and
            any reboot or unlock command) never starts.
            """
            def after_detect():
                if core.unlock_gate(self.device) == "already":
                    self._set_unlock_label(
                        "✓ ブートローダーは解除済みです。作業は不要です。")
                    self.append_log("[unlock] 解除済みのため開始しません")
                    return
                def after_tools(ok):
                    if not ok:
                        return
                    wizard = UnlockWizard(
                        self, self.device, self.tools, self.append_log,
                        cache_dir=core.default_rom_cache_dir(manifest))
                    wizard.exec()
                    self.detect(manual=True)
                    if core.unlock_status(self.device) == "already":
                        self._set_unlock_label(
                            "✓ ブートローダーは解除済みです。次に"
                        "「ファイルを確認する」を押してください。")
                self.ensure_tools_async(True, after_tools)
            self.detect(manual=True, on_done=after_detect)

        def set_log_visible(self, visible):
            self.log.setVisible(visible)
            self.log_toggle.setText(
                "実行ログを閉じる" if visible else "実行ログ")
            if visible:
                self._scroll_log_to_bottom()
            self._fit_window()

        def _scroll_log_to_bottom(self):
            bar = self.log.verticalScrollBar()
            bar.setValue(bar.maximum())

        def append_log(self, text, raw=False):
            lines = (str(text).splitlines() if raw
                     else display_log_lines(text))
            for line in lines:
                if line.strip():
                    self.log.appendPlainText(line)
            if lines:
                # The log flows by itself; newest line stays visible.
                self._scroll_log_to_bottom()

        def ensure_tools(self, fetch=True):
            """Synchronous only for fetch=False (plan preview, no
            download, no device probe).  Real preparation goes
            through ensure_tools_async so first-run platform-tools
            download never freezes the GUI thread."""
            if self.tools is not None:
                return True
            if fetch:
                raise RuntimeError(
                    "ensure_tools fetch must use the async path")
            try:
                self.tools = resolve_tools(
                    base_dir, fetch=False, log=self.append_log,
                    os_name=self.os_name)
            except Exception as exc:
                self.device_label.setText(str(exc))
                self.append_log(f"[tools] {exc}")
                return False
            return True

        def ensure_tools_async(self, fetch, on_done):
            """Prepare adb/fastboot on a worker thread.

            on_done(ok) runs on the GUI thread.  Concurrent callers
            queue behind the one preparation instead of racing the
            download/cache.
            """
            if self.tools is not None:
                on_done(True)
                return
            self._tools_callbacks.append(on_done)
            if self._tools_busy:
                return
            self._tools_busy = True
            self.device_label.setText(
                "adb/fastbootを準備しています…\n"
                "初回だけ公式platform-toolsを取得します。")

            def work():
                try:
                    tools = resolve_tools(
                        base_dir, fetch=fetch,
                        log=lambda m: self.log_line.emit(m),
                        os_name=self.os_name)
                    self.tools_done.emit((tools, None))
                except Exception as exc:
                    self.tools_done.emit((None, exc))

            threading.Thread(target=work, daemon=True).start()

        def _on_tools_done(self, outcome):
            tools, exc = outcome
            self._tools_busy = False
            callbacks, self._tools_callbacks = self._tools_callbacks, []
            if exc is not None:
                self.device_label.setText(str(exc))
                self.append_log(f"[tools] {exc}")
                QMessageBox.warning(self, "adb/fastbootの準備", str(exc))
                for cb in callbacks:
                    cb(False)
                return
            self.tools = tools
            for cb in callbacks:
                cb(True)

        def offer_driver_setup(self):
            """Device not seen: guide driver/permission setup once.

            Returns True when setup ran synchronously (Linux udev)
            and detection should be retried immediately.
            """
            if self.os_name == "windows":
                try:
                    devices = windows_drivers.enum_connected_devices()
                except Exception as exc:
                    self.append_log(f"[drivers] デバイス列挙失敗: {exc}")
                    return False
                targets = [d for d in devices
                           if d.is_target and d.needs_driver]
                if not targets:
                    self.append_log(
                        "[drivers] ドライバ不足の対象デバイスは"
                        "見つかりませんでした。ケーブルと端末の"
                        "モード (Android/fastboot) を確認してください。")
                    return False
                names = ", ".join(
                    f"{d.vid_pid[0]}:{d.vid_pid[1]}" for d in targets)
                text = (f"ドライバが当たっていない端末 ({names}) が"
                        "あります。公式ドライバを取得して、"
                        "管理者権限 (UAC) で導入しますか？")
                if _hvci_on():
                    # On screen before installing, not only in
                    # the log: it will not load as-is.
                    text += "\n\n" + windows_drivers.HVCI_GUIDANCE_JA
                offer_windows_drivers(
                    confirm=lambda: QMessageBox.question(
                        self, "USBドライバの導入", text
                        ) == QMessageBox.StandardButton.Yes,
                    log=self.append_log)
                return False
            if self.os_name == "linux":
                return offer_linux_udev(
                    confirm=lambda: QMessageBox.question(
                        self, "USB権限の設定",
                        "端末へのアクセス権限 (udevルール) が"
                        "入っていません。一度だけ管理者権限で"
                        "udevルールを入れますか？"
                        ) == QMessageBox.StandardButton.Yes,
                    log=self.append_log)
            return False

        def detect(self, _retry=True, manual=False, on_done=None):
            """Manual detection on a worker thread (tools download
            and the adb/fastboot probe never block the GUI)."""
            def after_tools(ok):
                if not ok:
                    if not manual:
                        self._auto_tools_failed = True
                        self._detect_timer.stop()
                    if on_done:
                        on_done()
                    return
                adb, fastboot = self.tools["adb"], self.tools["fastboot"]

                def probe():
                    info = safe_detect_device(adb, fastboot)
                    self.manual_detected.emit(
                        (info, _retry, manual, on_done))

                threading.Thread(target=probe, daemon=True).start()

            self.ensure_tools_async(True, after_tools)

        def _on_manual_detected(self, outcome):
            info, _retry, manual, on_done = outcome
            try:
                self._apply_detected(info, _retry=_retry, manual=manual)
            except Exception as exc:
                self.device = core.DeviceInfo(
                    mode="none",
                    detail=("端末を確認できませんでした。"
                            "USBケーブルを確認して、もう一度"
                            f"押してください。({exc})"))
                self.device_label.setText(self.device.detail)
                self.append_log(f"[device] 検出失敗: {exc!r}")
                self.refresh_summary()
            if on_done:
                on_done()

        # -- automatic detection --------------------------------------
        # Startup + 2s polling until a supported device is found.
        # Read-only (adb/fastboot devices + getprop/getvar).  The
        # probe runs off the GUI thread; the driver-setup offer is
        # manual-only so no dialog pops up unasked while polling.
        def _start_auto_detect(self):
            self._auto_detect_tick()
            if not self.device.model_ok and not self._auto_tools_failed:
                self._detect_timer.start()

        def _auto_detect_tick(self):
            if (self._detect_busy or self._auto_tools_failed
                    or getattr(self, "verifying", False)
                    or self.device.model_ok
                    or (self.thread is not None
                        and self.thread.isRunning())
                    or QApplication.activeModalWidget() is not None):
                return
            if self.tools is None:
                # First tick prepares adb/fastboot on a worker
                # thread (pinned official download on first run).
                def after_tools(ok):
                    if not ok:
                        self._auto_tools_failed = True
                        self._detect_timer.stop()
                        return
                    self._auto_detect_tick()

                self.ensure_tools_async(True, after_tools)
                return
            self._detect_busy = True
            adb, fastboot = self.tools["adb"], self.tools["fastboot"]
            def probe():
                self.auto_detected.emit(
                    safe_detect_device(adb, fastboot))
            threading.Thread(target=probe, daemon=True).start()

        def _on_auto_detected(self, info):
            self._detect_busy = False
            if self.thread is not None and self.thread.isRunning():
                return
            self._apply_detected(info, manual=False)

        def _apply_detected(self, info, _retry=True, manual=False):
            self.device = info
            d = self.device
            signature = (d.mode, d.serial, d.model, d.product,
                         d.unlocked, d.detail, d.mefes_version)
            changed = signature != self._detect_signature
            self._detect_signature = signature
            if d.mode in ("adb", "fastboot", "recovery"):
                unlocked = {True: "解除済み", False: "未解除"}.get(
                    d.unlocked, "不明")
                # No serial here: it made the line wrap and overlap.
                self.device_label.setText(
                    f"{d.support_reason}\n"
                    f"{d.detail} / ブートローダー: {unlocked}")
            elif not manual and d.mode == "none" \
                    and "未許可" not in d.detail:
                self.device_label.setText(
                    "端末を探しています…\n"
                    "USBケーブルでつないでください。")
            else:
                self.device_label.setText(d.detail)
            if manual or changed:
                self.append_log(f"[device] {self.device_label.text()}")
            if d.model_ok:
                self._detect_timer.stop()
            elif manual and self._auto_detect_enabled \
                    and not self._auto_tools_failed:
                self._detect_timer.start()
            if manual and d.mode == "none" and _retry \
                    and self.offer_driver_setup():
                self.detect(_retry=False, manual=True)
                return
            rec = core.recommend_profile(self.device)
            if self._profile_chosen_by_user:
                chosen = ("初回インストール（初期化あり）"
                          if self.first_radio.isChecked()
                          else "アップデート（データ保持）")
                self.profile_label.setText(
                    f"選んだ「{chosen}」のまま進めます。")
                self.profile_label.setVisible(True)
            elif rec == "update":
                self.update_radio.setChecked(True)
                self.profile_label.setText(
                    "Mefesの端末なので「アップデート」を選んでいます。")
                self.profile_label.setVisible(True)
            elif rec == "first":
                self.first_radio.setChecked(True)
                self.profile_label.setText(
                    "Mefesではない端末なので「初回インストール」を"
                    "選んでいます。")
                self.profile_label.setVisible(True)
            self.apply_profile()
            self.refresh_summary()

        def verify(self):
            if self.verifying:
                return
            # Tools preparation (first-run download) off-thread too.
            self.ensure_tools_async(
                True, lambda ok: ok and self._verify_body())

        def _verify_body(self):
            # 取得とハッシュ計算は時間がかかるので別スレッドで行う。
            # resolve_image が SHA-256 照合まで済ませるので、ここで
            # もう一度ハッシュし直さない（以前は二重に計算していた）。
            if self.verifying:
                return
            self.verifying = True
            self._detect_timer.stop()
            for w in (self.detect_btn, self.unlock_btn, self.plan_btn,
                      self.options_panel):
                w.setEnabled(False)
            self._verify_status_text = ""
            self.verified = False
            self.verify_btn.setEnabled(False)
            self._set_pkg_text("確認しています… 0%")
            self.pkg_progress.setRange(0, 100)
            self.pkg_progress.setValue(0)
            self.pkg_progress.setVisible(True)
            self.refresh_summary()

            sizes = {img.partition: max(img.size, 1)
                     for img in manifest.images}
            total_size = sum(sizes.values())
            fractions = {}
            last_pct = [-1]

            def progress(partition, done, total, phase):
                if total:
                    fractions[partition] = max(
                        fractions.get(partition, 0.0),
                        min(done / total, 1.0))
                pct = int(100 * sum(
                    fractions.get(p, 0.0) * sizes[p]
                    for p in sizes) / total_size)
                if pct != last_pct[0]:
                    last_pct[0] = pct
                    self.verify_progress.emit((pct, partition, phase))

            adb = (self.tools or {}).get("adb", "")
            fastboot = (self.tools or {}).get("fastboot", "")
            serial = self.device.serial if self.device.mode in (
                "adb", "recovery") else ""

            device_mode = self.device.mode
            mefes_version = self.device.mefes_version

            def install_drivers_cb():
                # Windows: preloader present but VCOM driver unbound.
                # Run the driver install automatically (the UAC
                # prompt is the confirmation), then wait until the
                # driver binds.  Runs on the verify worker thread;
                # status goes through the Qt signal.  HVCI on raises
                # ValueError with the guidance (see the helper).
                def log(message):
                    self.verify_status.emit(
                        str(message).replace("[drivers] ", ""))
                return run_windows_driver_install(log=log)

            install_drivers = (install_drivers_cb
                               if self.os_name == "windows" else None)

            def work():
                paths, problems = {}, []
                cache = core.default_rom_cache_dir(manifest)
                device_imgs = [i for i in manifest.images
                               if i.source == "device"]
                other_imgs = [i for i in manifest.images
                              if i.source != "device"]

                def device_group():
                    # vendor/vbmetaは配布しない。無ければrecoveryで
                    # 取り出す（adb接続中は自動再起動、未接続の純正は
                    # ホーム＋電源の案内を画面に出して待つ）。進捗と
                    # 案内は画面に出す。
                    try:
                        got = core.ensure_device_images(
                            manifest, device_imgs, base_dir, cache,
                            adb=adb, serial=serial,
                            device_mode=device_mode,
                            mefes_version=mefes_version,
                            progress=progress,
                            status=lambda m: self.verify_status.emit(m),
                            fastboot=fastboot,
                            install_drivers=install_drivers,
                            driver_failure_hint=(
                                windows_drivers.HVCI_POSSIBILITY_JA
                                if self.os_name == "windows"
                                else ""))
                        return got, None
                    except Exception as exc:
                        return {}, str(exc)
                    finally:
                        # 抽出が終わったら状態表示を解除し、残りの
                        # system取得の％表示に戻す。
                        self.verify_status.emit("")
                        for img in device_imgs:
                            fractions[img.partition] = 1.0

                def one(img):
                    try:
                        return img.partition, core.resolve_image(
                            manifest, img, base_dir, cache, fetch=True,
                            progress=progress), None
                    except Exception as exc:
                        return img.partition, None, str(exc)
                    finally:
                        fractions[img.partition] = 1.0

                # system取得と端末からの取り出しを並列に進める。
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_device = pool.submit(device_group)
                    futs = [pool.submit(one, img) for img in other_imgs]
                    got, problem = fut_device.result()
                    paths.update(got)
                    if problem:
                        problems.append(problem)
                    for fut in futs:
                        partition, path, problem = fut.result()
                        if path is not None:
                            paths[partition] = path
                        if problem:
                            problems.append(problem)
                # resolve 済み = SHA-256 照合済み。再計算しない。
                results = [
                    core.VerifyResult(img.partition, paths[img.partition],
                                      True, "SHA-256 一致")
                    for img in manifest.images
                    if img.partition in paths]
                self.verify_progress.emit((100, "", ""))
                self.verify_done.emit((problems, results))

            threading.Thread(target=work, daemon=True).start()

        def _set_pkg_text(self, text):
            # Long guidance (recovery button combo, HVCI error)
            # must not clip: a word-wrapped QLabel squeezed by
            # the layout overlaps / hides its own lines, so pin
            # the minimum height to the wrapped text height and
            # grow the window to fit it.
            self.pkg_label.setText(text)
            width = max(self.pkg_label.width(), 430)
            rect = self.pkg_label.fontMetrics().boundingRect(
                0, 0, width, 10000, Qt.TextWordWrap, text)
            need = max(30, rect.height() + 2)
            if need != self.pkg_label.minimumHeight():
                self.pkg_label.setMinimumHeight(need)
                hint = self.sizeHint().height()
                if hint > self.height():
                    self.resize(self.width(), min(hint, 920))

        def _on_verify_status(self, message):
            # 取り出しの進捗はログではなく画面に出す。並列の
            # system取得の％表示に上書きされないよう保持する。
            self._verify_status_text = str(message)
            self._set_pkg_text(self._verify_status_text)

        def _on_verify_progress(self, event):
            pct, partition, phase = event
            self.pkg_progress.setValue(pct)
            if getattr(self, "_verify_status_text", ""):
                # 状態表示を優先し、％は付けない（バーで分かる）。
                # 「…61%」のような表示は意味が取れない。
                self._set_pkg_text(self._verify_status_text)
            elif partition:
                self._set_pkg_text(
                    f"確認しています… {pct}%（{partition}を{phase}中）")
            else:
                self._set_pkg_text(f"確認しています… {pct}%")

        def _on_verified(self, outcome):
            problems, results = outcome
            self._verify_status_text = ""
            self.verifying = False
            self.verify_btn.setEnabled(True)
            for w in (self.detect_btn, self.unlock_btn, self.plan_btn,
                      self.options_panel):
                w.setEnabled(True)
            self.pkg_progress.setVisible(False)
            for problem in problems:
                self.append_log(f"[verify] {problem}")
            self.verified = (len(results) == len(manifest.images)
                             and all(r.ok for r in results))
            for r in results:
                self.append_log(f"[verify] {r.partition}: {r.detail} ({r.path.name})")
            if self.verified:
                self._set_pkg_text("✓ ファイルを確認しました")
            elif problems:
                # 次に何をすればいいかを画面に出す。ログ送りにしない。
                self._set_pkg_text(
                    "✕ " + "\n✕ ".join(problems))
            else:
                self._set_pkg_text(
                    "✕ まだ揃っていません。もう一度「ファイルを確認"
                    "する」を押してください。")
            self.refresh_summary()

        def refresh_summary(self):
            if hasattr(self, "choice_label"):
                ui_theme.set_flag(
                    self.choice_label, "danger",
                    self.first_radio.isChecked()
                    or self.wipe_radio.isChecked())
                if self.first_radio.isChecked():
                    self.choice_label.setText(
                        "いまの選択：初回インストール（初期化あり・"
                        "データは全部消えます）")
                elif self.wipe_radio.isChecked():
                    self.choice_label.setText(
                        "いまの選択：アップデート（初期化あり・"
                        "データは全部消えます）")
                else:
                    self.choice_label.setText(
                        "いまの選択：アップデート（データ保持）")
            checks_ok = (self.backup_check.isChecked()
                         and self.understand_check.isChecked())
            running = self.thread is not None and self.thread.isRunning()
            self.install_btn.setEnabled(
                not running and self.device.model_ok and self.verified
                and checks_ok)
            done = (self.device.model_ok, self.verified, checks_ok)
            for (box, title), ok in zip(self.step_boxes, done):
                box.setTitle(title + ("  ✓" if ok else ""))
                ui_theme.set_flag(box, "done", bool(ok))
            # The next press pulses; no banner sentence.  While an
            # install runs, nothing pulses.
            if running or self.verifying:
                target = None
            elif not self.device.model_ok:
                # Auto-detection is searching; waiting for the
                # cable is not a press, so nothing pulses.
                target = None
            elif not self.verified:
                target = self.verify_btn
            elif not self.backup_check.isChecked():
                target = self.backup_check
            elif not self.understand_check.isChecked():
                target = self.understand_check
            else:
                target = self.install_btn
            self._set_pulse(target)

        # -- next-press pulse ----------------------------------------
        def _set_pulse(self, target):
            if target is self._pulse_target:
                return
            self._stop_pulse()
            if target is None:
                return
            effect = QGraphicsDropShadowEffect(target)
            effect.setOffset(0, 0)
            effect.setBlurRadius(6)
            effect.setColor(QColor(255, 150, 30, 110))
            target.setGraphicsEffect(effect)
            self._pulse_target = target
            self._pulse_effect = effect
            self._pulse_phase = 0.0
            self._pulse_timer.start()

        def _stop_pulse(self):
            self._pulse_timer.stop()
            if self._pulse_target is not None:
                self._pulse_target.setGraphicsEffect(None)
            self._pulse_target = None
            self._pulse_effect = None

        def _pulse_tick(self):
            if self._pulse_effect is None:
                self._pulse_timer.stop()
                return
            # Slow, soft glow (about 1.6s per breath) in bright
            # orange, a colour no button normally uses, so the
            # next press reads by colour; nothing flashing.
            self._pulse_phase += 0.04 * 2 * math.pi / 1.6
            k = 0.5 + 0.5 * math.sin(self._pulse_phase)
            self._pulse_effect.setBlurRadius(6 + 18 * k)
            self._pulse_effect.setColor(
                QColor(255, 140, 0, int(110 + 140 * k)))

        def apply_profile(self):
            # 初回/アップデート選択自体は常時有効。自動判定は
            # 初期選択を決めるだけで、選択肢を塞がない。
            self.first_radio.setEnabled(True)
            self.update_radio.setEnabled(True)
            first = self.first_radio.isChecked()
            transition = first != self._profile_was_first
            if first:
                if transition and self.keep_radio.isEnabled():
                    # Remember update's data choice only when actually
                    # switching into first; re-detection must never
                    # silently flip the user's data choice.
                    self._data_before_first = self.keep_radio.isChecked()
                self.wipe_radio.setChecked(True)
                self.bcb_check.setChecked(True)
                self.bcb_check.setEnabled(False)
                self.keep_radio.setEnabled(False)
            else:
                # BCB check stays locked ON in both profiles.
                self.bcb_check.setChecked(True)
                self.bcb_check.setEnabled(False)
                self.keep_radio.setEnabled(True)
                if transition:
                    if self._data_before_first:
                        self.keep_radio.setChecked(True)
                    else:
                        self.wipe_radio.setChecked(True)
                else:
                    # Same profile: record the user's current choice.
                    self._data_before_first = self.keep_radio.isChecked()
            self._profile_was_first = first
            self.refresh_summary()

        def options(self):
            first = self.first_radio.isChecked()
            return core.InstallOptions(
                wipe=first or self.wipe_radio.isChecked(),
                flash_vendor=True,
                flash_vbmeta=True,
                clear_bcb=self.bcb_check.isChecked(),
                profile="first" if self.first_radio.isChecked() else "update",
                root_magisk=(getattr(self, "root_check", None) is not None
                             and self.root_check.isChecked()),
            )

        def selected_apps(self):
            return [i for i, c in self.app_checks.items() if c.isChecked()]

        def steps(self):
            return full_plan(manifest, apps, base_dir, self.options(),
                             self.selected_apps(),
                             serial=self.device.serial, tools=self.tools)

        def show_plan(self):
            self.log_toggle.setChecked(True)
            if not self.tools:
                # Display only: never download for a plan preview.
                self.ensure_tools(fetch=False)
            self.append_log("---- 実行内容 ----", raw=True)
            self.append_log("\n".join(
                f"{i}. {step.title}"
                for i, step in enumerate(self.steps(), 1)), raw=True)

        def install(self):
            self.log_toggle.setChecked(True)
            previous_serial = self.device.serial

            def after_tools(ok):
                if not ok:
                    return
                adb, fastboot = self.tools["adb"], self.tools["fastboot"]

                def probe():
                    # Re-detect immediately before the real run,
                    # off the GUI thread: the stored device may be
                    # stale or swapped.
                    info = safe_detect_device(adb, fastboot)
                    self.manual_detected.emit(
                        (info, False, True,
                         lambda: self._install_checked(previous_serial)))

                threading.Thread(target=probe, daemon=True).start()

            self.ensure_tools_async(True, after_tools)

        def _install_checked(self, previous_serial):
            problems = []
            if not self.verified:
                problems.append("SHA-256照合が済んでいません")
            d = self.device
            self.append_log(
                f"[device] 実行直前に再確認: mode={d.mode} "
                f"serial={d.serial} model={d.model or '-'} "
                f"product={d.product or '-'} unlocked={d.unlocked}")
            if previous_serial and d.serial != previous_serial:
                problems.append(
                    f"端末が入れ替わっています (確認時: {previous_serial} "
                    f"/ 現在: {d.serial or '不明'})")
            if d.mode not in ("adb", "fastboot", "recovery"):
                problems.append(f"端末が接続されていません: {d.detail}")
            elif not d.model_ok:
                problems.append(
                    f"対象機種({core.SUPPORTED_MODEL})と確認できません")
            elif d.mode == "fastboot":
                problems += core.validate_device_for_flash(
                    d, previous_serial)
            # adb/recovery: unlocked is asserted by the plan's
            # getvar gate after automatic fastboot entry.
            problems += core.validate_install_choice(d, self.options())
            if not self.backup_check.isChecked():
                problems.append("バックアップ確認にチェックがありません")
            if not self.understand_check.isChecked():
                problems.append("最終確認にチェックがありません")
            if problems:
                QMessageBox.warning(self, "まだ実行できません",
                                    "\n".join("・" + p for p in problems))
                return
            answer = QMessageBox.question(
                self, "本当に書き込みますか",
                confirm_dialog_text(
                    first=self.first_radio.isChecked(),
                    wipe=self.wipe_radio.isChecked(),
                    root=self.options().root_magisk))
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                steps = self.steps()
            except ValueError as exc:
                QMessageBox.warning(self, "組み合わせガード", str(exc))
                return
            self.show_plan()
            self._show_running(steps)
            self.install_btn.setEnabled(False)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            self.retry_apps_btn.setVisible(False)
            self.retry_apps_btn.setEnabled(False)
            context = {"adb": self.tools["adb"],
                       "fastboot": self.tools["fastboot"],
                       "serial": self.device.serial,
                       "apps_by_id": {a.id: a for a in apps},
                       "apk_dir": self.apk_dir,
                       "manifest": manifest, "base_dir": base_dir,
                       "rom_cache_dir": core.default_rom_cache_dir(manifest)}
            core.start_journal(
                core.journal_path(state_dir=self.state_dir), manifest, self.options(),
                self.selected_apps(), serial=self.device.serial,
                total_steps=len(steps))
            context["journal_path"] = core.journal_path(state_dir=self.state_dir)
            context["log_path"] = core.log_path(state_dir=self.state_dir)
            self.worker = Worker(steps, context)
            self.thread = QThread()
            self.worker.moveToThread(self.thread)
            self.thread.started.connect(self.worker.run)
            self.worker.event.connect(self.on_event)
            self.worker.finished.connect(self.on_finished)
            self.thread.start()

        def retry_apps(self):
            if not self.failed_app_ids:
                return
            self.ensure_tools_async(
                True, lambda ok: ok and self._retry_apps_body())

        def _retry_apps_body(self):
            adb = self.tools["adb"]
            steps = core.app_prefetch_steps(apps, self.failed_app_ids,
                                            self.apk_dir)
            steps += core.app_install_steps(
                apps, self.failed_app_ids, self.apk_dir, adb=adb,
                serial=self.device.serial, include_boot_wait=True,
                include_fetch=False)
            self.append_log("---- アプリだけ再試行 ----", raw=True)
            self.append_log("\n".join(
                f"{i}. {step.title}"
                for i, step in enumerate(steps, 1)), raw=True)
            self._show_running(steps)
            self.install_btn.setEnabled(False)
            self.cancel_btn.setVisible(True)
            self.cancel_btn.setEnabled(True)
            context = {"adb": adb,
                       "fastboot": self.tools["fastboot"],
                       "serial": self.device.serial,
                       "apps_by_id": {a.id: a for a in apps},
                       "apk_dir": self.apk_dir,
                       "log_path": core.log_path(state_dir=self.state_dir)}
            self.worker = Worker(steps, context)
            self.thread = QThread()
            self.worker.moveToThread(self.thread)
            self.thread.started.connect(self.worker.run)
            self.worker.event.connect(self.on_event)
            self.worker.finished.connect(self.on_finished)
            self.thread.start()

        def export_log(self):
            path, _ = QFileDialog.getSaveFileName(
                self, "ログを保存", str(self.state_dir / core.LOG_NAME),
                "Log (*.log *.txt)")
            if not path:
                return
            Path(path).write_text(self.log.toPlainText(), encoding="utf-8")
            self.append_log(f"[log] 保存しました: {path}")

        def on_event(self, event):
            self.append_log(event.message)
            if event.kind == "step":
                # Step *starting*: do not show 100% during the last
                # (long) step.  on_finished sets the maximum.
                self.progress.setValue(event.step_index)

        def on_finished(self, ok):
            self.do_not_touch_label.setVisible(False)
            if ok:
                self.progress.setValue(self.progress.maximum())
            self.cancel_btn.setVisible(False)
            self.cancel_btn.setEnabled(False)
            if self.thread:
                self.thread.quit()
                self.thread.wait(3000)
            self._set_busy(False)
            self.refresh_summary()
            partial = []
            details = []
            if self.worker:
                partial = self.worker.context.get("partial_failures") or []
                details = self.worker.context.get("partial_details") or []
            if ok and partial:
                # Classify: a failed root step is not an app failure
                # and must not be reported (or retried) as one.
                app_ids = [d["app_id"] for d in details if d.get("app_id")]
                if not app_ids and not details:
                    app_ids = [a.id for a in apps
                               if any(a.name in t for t in partial)]
                self.failed_app_ids = app_ids
                self.retry_apps_btn.setVisible(bool(self.failed_app_ids))
                self.retry_apps_btn.setEnabled(bool(self.failed_app_ids))
                kinds = {d.get("kind") for d in details}
                if kinds == {"root_patch"}:
                    title = "OSは完了、root化だけ失敗"
                    tail = ("\nroot化だけ失敗しました。OSはそのまま"
                            "使えます。root化は後からやり直せます。")
                elif app_ids and kinds <= {"app_fetch", "app_prefetch",
                                           "cmd", None}:
                    title = "OSは完了、アプリ一部失敗"
                    tail = "\n「アプリだけ再試行」で後から入れ直せます。"
                else:
                    title = "OSは完了、一部失敗"
                    tail = "\n失敗した項目だけ後からやり直せます。"
                QMessageBox.information(
                    self, title,
                    "OSのインストールは完了しました。失敗した項目: "
                    + ", ".join(partial) + tail)
            elif not ok:
                QMessageBox.warning(
                    self, "途中で止まりました",
                    "インストールが最後まで終わりませんでした。\n"
                    + core.restore_guidance()
                    + "\n詳しくは実行ログを見てください。")
            else:
                self.done_banner.play()

        def cancel(self):
            if self.worker:
                self.worker.cancelled.set()
                self.cancel_btn.setEnabled(False)
                self.cancel_btn.setText("中止を受け付けました")
                self.append_log("[cancel] 現在のステップが終わったら中止します")

    # Leave a trace if the GUI dies: faulthandler for native
    # crashes, excepthook for Python ones.
    import faulthandler, traceback
    try:
        _state = core.default_state_dir()
        _state.mkdir(parents=True, exist_ok=True)
        _crash = open(_state / "installer-crash.log", "a", buffering=1)
    except OSError:
        import tempfile
        _crash = open(Path(tempfile.gettempdir()) / "mefes-installer-crash.log",
                      "a", buffering=1)
    faulthandler.enable(_crash)
    def _hook(exc, val, tb):
        traceback.print_exception(exc, val, tb, file=_crash)
        sys.__excepthook__(exc, val, tb)
    sys.excepthook = _hook
    app = QApplication(sys.argv)
    app.setApplicationName("Mefes Tools")
    ui_theme.apply(app)
    # Single instance: two windows would fight over cache, journal
    # and the device.  Smoke runs are exempt (headless checks).
    _instance_lock = None
    if "--smoke" not in sys.argv:
        _instance_lock = core.SingleInstanceLock()
        if not _instance_lock.acquire():
            QMessageBox.warning(
                None, "Mefes Toolsは起動中です",
                "Mefes Toolsが既に起動しています。"
                "そちらのウィンドウで続けてください。")
            return 0
    window = Window(auto_detect="--smoke" not in sys.argv)
    window._instance_lock = _instance_lock
    window.show()
    if "--smoke" in sys.argv:  # headless check: build UI, grab, quit
        from PySide6.QtCore import QTimer
        def _grab(name):
            app.processEvents()
            width = 936
            window.resize(width, window.sizeHint().height())
            app.processEvents()
            window.grab().save(str(HERE / name))
            target = window._pulse_target
            print("smoke ok", name, window.width(), window.height(),
                  "pulse:", target.text() if target else None)
        def _shot():
            if "--smoke-all" in sys.argv:
                # Every state, separate files. Device/file states are
                # simulated labels only; nothing touches a device.
                assert window._pulse_target is None
                _grab("installer-smoke-initial.png")
                window.device = core.DeviceInfo(
                    mode="adb", serial="S1", product="a05ba",
                    model="Mefes vanilla", mefes_version="1.5",
                    detail="Mefes 1.5")
                # Real detect() wording/length, so the smoke shot
                # proves the two lines do not overlap.
                window.device_label.setText(
                    "✓ 対象端末です（model=Mefes vanilla / "
                    "product=a05ba / Mefes 1.8）\n"
                    "Android起動中 / ブートローダー: 解除済み")
                window.refresh_summary()
                assert window._pulse_target is window.verify_btn
                _grab("installer-smoke-device.png")
                # Verifying state: percent + what is being fetched.
                window.verifying = True
                window.pkg_progress.setRange(0, 100)
                window._on_verify_progress((42, "system", "取得"))
                window.pkg_progress.setVisible(True)
                assert window.pkg_progress.value() == 42
                # recovery抽出の状態表示は％更新で消えない。
                # 案内文（最長）が画面に収まることもこの画で見る。
                window._on_verify_status(core.RECOVERY_GUIDE_JA)
                window._on_verify_progress((55, "system", "取得"))
                assert "工場出荷状態" in window.pkg_label.text(),                     window.pkg_label.text()
                window._on_verify_status("")
                _grab("installer-smoke-verifying.png")
                window.verifying = False
                window.pkg_progress.setVisible(False)
                window.verified = True
                window.pkg_label.setText("✓ ファイルを確認しました")
                window.refresh_summary()
                assert window._pulse_target is window.backup_check
                window.backup_check.setChecked(True)
                assert window._pulse_target is window.understand_check
                window.understand_check.setChecked(True)
                assert window._pulse_target is window.install_btn
                _grab("installer-smoke-ready.png")
                window.show_plan()
                _grab("installer-smoke-plan.png")
                # Running state: warning + percent + flowing log.
                window._show_running([object(), object()])
                assert window.do_not_touch_label.isVisible()
                assert window.progress.format() == "%p%"
                for i in range(40):
                    window.append_log(f"[{i + 1}/40] 進捗")
                bar = window.log.verticalScrollBar()
                assert bar.value() == bar.maximum(), "log must auto-scroll"
                _grab("installer-smoke-running.png")
                window.do_not_touch_label.setVisible(False)
                window._set_busy(False)
                window.progress.setVisible(False)
                window.log_toggle.setChecked(False)
                window.verified = False
                window.device = core.DeviceInfo(
                    mode="adb", serial="S1", product="a05ba",
                    model="Mefes vanilla", mefes_version="1.5",
                    detail="Mefes 1.5")
                window.pkg_label.setText(
                    "✕ ファイルが一致しません。ファイルを入れ直して、"
                    "もう一度確認してください。詳しくは実行ログへ。")
                window.refresh_summary()
                assert window._pulse_target is window.verify_btn
                _grab("installer-smoke-error.png")
                _shot_options()
                return
            # recovery抽出の状態表示は％更新で消えない。
            window._on_verify_status("recoveryに飛ばします…")
            window._on_verify_progress((55, "system", "取得"))
            assert "recoveryに飛ばします" in window.pkg_label.text(),                 window.pkg_label.text()
            window._on_verify_status("")
            window.pkg_label.setText("まだ確認していません。")
            name = ("installer-smoke-options.png"
                    if "--smoke-options" in sys.argv
                    else "installer-smoke-initial.png")
            if "--smoke-unlock" in sys.argv:
                _shot_unlock()
            _grab(name)
            app.quit()
        def _shot_unlock():
            # Locked device: warnings page only; polling is stubbed
            # so the smoke run never touches a real device.
            wiz = UnlockWizard(
                window,
                core.DeviceInfo(mode="adb", serial="S1",
                                product="a05ba", unlocked=False),
                {}, print)
            wiz._poll = lambda: None
            wiz.show()
            wiz.grab().save(str(HERE / "installer-smoke-unlock.png"))
            print("smoke unlock ok", wiz.width(), wiz.height(),
                  wiz.title_label.text())
            wiz.close()
            # Already unlocked: done screen straight away, no ack
            # checkbox, nothing to run.
            wiz = UnlockWizard(
                window,
                core.DeviceInfo(mode="adb", serial="S1",
                                product="a05ba", unlocked=True),
                {}, print)
            wiz.show()
            assert wiz.index == 0
            assert [st.id for st in wiz.steps] == ["done"]
            assert all(st.action is None for st in wiz.steps)
            assert not wiz.ack_check.isVisible()
            assert wiz.primary_btn.text() == "閉じる"
            wiz.grab().save(
                str(HERE / "installer-smoke-unlock-already.png"))
            print("smoke unlock-already ok", wiz.title_label.text())
            wiz.close()

        def _shot_radio():
            # 初回 and データ are separate groups: switching one
            # must not clear the other, and coming back to
            # アップデート restores データを残す.
            window.first_radio.setChecked(True)
            app.processEvents()
            assert window.first_radio.isChecked()
            assert not window.update_radio.isChecked()
            assert window.wipe_radio.isChecked()
            assert not window.keep_radio.isEnabled()
            window.update_radio.setChecked(True)
            app.processEvents()
            assert window.update_radio.isChecked()
            assert not window.first_radio.isChecked()
            assert window.keep_radio.isChecked()
            assert not window.wipe_radio.isChecked()
            assert window.keep_radio.isEnabled()
            window.wipe_radio.setChecked(True)
            app.processEvents()
            assert window.update_radio.isChecked()
            assert window.wipe_radio.isChecked()
            window.keep_radio.setChecked(True)
            app.processEvents()
            print("smoke radio ok")

        def _shot_options():
            _grab("installer-smoke-options.png")
            _shot_radio()
            _shot_unlock()
            app.quit()
        QTimer.singleShot(900, _shot)
    return app.exec()


def cli_extract_device_images(args) -> int:
    """vendor/vbmeta are not redistributed; take them from the device."""
    manifest, _apps = load_all(Path(args.manifest))
    adb = core.find_tool("adb", HERE) or "adb"
    info = core.detect_device(adb, core.find_tool("fastboot", HERE))
    if info.mode not in ("adb", "recovery") or not info.model_ok:
        print(f"対象端末がadbで見えません: {info.detail}")
        return 1
    cache = core.default_rom_cache_dir(manifest)
    rc = 0
    for img in manifest.images:
        if img.source != "device":
            continue
        try:
            path = core.extract_device_image(
                adb, img, cache, serial=info.serial)
            digest = core.sha256_file(path)
            state = ("そのまま使えます" if digest == img.sha256
                     else "素のイメージです (パッチ適用前)")
            print(f"{img.partition}: {path} sha256={digest} {state}")
        except ValueError as exc:
            print(str(exc))
            rc = 1
    return rc


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Mefes Tools")
    parser.add_argument("--manifest", default=str(HERE / "manifest.json"))
    parser.add_argument("--plan", action="store_true", help="print plan and exit")
    parser.add_argument("--wipe", action="store_true", help="with --plan: wipe plan")
    parser.add_argument("--profile", choices=("update", "first"),
                        default="update", help="with --plan: install profile")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="headless GUI check")
    parser.add_argument("--smoke-unlock", action="store_true", help="with --smoke: unlock wizard screens")
    parser.add_argument("--smoke-options", action="store_true", help="with --smoke: options panel (always shown)")
    parser.add_argument("--smoke-all", action="store_true", help="with --smoke: grab every GUI state")
    parser.add_argument("--install-drivers", action="store_true",
                        help="Windows: elevated USB driver step")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --install-drivers: print plan only")
    parser.add_argument("--extract-device-images", action="store_true",
                        help="extract vendor/vbmeta from your own device "
                             "(adb root required) into the ROM cache")
    args = parser.parse_args()
    if args.install_drivers:
        return cli_install_drivers(args)
    if args.selftest:
        return cli_selftest(args)
    if args.plan:
        return cli_plan(args)
    if args.extract_device_images:
        return cli_extract_device_images(args)
    return run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
