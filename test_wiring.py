"""Wiring tests: core/GUI <-> drivers connection points.

No device, no network, no admin, no real driver install.  Everything
that would fetch, elevate, or execute is injected as a mock.
"""
import argparse
import base64
import tempfile
import subprocess
import unittest
from pathlib import Path

import installer_core as core
import mefes_installer as gui
from drivers import linux_udev, platform_support, windows_drivers

HERE = Path(__file__).resolve().parent


class BaseDirTest(unittest.TestCase):
    def test_here_is_installer_base_dir(self):
        self.assertEqual(gui.HERE, platform_support.installer_base_dir())
        self.assertTrue((gui.HERE / "manifest.json").is_file())

    def test_frozen_base_dir_is_executable_dir(self):
        # onedir: manifest sits next to the exe, not in _internal/.
        import sys
        self.assertEqual(
            platform_support.installer_base_dir(frozen=True),
            Path(sys.executable).resolve().parent)


class ResolveToolsTest(unittest.TestCase):
    def test_dry_run_never_fetches(self):
        def boom(*a, **k):
            raise AssertionError("fetch on dry-run")
        tools = gui.resolve_tools(
            HERE, fetch=False, os_name="linux", ensure=boom,
            find=lambda os_name, base, cache: {"adb": None,
                                               "fastboot": None})
        self.assertEqual(tools, {"adb": "adb", "fastboot": "fastboot"})

    def test_fetch_failure_raises_with_reason(self):
        def fail(os_name, base, progress=None):
            raise OSError("network unreachable")
        with self.assertRaises(gui.ToolSetupError) as ctx:
            gui.resolve_tools(HERE, fetch=True, os_name="linux",
                              ensure=fail)
        self.assertIn("network unreachable", str(ctx.exception))
        self.assertIn("ネットワーク", str(ctx.exception))

    def test_fetch_success_returns_str_paths(self):
        logs = []
        tools = gui.resolve_tools(
            HERE, fetch=True, os_name="windows", log=logs.append,
            ensure=lambda os_name, base, progress=None: {
                "adb": Path("C:/cache/adb.exe"),
                "fastboot": Path("C:/cache/fastboot.exe")})
        self.assertTrue(tools["adb"].endswith("adb.exe"))
        self.assertTrue(any("[tools]" in m for m in logs))

    def test_unsupported_os_stops(self):
        with self.assertRaises(gui.ToolSetupError):
            gui.resolve_tools(HERE, fetch=True, os_name="unsupported")

    def test_full_plan_uses_resolved_tools(self):
        manifest, apps = gui.load_all(HERE / "manifest.json")
        steps = gui.full_plan(
            manifest, apps, HERE, core.InstallOptions(wipe=True),
            core.default_selected_apps(apps),
            tools={"adb": "/cache/adb", "fastboot": "/cache/fastboot"})
        text = core.plan_text(steps)
        self.assertIn("/cache/fastboot", text)
        self.assertIn("/cache/adb", text)


class WindowsOfferTest(unittest.TestCase):
    def test_declined_confirm_does_nothing(self):
        calls = []
        ok = gui.offer_windows_drivers(
            confirm=lambda: False, log=calls.append,
            fetch=lambda cache: calls.append("fetch"),
            relaunch=lambda argv: calls.append("relaunch"))
        self.assertFalse(ok)
        self.assertNotIn("fetch", calls)

    def test_fetch_then_relaunch_elevated(self):
        order = []
        ok = gui.offer_windows_drivers(
            confirm=lambda: True, log=lambda m: None,
            fetch=lambda cache: order.append("fetch"),
            relaunch=lambda argv: order.append(tuple(argv)) or True,
            cache_dir=Path("/tmp/cache"))
        self.assertTrue(ok)
        self.assertEqual(order, ["fetch", ("--install-drivers",)])

    def test_hvci_on_warns_before_confirm_and_still_offers(self):
        events = []
        ok = gui.offer_windows_drivers(
            confirm=lambda: events.append("confirm") or True,
            log=lambda m: events.append("log:" + m),
            fetch=lambda cache: events.append("fetch"),
            relaunch=lambda argv: events.append("relaunch") or True,
            cache_dir=Path("/tmp/cache"), hvci_check=lambda: True)
        self.assertTrue(ok)
        guidance = next(i for i, e in enumerate(events)
                        if "メモリ整合性" in e)
        self.assertLess(guidance, events.index("confirm"))
        self.assertLess(guidance, events.index("fetch"))
        self.assertIn("必ずオンに戻し", events[guidance])

    def test_hvci_off_or_unknown_no_warning(self):
        for value in (False, None):
            logs = []
            ok = gui.offer_windows_drivers(
                confirm=lambda: True, log=logs.append,
                fetch=lambda cache: None,
                relaunch=lambda argv: True,
                cache_dir=Path("/tmp/cache"),
                hvci_check=lambda v=value: v)
            self.assertTrue(ok)
            self.assertFalse(any("メモリ整合性" in m for m in logs))

    def test_uac_declined_shows_manual_fallback(self):
        logs = []
        ok = gui.offer_windows_drivers(
            confirm=lambda: True, log=logs.append,
            fetch=lambda cache: None, relaunch=lambda argv: False,
            cache_dir=Path("/tmp/cache"))
        self.assertFalse(ok)
        self.assertTrue(any("デバイスマネージャー" in m for m in logs))


class VerifyDriverInstallTest(unittest.TestCase):
    """run_windows_driver_install: the verify-time auto install."""

    def test_hvci_on_raises_guidance_without_installing(self):
        logs, offers = [], []
        with self.assertRaises(ValueError) as ctx:
            gui.run_windows_driver_install(
                log=logs.append,
                offer=lambda: offers.append(True) or True,
                hvci_check=lambda: True)
        self.assertEqual(offers, [])
        self.assertIn("メモリ整合性", str(ctx.exception))
        self.assertIn("必ずオンに戻し", str(ctx.exception))
        self.assertIn("ファイルを確認する", str(ctx.exception))
        self.assertTrue(any("メモリ整合性" in m for m in logs))

    def test_binds_after_install(self):
        ports = iter([[], ["COM3"]])
        ok = gui.run_windows_driver_install(
            log=lambda m: None, offer=lambda: True,
            hvci_check=lambda: False,
            find_ports=lambda: next(ports),
            without_driver=lambda: True,
            wait=lambda: None)
        self.assertTrue(ok)

    def test_never_binds_returns_false(self):
        waits = []
        ok = gui.run_windows_driver_install(
            log=lambda m: None, offer=lambda: True,
            hvci_check=lambda: None,
            find_ports=lambda: [],
            without_driver=lambda: True,
            wait=lambda: waits.append(True))
        self.assertFalse(ok)
        self.assertEqual(len(waits), 60)

    def test_offer_declined_returns_false(self):
        ok = gui.run_windows_driver_install(
            log=lambda m: None, offer=lambda: False,
            hvci_check=lambda: False)
        self.assertFalse(ok)


class LinuxUdevOfferTest(unittest.TestCase):
    def status(self, ok):
        return linux_udev.LinuxUsbStatus(
            rules_installed=ok, rules_current=ok, in_plugdev=ok,
            plugdev_exists=True, needs_relogin=not ok)

    def test_ok_status_no_offer(self):
        ok = gui.offer_linux_udev(
            confirm=lambda: (_ for _ in ()).throw(
                AssertionError("confirm when ok")),
            log=lambda m: None, status=self.status(True))
        self.assertFalse(ok)

    def test_install_offer_runs_and_reports(self):
        logs = []
        ok = gui.offer_linux_udev(
            confirm=lambda: True, log=logs.append,
            status=self.status(False),
            install=lambda user: [f"installed for {user}"],
            username="exampleuser")
        self.assertTrue(ok)
        self.assertTrue(any("exampleuser" in m for m in logs))

    def test_declined_offer(self):
        ok = gui.offer_linux_udev(
            confirm=lambda: False, log=lambda m: None,
            status=self.status(False),
            install=lambda user: (_ for _ in ()).throw(
                AssertionError("install when declined")))
        self.assertFalse(ok)


class InstallDriversCliTest(unittest.TestCase):
    def args(self, dry_run=False):
        return argparse.Namespace(dry_run=dry_run)

    def test_dry_run_prints_plan_installs_nothing(self):
        out = []
        rc = gui.cli_install_drivers(
            self.args(dry_run=True), os_name="linux",
            runner=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("runner on dry-run")),
            out=out.append, cache_dir=Path("/tmp/cache"))
        self.assertEqual(rc, 0)
        text = "\n".join(out)
        self.assertIn("dry-run", text)
        self.assertIn("pnputil", text)
        self.assertIn("0E8D:201C", text)

    def test_non_windows_without_dry_run_refused(self):
        rc = gui.cli_install_drivers(self.args(), os_name="linux",
                                     out=lambda m: None)
        self.assertEqual(rc, 2)

    def test_unelevated_relaunches_only_driver_step(self):
        seen = []
        rc = gui.cli_install_drivers(
            self.args(), os_name="windows", is_admin=lambda: False,
            relaunch=lambda argv: seen.append(argv) or True,
            out=lambda m: None, cache_dir=Path("/tmp/cache"))
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["--install-drivers"]])

    def test_admin_runs_plan_with_force_bind(self):
        ran = []

        def runner(argv, **kw):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        binds = []
        rc = gui.cli_install_drivers(
            self.args(), os_name="windows", is_admin=lambda: True,
            fetch=lambda cache: None, runner=runner,
            force_bind=lambda hid, inf: binds.append((hid, str(inf)))
            or (True, 0),
            out=lambda m: None, cache_dir=Path("/tmp/cache"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(ran), 3)  # pnputil x2 + rescan
        self.assertEqual(binds[0][0], r"USB\VID_0E8D&PID_201C")
        self.assertTrue(binds[0][1].endswith("android_winusb.inf"))

    def test_hvci_on_warns_before_installing(self):
        out = []
        rc = gui.cli_install_drivers(
            self.args(), os_name="windows", is_admin=lambda: True,
            fetch=lambda cache: None,
            runner=lambda argv, **kw:
                subprocess.CompletedProcess(argv, 0, "", ""),
            force_bind=lambda hid, inf: (True, 0),
            out=out.append, cache_dir=Path("/tmp/cache"),
            hvci_check=lambda: True)
        self.assertEqual(rc, 0)
        guidance = next(i for i, m in enumerate(out)
                        if "メモリ整合性" in m)
        first_step = next(i for i, m in enumerate(out)
                          if m.startswith("- "))
        self.assertLess(guidance, first_step)

    def test_failure_shows_hvci_possibility(self):
        # Even when detection said off/unknown (e.g. toggled off
        # but not yet rebooted), a failed bind must name HVCI as
        # a possible cause, not end at "could not install".
        out = []
        rc = gui.cli_install_drivers(
            self.args(), os_name="windows", is_admin=lambda: True,
            fetch=lambda cache: None,
            runner=lambda argv, **kw:
                subprocess.CompletedProcess(argv, 0, "", ""),
            force_bind=lambda hid, inf: (False, 0xE000020B),
            out=out.append, cache_dir=Path("/tmp/cache"),
            hvci_check=lambda: False)
        self.assertEqual(rc, 1)
        text = "\n".join(out)
        self.assertIn("メモリ整合性（HVCI）が原因の可能性", text)
        self.assertIn("必ずオンに戻し", text)
        self.assertIn("デバイスマネージャー", text)

    def test_force_bind_failure_shows_manual_fallback(self):
        out = []
        rc = gui.cli_install_drivers(
            self.args(), os_name="windows", is_admin=lambda: True,
            fetch=lambda cache: None,
            runner=lambda argv, **kw:
                subprocess.CompletedProcess(argv, 0, "", ""),
            force_bind=lambda hid, inf: (False, 0xE000020B),
            out=out.append, cache_dir=Path("/tmp/cache"))
        self.assertEqual(rc, 1)
        self.assertTrue(any("デバイスマネージャー" in m for m in out))


class SafeDetectTest(unittest.TestCase):
    def test_detect_exception_becomes_plain_message(self):
        def boom(adb, fastboot):
            raise RuntimeError("adb server exploded")
        info = gui.safe_detect_device("adb", "fastboot", detect=boom)
        self.assertEqual(info.mode, "none")
        self.assertIn("確認できませんでした", info.detail)
        self.assertIn("adb server exploded", info.detail)

    def test_core_detect_runner_failure_is_not_found(self):
        def boom(cmd):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        info = core.detect_device("adb", "fastboot", runner=boom)
        self.assertEqual(info.mode, "none")

    def test_core_detect_none_output_is_not_found(self):
        info = core.detect_device(
            "adb", "fastboot",
            runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, None, None))
        self.assertEqual(info.mode, "none")


if __name__ == "__main__":
    unittest.main()


class GuiWordingTest(unittest.TestCase):
    """The GUI has no お試しモード and no 次にやること banner."""

    def test_no_dry_run_ui_or_stale_wording(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        for stale in ("お試しモード", "お試し実行", "次にやること",
                      "ふだんは触らなくてOK", "ふだんはこのまま",
                      "dryrun_check"):
            self.assertNotIn(stale, src)
        # Safety confirmations stay.
        self.assertIn("大事なデータはバックアップ済み", src)
        self.assertIn("本当に書き込みますか", src)

    def test_next_press_pulses_instead_of_banner(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        # No guidance banner sentences; the target widget glows.
        for stale in ("next_label", "まず「端末を探す」を押して",
                      "次に「ファイルを確認する」を押して",
                      "あとは確認の2つにチェック"):
            self.assertNotIn(stale, src)
        self.assertIn("QGraphicsDropShadowEffect", src)
        self.assertNotIn("target = self.detect_btn", src)
        self.assertIn("target = self.verify_btn", src)
        self.assertIn("target = self.install_btn", src)
        # Glow colour differs from the blue buttons (orange).
        self.assertIn("QColor(255, 140, 0", src)

    def test_radios_are_two_groups(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        self.assertIn("self.profile_group = QButtonGroup(self)", src)
        self.assertIn("self.data_group = QButtonGroup(self)", src)


class LogFlowTest(unittest.TestCase):
    """Do-not-touch warning, auto-flowing trimmed GUI log."""

    def test_warning_text(self):
        self.assertEqual(
            gui.DO_NOT_TOUCH_TEXT,
            "100%になるまで、チャレンジタッチには触らないでください。")
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        self.assertIn("self.do_not_touch_label", src)
        self.assertIn('self.progress.setFormat("%p%")', src)

    def test_confirm_dialog_is_short(self):
        self.assertEqual(
            gui.confirm_dialog_text(first=True, wipe=True, root=True),
            "初回インストールです。データは全部消えます。\n"
            "root化します。セキュリティは下がります。\n"
            "100%になるまで、チャレンジタッチには触らないでください。\n"
            "続けますか？")
        self.assertEqual(
            gui.confirm_dialog_text(first=False, wipe=False, root=False),
            "アップデートです。データは残ります。\n"
            "100%になるまで、チャレンジタッチには触らないでください。\n"
            "続けますか？")

    def test_display_log_drops_redundant_lines(self):
        text = "\n".join([
            "[3/18] systemを書き込む",
            "  $ fastboot flash system system.img",
            "Sending 'system' (1048576 KB) OKAY [ 1.0s]",
            "Writing 'system' OKAY [ 2.0s]",
            "Finished. Total time: 3.0s",
            "  起動待ち中… 30秒 (初回起動は数分かかります)",
            "  起動を待つ。",
            "  product: a05ba",
            "  https://example.invalid/app.apk → /cache/app.apk",
            "[device] ✓ 対象端末です",
            "[verify] system: SHA-256 一致 (system.img)",
            "  Findroid: /cache/Findroid.apk (SHA-256照合済み)",
            "  起動完了を確認しました",
            "完了しました",
        ])
        self.assertEqual(gui.display_log_lines(text), [
            "[3/18] systemを書き込む",
            "  起動完了を確認しました",
            "完了しました",
        ])

    def test_display_log_keeps_failures(self):
        text = ("[device] 検出失敗: boom\n"
                "  Findroid の取得に失敗: network\n"
                "ステップ12で失敗しました")
        self.assertEqual(len(gui.display_log_lines(text)), 3)

    def test_log_auto_scrolls(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        self.assertIn("def _scroll_log_to_bottom(self):", src)
        self.assertIn("bar.setValue(bar.maximum())", src)
        self.assertIn("self._scroll_log_to_bottom()", src)


class AutoDetectTest(unittest.TestCase):
    """Device search is automatic; button is manual retry only."""

    def test_auto_detect_wiring(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        self.assertIn("QTimer.singleShot(300, self._start_auto_detect)", src)
        self.assertIn("self._detect_timer.setInterval(2000)", src)
        self.assertIn("self._detect_timer.timeout.connect(", src)
        self.assertIn('QPushButton("もう一度探す")', src)
        self.assertNotIn('QPushButton("端末を探す")', src)
        self.assertIn("端末を探しています", src)
        # Driver offer stays manual-only; polling never pops it.
        self.assertIn("if manual and d.mode", src)
        # Smoke runs never auto-detect a real device.
        self.assertIn('Window(auto_detect="--smoke" not in sys.argv)', src)


class HiddenProcessTest(unittest.TestCase):
    """Windows: child consoles must not flash black windows."""

    def test_no_window_kwargs(self):
        import hidden_process
        self.assertEqual(hidden_process.no_window_kwargs("nt"),
                         {"creationflags": 0x08000000})
        self.assertEqual(hidden_process.no_window_kwargs("posix"), {})

    def test_run_and_popen_pass_create_no_window_on_windows(self):
        from unittest import mock
        import hidden_process
        with mock.patch.object(hidden_process.os, "name", "nt"), \
                mock.patch.object(hidden_process.subprocess, "run") as run, \
                mock.patch.object(hidden_process.subprocess, "Popen") as popen:
            hidden_process.run(["adb", "devices"], capture_output=True)
            hidden_process.popen(["fastboot", "devices"])
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
        self.assertEqual(popen.call_args.kwargs["creationflags"], 0x08000000)

    def test_no_direct_subprocess_in_runtime_code(self):
        # Every runtime child goes through hidden_process; a direct
        # subprocess.run/Popen would flash a console on Windows.
        for name in ("installer_core.py", "mefes_installer.py",
                     "drivers/windows_drivers.py", "drivers/artifacts.py",
                     "drivers/linux_udev.py"):
            src = (HERE / name).read_text(encoding="utf-8")
            self.assertNotIn("subprocess.run(", src, name)
            self.assertNotIn("subprocess.Popen(", src, name)


class DeviceImageExtractTest(unittest.TestCase):
    """Public package: vendor/vbmeta auto-extract from the device."""

    def _img(self, data):
        import hashlib
        return core.ImageEntry(
            partition="vbmeta", file="images/vbmeta.img",
            sha256=hashlib.sha256(data).hexdigest(), size=len(data),
            source="device")

    def test_extract_falls_back_to_magisk_su(self):
        import io
        data = b"V" * 4096
        calls = []

        class Proc:
            def __init__(self, out, rc):
                self.stdout = io.BytesIO(out)
                self.stderr = io.BytesIO(b"")
                self._rc = rc

            def wait(self):
                return self._rc

            @property
            def returncode(self):
                return self._rc

            def communicate(self, timeout=None):
                return self.stdout.read(), self.stderr.read()

            def kill(self):
                pass

        def fake_popen(cmd, **kw):
            calls.append(cmd[-1])
            if cmd[-1].startswith("su -c"):
                return Proc(base64.b64encode(data), 0)
            return Proc(b"", 1)  # plain shell: permission denied

        with tempfile.TemporaryDirectory() as td:
            import tempfile as _t  # noqa
            path = core.extract_device_image(
                "adb", self._img(data), Path(td), serial="S1",
                popen=fake_popen)
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(len(calls), 3)
        self.assertIn("su -c", calls[2])

    def test_ensure_extracts_when_missing_then_resolves(self):
        import hashlib
        import io
        data = b"B" * 2048
        img = self._img(data)
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba",
                                 [img])

        class Proc:
            stdout = io.BytesIO(base64.b64encode(data))
            stderr = io.BytesIO(b"")

            def wait(self):
                return 0

            returncode = 0

            def communicate(self, timeout=None):
                return self.stdout.read(), self.stderr.read()

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            path = core.ensure_device_image(
                manifest, img, base, cache, adb="adb", serial="S1",
                popen=lambda cmd, **kw: Proc())
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(core.sha256_file(path),
                             hashlib.sha256(data).hexdigest())

    def test_ensure_without_device_says_next_action(self):
        img = self._img(b"x" * 16)
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba",
                                 [img])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError) as ctx:
                core.ensure_device_image(manifest, img, Path(td),
                                         Path(td) / "c")
        self.assertIn("ファイルを確認する", str(ctx.exception))


class RecoveryExtractFlowTest(unittest.TestCase):
    """Stock first install: verify auto-reboots to recovery, extracts,
    clears a dirty BCB (para head 2 KiB only), returns to Android."""

    def _imgs(self):
        import hashlib
        out = []
        for part, byte in (("vendor", b"V"), ("vbmeta", b"B")):
            data = byte * 4096
            out.append(core.ImageEntry(
                partition=part, file=f"images/{part}.img",
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data), source="device"))
        return out

    def _harness(self, su_ok=False):
        import io
        state = {"mode": "device", "bcb_dirty": True}
        cmds = []

        class R:
            def __init__(self, stdout="", rc=0):
                self.stdout, self.stderr, self.returncode = stdout, "", rc

        def runner(cmd, timeout=15):
            cmds.append(cmd)
            if cmd[1:] == ["devices"]:
                return R(f"List of devices attached\nS1\t{state['mode']}\n")
            if cmd[-2:] == ["reboot", "recovery"]:
                state["mode"] = "recovery"
                return R()
            if cmd[-1] == "reboot":
                state["mode"] = "device"
                return R()
            if "sys.boot_completed" in cmd:
                return R("1\n")
            if "exec-out" in cmd:  # para head read
                head = bytearray(129 * 1024)
                if state["bcb_dirty"]:
                    head[:13] = b"boot-recovery"
                head[0x20000:0x20006] = b"ENV_v1"
                return R(base64.b64encode(bytes(head)))
            if "shell" in cmd and any("of=/dev/block" in c for c in cmd):
                state["bcb_dirty"] = False
                return R()
            return R()

        class Proc:
            def __init__(self, out, rc=0):
                self.stdout = io.BytesIO(out)
                self.stderr = io.BytesIO(b"")
                self._rc = rc

            def wait(self):
                return self._rc

            @property
            def returncode(self):
                return self._rc

            def communicate(self, timeout=None):
                return self.stdout.read(), self.stderr.read()

            def kill(self):
                pass

        def popen(cmd, **kw):
            shell = cmd[-1]
            if shell.startswith("su -c"):
                if not su_ok:
                    return Proc(b"", 1)
                part = "vendor" if "by-name/vendor" in shell else "vbmeta"
                return Proc(base64.b64encode(
                    (b"V" if part == "vendor" else b"B") * 4096))
            part = "vendor" if "by-name/vendor" in shell else "vbmeta"
            return Proc(base64.b64encode(
                (b"V" if part == "vendor" else b"B") * 4096))

        return state, cmds, runner, popen

    def test_stock_goes_recovery_extracts_and_returns(self):
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb", serial="S1",
                device_mode="adb", mefes_version="",
                status=statuses.append, popen=popen, runner=runner,
                sleep=lambda s: None)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        flat = [" ".join(c) for c in cmds]
        self.assertTrue(any(c.endswith("reboot recovery") for c in flat))
        self.assertTrue(any(c.endswith(" reboot") for c in flat))
        self.assertFalse(any("erase" in c for c in flat))
        self.assertTrue(any("bs=2048" in c and "count=1" in c
                            for c in flat))  # BCB head only
        self.assertFalse(state["bcb_dirty"])
        self.assertIn("recoveryに飛ばします…", statuses)
        self.assertTrue(any("通常起動へ戻" in s for s in statuses))

    def test_mefes_su_first_no_reboot(self):
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness(su_ok=True)
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb", serial="S1",
                device_mode="adb", mefes_version="3.3",
                popen=popen, runner=runner, sleep=lambda s: None)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        self.assertFalse(any("reboot" in " ".join(c) for c in cmds))

    def test_adb_visible_reboots_recovery_no_preloader_no_su(self):
        # adb already authorized (stock): reboot straight into
        # recovery.  No button combo, no auto power-off, no
        # preloader/VCOM path, no su.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness(su_ok=True)
        sent = []
        su_calls = []

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["/dev/ttyACM0"]

            @staticmethod
            def send_fastboot(port):
                sent.append(port)
                return True

        def popen2(cmd, **kw):
            if cmd[-1].startswith("su -c"):
                su_calls.append(cmd)
            return popen(cmd, **kw)

        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb", serial="S1",
                fastboot="fastboot", device_mode="adb",
                mefes_version="", status=statuses.append,
                popen=popen2, runner=runner, sleep=lambda s: None,
                bootseq_mod=FakeBootseq)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        flat = [" ".join(c) for c in cmds]
        self.assertTrue(any(c.endswith("reboot recovery") for c in flat))
        self.assertFalse(any(c.endswith("reboot -p") for c in flat))
        self.assertFalse(any(c.startswith("fastboot") for c in flat))
        self.assertFalse(sent)
        self.assertFalse(su_calls)
        self.assertIn("recoveryに飛ばします…", statuses)
        self.assertNotIn(core.RECOVERY_GUIDE_JA, statuses)
        self.assertFalse(any("電源を切ります" in x for x in statuses))

    def test_mefes_su_failure_reboots_recovery_not_poweroff(self):
        # Mefes su denied: fall through to adb reboot recovery,
        # still not the power-off preloader path.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness(su_ok=False)
        sent = []

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["/dev/ttyACM0"]

            @staticmethod
            def send_fastboot(port):
                sent.append(port)
                return True

        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb", serial="S1",
                fastboot="fastboot", device_mode="adb",
                mefes_version="3.3", popen=popen, runner=runner,
                sleep=lambda s: None, bootseq_mod=FakeBootseq)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        flat = [" ".join(c) for c in cmds]
        self.assertTrue(any(c.endswith("reboot recovery") for c in flat))
        self.assertFalse(any(c.endswith("reboot -p") for c in flat))
        self.assertFalse(sent)

    def test_fallback_replug_prompt_only_after_wait(self):
        # Manual recovery never appears -> preloader fallback.
        # If fastboot does not appear there either, only then ask
        # for a replug (after the 45 s grace period).
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness(su_ok=True)
        state["mode"] = "unauthorized"
        fb_state = {"in_fastboot": False, "sends": 0}

        class R:
            def __init__(self, stdout="", rc=0):
                self.stdout, self.stderr, self.returncode = stdout, "", rc

        def runner2(cmd, timeout=15):
            if cmd[0] == "fastboot":
                cmds.append(cmd)
                if cmd[1:] == ["devices"]:
                    return R("S1\tfastboot\n" if fb_state["in_fastboot"]
                             else "")
                if cmd[-2:] == ["oem", "reboot-recovery"]:
                    state["mode"] = "recovery"
                return R()
            return runner(cmd)

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["/dev/ttyACM0"]

            @staticmethod
            def send_fastboot(port):
                fb_state["sends"] += 1
                # ~0.2 s per loop: fastboot only after >45 s.
                if fb_state["sends"] > 260:
                    fb_state["in_fastboot"] = True
                return True

        statuses = []
        clock = [0.0]
        real_monotonic = core.time.monotonic
        core.time.monotonic = lambda: clock[0]
        try:
          with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb",
                fastboot="fastboot", device_mode="none",
                status=statuses.append,
                popen=popen, runner=runner2,
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                bootseq_mod=FakeBootseq, recovery_wait=4)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        finally:
            core.time.monotonic = real_monotonic
        fallback = ("recoveryが見えませんでした。別の方法で試します。"
                    "端末の電源を切って、USBをつないでください…")
        replug = "電池の画面のままなら、USBを抜き差ししてください…"
        self.assertEqual(statuses[0], core.RECOVERY_GUIDE_JA)
        self.assertLess(statuses.index(core.RECOVERY_GUIDE_JA),
                        statuses.index(fallback))
        self.assertLess(statuses.index(fallback),
                        statuses.index(replug))
        self.assertLess(statuses.index(replug),
                        statuses.index("recoveryに飛ばします…"))
        self.assertEqual(statuses.count(replug), 1)

    def test_manual_recovery_guide_then_extracts(self):
        # Stock, no USB debugging: home+power guide on screen,
        # poll adb devices until state=recovery, extract there,
        # clear BCB, reboot back.  No preloader, no driver, no
        # HVCI text anywhere on this path.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "unauthorized"
        polls = [0]
        sent = []
        install_calls = []

        def runner2(cmd, timeout=15):
            if cmd[1:] == ["devices"]:
                polls[0] += 1
                if polls[0] >= 4:  # user finished the combo
                    state["mode"] = "recovery"
            return runner(cmd)

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["/dev/ttyACM0"]

            @staticmethod
            def send_fastboot(port):
                sent.append(port)
                return True

        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb",
                fastboot="fastboot", device_mode="none",
                status=statuses.append, popen=popen, runner=runner2,
                sleep=lambda s: None, bootseq_mod=FakeBootseq,
                install_drivers=lambda: install_calls.append(True),
                driver_failure_hint=(
                    windows_drivers.HVCI_POSSIBILITY_JA))
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        self.assertEqual(statuses[0], core.RECOVERY_GUIDE_JA)
        guide = statuses[0]
        for text in ("電源＋ホームを長押し", "ロゴが出たら電源だけ離す",
                     "システム復旧モードに入ります",
                     "工場出荷状態に戻しますか？",
                     "「はい」を選ばず", "電源ボタンも押さず",
                     "そのまま待ってください"):
            self.assertIn(text, guide)
        self.assertFalse(any("HVCI" in x or "メモリ整合性" in x
                             for x in statuses))
        self.assertFalse(sent)
        self.assertFalse(install_calls)
        flat = [" ".join(c) for c in cmds]
        self.assertFalse(any(c.startswith("fastboot") for c in flat))
        self.assertFalse(any("erase" in c for c in flat))
        self.assertTrue(any("bs=2048" in c and "count=1" in c
                            for c in flat))  # BCB head only
        self.assertFalse(state["bcb_dirty"])
        self.assertTrue(flat[-1].endswith(" reboot"))
        self.assertTrue(any("通常起動へ戻" in x for x in statuses))

    def test_already_in_recovery_no_guide(self):
        # Verify pressed while already in recovery: extract at
        # once, never show the button-combo guide.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "recovery"
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb",
                fastboot="fastboot", device_mode="none",
                status=statuses.append, popen=popen, runner=runner,
                sleep=lambda s: None)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        self.assertNotIn(core.RECOVERY_GUIDE_JA, statuses)
        self.assertFalse(state["bcb_dirty"])

    def test_manual_recovery_timeout_no_fastboot_says_retry(self):
        # No recovery adb and no fastboot to fall back to: the
        # error says to retry the on-screen steps.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "unauthorized"
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            with self.assertRaises(ValueError) as ctx:
                core.ensure_device_images(
                    manifest, imgs, base, cache, adb="adb",
                    device_mode="none", status=statuses.append,
                    popen=popen, runner=runner,
                    sleep=lambda s: None, recovery_wait=4)
        self.assertEqual(statuses, [core.RECOVERY_GUIDE_JA])
        self.assertIn("recoveryに入りませんでした", str(ctx.exception))
        self.assertIn("ファイルを確認する", str(ctx.exception))

    def test_manual_recovery_extract_failure_still_reboots(self):
        # Extraction fails in recovery: BCB is still cleared and
        # the device is sent back to Android, never left there.
        import io
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "recovery"

        class Proc:
            returncode = 1

            def communicate(self, timeout=None):
                return b"", b"denied"

            def wait(self):
                return 1

        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            # Chunk retries sleep for real in extract; skip that.
            real_sleep = core.time.sleep
            core.time.sleep = lambda s: None
            try:
                with self.assertRaises(ValueError) as ctx:
                    core.ensure_device_images(
                        manifest, imgs, base, cache, adb="adb",
                        fastboot="fastboot", device_mode="none",
                        popen=lambda cmd, **kw: Proc(), runner=runner,
                        sleep=lambda s: None)
            finally:
                core.time.sleep = real_sleep
        self.assertIn("転送が途中で切れました", str(ctx.exception))
        self.assertFalse(state["bcb_dirty"])
        flat = [" ".join(c) for c in cmds]
        self.assertTrue(any(c.endswith(" reboot") for c in flat))

    def test_no_device_says_next_action_on_screen(self):
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError) as ctx:
                core.ensure_device_images(
                    manifest, imgs, Path(td), Path(td) / "c")
        self.assertIn("USBでつないで", str(ctx.exception))
        self.assertIn("ファイルを確認する", str(ctx.exception))

    def test_no_usb_debug_bootseq_fastboot_then_recovery(self):
        # Stock, no USB debugging, manual recovery never appears:
        # guide first, then preloader bootseq FASTBOOT fallback,
        # oem reboot-recovery, extract, back to Android.
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "unauthorized"
        fb_state = {"in_fastboot": False}
        sent = []

        class R:
            def __init__(self, stdout="", rc=0):
                self.stdout, self.stderr, self.returncode = stdout, "", rc

        def runner2(cmd, timeout=15):
            if cmd[0] == "fastboot":
                cmds.append(cmd)
                if cmd[1:] == ["devices"]:
                    return R("S1\tfastboot\n" if fb_state["in_fastboot"]
                             else "")
                if cmd[-2:] == ["oem", "reboot-recovery"]:
                    state["mode"] = "recovery"
                    return R("OKAY\n")
                return R()
            return runner(cmd)

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["/dev/ttyACM0"]

            @staticmethod
            def send_fastboot(port):
                sent.append(port)
                fb_state["in_fastboot"] = True
                return True

        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb",
                fastboot="fastboot", device_mode="none",
                status=statuses.append, popen=popen, runner=runner2,
                sleep=lambda s: core.time.sleep(0.01),
                bootseq_mod=FakeBootseq, recovery_wait=4)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        self.assertTrue(sent)
        flat = [" ".join(c) for c in cmds]
        self.assertTrue(any("oem reboot-recovery" in c for c in flat))
        self.assertFalse(any("erase" in c for c in flat))
        self.assertEqual(statuses[0], core.RECOVERY_GUIDE_JA)
        self.assertIn("recoveryが見えませんでした。別の方法で試します。"
                      "端末の電源を切って、USBをつないでください…",
                      statuses)
        self.assertIn("recoveryに飛ばします…", statuses)
        self.assertFalse(any("HVCI" in x or "メモリ整合性" in x
                             for x in statuses))

    def _driver_harness(self, install_result):
        imgs = self._imgs()
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba", imgs)
        state, cmds, runner, popen = self._harness()
        state["mode"] = "unauthorized"
        fb_state = {"in_fastboot": False, "driver": False}
        install_calls = []

        class R:
            def __init__(self, stdout="", rc=0):
                self.stdout, self.stderr, self.returncode = stdout, "", rc

        def runner2(cmd, timeout=15):
            if cmd[0] == "fastboot":
                cmds.append(cmd)
                if cmd[1:] == ["devices"]:
                    return R("S1\tfastboot\n" if fb_state["in_fastboot"]
                             else "")
                if cmd[-2:] == ["oem", "reboot-recovery"]:
                    state["mode"] = "recovery"
                return R()
            return runner(cmd)

        class FakeBootseq:
            @staticmethod
            def find_preloader_ports(runner=None):
                return ["COM3"] if fb_state["driver"] else []

            @staticmethod
            def preloader_without_driver():
                return not fb_state["driver"]

            @staticmethod
            def send_fastboot(port):
                fb_state["in_fastboot"] = True
                return True

        def install_drivers():
            install_calls.append(True)
            if install_result:
                fb_state["driver"] = True
            return install_result

        return (imgs, manifest, cmds, runner2, popen, FakeBootseq,
                install_drivers, install_calls)

    def test_missing_driver_auto_installs_then_extracts(self):
        # Windows, VCOM driver unbound: verify must run the driver
        # install itself (UAC), not stop with "install it first".
        (imgs, manifest, cmds, runner2, popen, FakeBootseq,
         install_drivers, install_calls) = self._driver_harness(True)
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            got = core.ensure_device_images(
                manifest, imgs, base, cache, adb="adb",
                fastboot="fastboot", device_mode="none",
                status=statuses.append, popen=popen, runner=runner2,
                sleep=lambda s: core.time.sleep(0.01),
                bootseq_mod=FakeBootseq,
                install_drivers=install_drivers, recovery_wait=4)
            self.assertEqual(set(got), {"vendor", "vbmeta"})
        self.assertEqual(len(install_calls), 1)
        # Manual recovery guide came first; driver work is only
        # the fallback after it timed out.
        self.assertEqual(statuses[0], core.RECOVERY_GUIDE_JA)
        self.assertTrue(any("ドライバを導入しています" in s
                            for s in statuses))
        self.assertTrue(any("USBを抜き差ししてください" in s
                            for s in statuses))
        self.assertFalse(any("先にやってください" in s
                             for s in statuses))

    def test_missing_driver_install_failure_says_next_action(self):
        (imgs, manifest, cmds, runner2, popen, FakeBootseq,
         install_drivers, install_calls) = self._driver_harness(False)
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            with self.assertRaises(ValueError) as ctx:
                core.ensure_device_images(
                    manifest, imgs, base, cache, adb="adb",
                    fastboot="fastboot", device_mode="none",
                    popen=popen, runner=runner2,
                    sleep=lambda s: None, bootseq_mod=FakeBootseq,
                    install_drivers=install_drivers, recovery_wait=4)
        self.assertEqual(len(install_calls), 1)
        self.assertIn("管理者権限の許可", str(ctx.exception))
        self.assertIn("ファイルを確認する", str(ctx.exception))
        self.assertNotIn("先にやってください", str(ctx.exception))

    def test_driver_failure_shows_hvci_possibility_hint(self):
        # Bind failure on Windows: the error must carry the HVCI
        # possibility guidance, not end at "could not install".
        (imgs, manifest, cmds, runner2, popen, FakeBootseq,
         install_drivers, install_calls) = self._driver_harness(False)
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            with self.assertRaises(ValueError) as ctx:
                core.ensure_device_images(
                    manifest, imgs, base, cache, adb="adb",
                    fastboot="fastboot", device_mode="none",
                    status=statuses.append,
                    popen=popen, runner=runner2,
                    sleep=lambda s: None, bootseq_mod=FakeBootseq,
                    install_drivers=install_drivers, recovery_wait=4,
                    driver_failure_hint=(
                        windows_drivers.HVCI_POSSIBILITY_JA))
        # HVCI guidance appears only in the fallback failure,
        # never during the manual-recovery guide.
        self.assertEqual(statuses[0], core.RECOVERY_GUIDE_JA)
        self.assertFalse(any("HVCI" in x or "メモリ整合性" in x
                             for x in statuses))
        self.assertIn("メモリ整合性（HVCI）が原因の可能性",
                      str(ctx.exception))
        self.assertIn("必ずオンに戻し", str(ctx.exception))

    def test_driver_callback_value_error_surfaces_as_is(self):
        # HVCI-on fail-fast: the callback's guidance reaches the
        # screen unwrapped (no misleading UAC wording around it).
        (imgs, manifest, cmds, runner2, popen, FakeBootseq,
         _install, _calls) = self._driver_harness(False)

        def install_drivers():
            raise ValueError(windows_drivers.HVCI_GUIDANCE_JA)

        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            with self.assertRaises(ValueError) as ctx:
                core.ensure_device_images(
                    manifest, imgs, base, cache, adb="adb",
                    fastboot="fastboot", device_mode="none",
                    popen=popen, runner=runner2,
                    sleep=lambda s: None, bootseq_mod=FakeBootseq,
                    install_drivers=install_drivers, recovery_wait=4,
                    driver_failure_hint=(
                        windows_drivers.HVCI_POSSIBILITY_JA))
        self.assertEqual(str(ctx.exception),
                         windows_drivers.HVCI_GUIDANCE_JA)


class ChunkedExtractTest(unittest.TestCase):
    """Real device: one 850 MiB exec-out stream ended at 504059392
    bytes with rc=0.  Chunked slices must re-fetch a short slice."""

    def _proc(self, data, rc=0):
        import io

        class Proc:
            # Device side base64-encodes; recovery adbd may then
            # expand LF to CRLF in the text stream.
            stdout = io.BytesIO(
                base64.b64encode(data).replace(b"\n", b"\r\n")
                if data else data)
            stderr = io.BytesIO(b"")

            def wait(self):
                return rc

            @property
            def returncode(self):
                return rc

            def communicate(self, timeout=None):
                return self.stdout.read(), self.stderr.read()

            def kill(self):
                pass
        return Proc()

    def test_short_chunk_is_refetched(self):
        import hashlib
        data = bytes(range(256)) * 4096  # 1 MiB
        img = core.ImageEntry(
            partition="vendor", file="images/vendor.img",
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data), source="device")
        calls = []

        def popen(cmd, **kw):
            calls.append(cmd[-1])
            if len(calls) == 1:
                return self._proc(data[:504059])  # cut mid-stream, rc=0
            return self._proc(data)

        with tempfile.TemporaryDirectory() as td:
            path = core.extract_device_image(
                "adb", img, Path(td), serial="S1", popen=popen,
                methods=("direct",))
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(len(calls), 2)
        self.assertIn("skip=0", calls[0])
        self.assertIn("count=1", calls[0])

    def test_trailing_padding_truncated(self):
        import hashlib
        data = b"B" * 4096
        img = core.ImageEntry(
            partition="vbmeta", file="images/vbmeta.img",
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data), source="device")
        with tempfile.TemporaryDirectory() as td:
            path = core.extract_device_image(
                "adb", img, Path(td), serial="S1",
                popen=lambda cmd, **kw: self._proc(data + b"\0" * 8192),
                methods=("direct",))
            self.assertEqual(path.read_bytes(), data)

    def test_failure_message_not_duplicated(self):
        msg = core._extract_failure_message(
            "vbmeta/vendor",
            ValueError("vendorの転送が途中で切れました "
                       "(rc=0, 504059392/891289600 bytes)"))
        self.assertEqual(msg.count("ファイルを確認する"), 1)
        self.assertIn("USBポートかケーブルを変えて", msg)

    def test_crlf_expanded_stream_still_exact(self):
        # Real device 2027-01-01: recovery exec-out expanded LF to
        # CRLF, vbmeta SHA became 599209ab... instead of 575c93b6...
        # Base64 transfer must reproduce the image byte-exactly,
        # including LF / CRLF / CR bytes inside the image.
        import hashlib
        data = (b"AVB0\n\r\n\r" * 1024)[:8192]
        img = core.ImageEntry(
            partition="vbmeta", file="images/vbmeta.img",
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data), source="device")
        calls = []

        def popen(cmd, **kw):
            calls.append(cmd[-1])
            return self._proc(data)

        with tempfile.TemporaryDirectory() as td:
            path = core.extract_device_image(
                "adb", img, Path(td), serial="S1", popen=popen,
                methods=("direct",))
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(core.sha256_file(path), img.sha256)
        self.assertIn("| base64", calls[0])

    def test_corrupt_cache_is_dropped_and_reextracted(self):
        import hashlib
        data = b"B" * 4096
        img = core.ImageEntry(
            partition="vbmeta", file="images/vbmeta.img",
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data), source="device")
        manifest = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba",
                                 [img])
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            base.mkdir()
            bad = core.extracted_image_path(img, cache)
            bad.parent.mkdir(parents=True)
            bad.write_bytes(b"X" * 4096)  # CRLF-mangled old cache
            path = core.ensure_device_image(
                manifest, img, base, cache, adb="adb", serial="S1",
                popen=lambda cmd, **kw: self._proc(data))
            self.assertEqual(path.read_bytes(), data)


class BootseqWindowsTest(unittest.TestCase):
    """Windows preloader scan must be registry-fast, not PowerShell:
    a PnP query takes seconds and misses the ~3 s window."""

    def _fake_winreg(self, instances):
        import types
        mod = types.ModuleType("winreg")
        mod.HKEY_LOCAL_MACHINE = object()

        class Key:
            def __init__(self, path):
                self.path = path
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def open_key(parent, path):
            if "SERIALCOMM" in path:
                return Key(path)
            if "Device Parameters" in path:
                inst = path.split("\\")[0]
                if instances.get(inst) is None:
                    raise OSError("no port")
                return Key(path)
            if "PID_2000" not in path or not instances:
                raise OSError("absent")
            return Key(path)

        def enum_key(key, i):
            names = list(instances)
            if i >= len(names):
                raise OSError("end")
            return names[i]

        def query(key, name):
            inst = key.path.split("\\")[0]
            return instances[inst], 1

        def enum_value(key, i):
            ports = [v for v in instances.values() if v]
            if i >= len(ports):
                raise OSError("end")
            return f"\\Device\\Serial{i}", ports[i], 1

        mod.OpenKey, mod.EnumKey, mod.QueryValueEx = (
            open_key, enum_key, query)
        mod.EnumValue = enum_value
        return mod

    def test_windows_ports_from_registry(self):
        import sys
        import bootseq
        fake = self._fake_winreg({"inst1": "COM7"})
        old = sys.modules.get("winreg")
        sys.modules["winreg"] = fake
        try:
            self.assertEqual(bootseq._windows_ports(), ["COM7"])
            self.assertEqual(
                bootseq._windows_preloader_instances(), ["COM7"])
        finally:
            if old is None:
                del sys.modules["winreg"]
            else:
                sys.modules["winreg"] = old

    def test_windows_no_driver_instance_has_no_port(self):
        import sys
        import bootseq
        fake = self._fake_winreg({"inst1": None})
        old = sys.modules.get("winreg")
        sys.modules["winreg"] = fake
        try:
            self.assertEqual(bootseq._windows_ports(), [])
            self.assertEqual(
                bootseq._windows_preloader_instances(), [None])
        finally:
            if old is None:
                del sys.modules["winreg"]
            else:
                sys.modules["winreg"] = old


class AuditRegressionTest(unittest.TestCase):
    """2027-01-01 audit: same-class mistakes must not return."""

    def test_parse_devices_skips_error_lines(self):
        self.assertEqual(
            core.parse_fastboot_devices(
                "fastboot: error: no devices\nABC\tfastboot\n"),
            ["ABC"])
        self.assertEqual(
            core.parse_adb_devices(
                "List of devices attached\n"
                "* daemon started successfully\nABC\tdevice\n"),
            [("ABC", "device")])

    def test_log_filter_keeps_guidance(self):
        lines = gui.display_log_lines(
            "  ケーブルを確認して、もう一度実行してください。\n"
            "  Sending 'system' (100 KB)\n")
        self.assertEqual(len(lines), 1)
        self.assertIn("ケーブル", lines[0])

    def test_driver_disappearance_is_not_success(self):
        ok = gui.run_windows_driver_install(
            log=lambda m: None, offer=lambda: True,
            hvci_check=lambda: False, find_ports=lambda: [],
            without_driver=lambda: False, wait=lambda: None)
        self.assertFalse(ok)

    def test_sha_cache_key_includes_path(self):
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "a.bin"; b = Path(td) / "b.bin"
            a.write_bytes(b"x" * 16); b.write_bytes(b"y" * 16)
            self.assertNotEqual(core.sha256_file(a), core.sha256_file(b))


class AsyncGuiTest(unittest.TestCase):
    """Tools prep and detection must not run on the GUI thread."""

    def test_no_sync_tools_fetch_or_probe_in_gui_slots(self):
        src = (HERE / "mefes_installer.py").read_text(encoding="utf-8")
        self.assertNotIn("self.ensure_tools(fetch=True)", src)
        self.assertIn("ensure_tools_async", src)
        self.assertIn("SingleInstanceLock", src)
        self.assertIn("default_state_dir", src)
        self.assertIn("default_apk_cache_dir", src)
        self.assertNotIn('base_dir / "apps"', src)
        self.assertNotIn("journal_path(base_dir)", src)
        self.assertIn("resume_label", src)
        self.assertIn("_restore_journal_settings", src)
