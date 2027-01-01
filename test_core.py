import base64
import hashlib
import json
import pathlib
import subprocess
import tempfile
import unittest
from pathlib import Path

import installer_core as core

HERE = Path(__file__).resolve().parent


class ManifestTest(unittest.TestCase):
    def test_bundled_manifest(self):
        m = core.Manifest.load(HERE / "manifest.json")
        self.assertEqual(m.model, "TAB-A05-BA1")
        self.assertEqual({i.partition for i in m.images},
                         {"vbmeta", "vendor", "system"})
        apps = core.load_apps(HERE / "manifest.json")
        self.assertEqual(core.default_selected_apps(apps),
                         ["firefox", "lawnchair", "materialfiles", "fossifyclock", "fossifygallery", "webview"])

    def test_forbidden_partition_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "m.json"
            p.write_text(json.dumps({"images": [
                {"partition": "boot", "file": "b.img", "sha256": "0" * 64},
                {"partition": "system", "file": "s.img", "sha256": "0" * 64},
            ]}))
            with self.assertRaises(ValueError):
                core.Manifest.load(p)

    def test_verify_package(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "system.img").write_bytes(b"hello")
            digest = hashlib.sha256(b"hello").hexdigest()
            m = core.Manifest("Mefes", "t", "TAB-A05-BA1", "a05ba",
                              [core.ImageEntry("system", "system.img", digest, 5)])
            self.assertTrue(core.verify_package(m, base)[0].ok)
            m.images[0].sha256 = "0" * 64
            self.assertFalse(core.verify_package(m, base)[0].ok)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.manifest = core.Manifest.load(HERE / "manifest.json")
        self.apps = core.load_apps(HERE / "manifest.json")

    def test_plan_safety(self):
        steps = core.build_plan(self.manifest, HERE,
                                core.InstallOptions(wipe=True))
        text = core.plan_text(steps)
        self.assertNotIn("--disable", text)
        argvs = [" ".join(st.argv) for st in steps if st.argv]
        self.assertFalse(any("erase para" in a for a in argvs))
        self.assertIn("flash vbmeta", text)
        self.assertIn("format:ext4 userdata", text)
        self.assertIn("BCB", text)

    def test_keep_data_plan_has_no_wipe(self):
        text = core.plan_text(core.build_plan(
            self.manifest, HERE, core.InstallOptions(wipe=False)))
        self.assertNotIn("format:ext4", text)
        self.assertNotIn("erase metadata", text)

    def test_app_steps(self):
        steps = core.app_install_steps(
            self.apps, ["materialfiles", "lawnchair"], HERE / "apps")
        text = core.plan_text(steps)
        self.assertIn("install -r", text)
        self.assertIn("android.app.role.HOME", text)
        self.assertNotIn("Brave", text)

    def test_dry_run_executes_nothing(self):
        steps = [core.Step("x", ["/bin/false"])]
        events = []
        self.assertTrue(core.execute_plan(
            steps, dry_run=True, on_event=lambda e: events.append(e.kind)))
        self.assertIn("done", events)


class ParseTest(unittest.TestCase):
    def test_parsers(self):
        self.assertEqual(core.parse_adb_devices(
            "List of devices attached\nS1\tdevice\nS2\trecovery\n"),
            [("S1", "device"), ("S2", "recovery")])
        self.assertEqual(core.parse_fastboot_devices("S1\tfastboot\n"), ["S1"])
        self.assertEqual(core.parse_getvar(
            "(bootloader) unlocked: yes\nOKAY", "unlocked"), "yes")

    def test_bcb(self):
        self.assertTrue(core.bcb_is_dirty(b"boot-recovery" + b"\x00" * 100))
        self.assertFalse(core.bcb_is_dirty(b"\x00" * 2048))


class BootWaitTest(unittest.TestCase):
    def test_manifest_urls_and_avb42(self):
        apps = core.load_apps(HERE / "manifest.json")
        self.assertTrue(all(a.url.startswith("https://") for a in apps))
        m = core.Manifest.load(HERE / "manifest.json")
        self.assertIn("avb42", m.version)
        sys_img = [i for i in m.images if i.partition == "system"][0]
        self.assertTrue(sys_img.sha256.startswith("a4daef4d"))

    def test_parse_bcb(self):
        head = b"boot-recovery\x00" + b"\x00" * 50 + b"recovery\n--reason=x\x00"
        bcb = core.parse_bcb(head.ljust(2048, b"\x00"))
        self.assertEqual(bcb["command"], "boot-recovery")
        self.assertIn("--reason=x", bcb["recovery"])

    def test_wait_for_boot_clears_dirty_bcb(self):
        import subprocess as sp
        dirty = (b"boot-recovery\x00" + b"\x00" * 2034)
        para = bytearray(129 * 1024)
        para[:2048] = dirty
        para[core.ENV_OFFSET:core.ENV_OFFSET + 6] = b"ENV_v1"
        state = {"mode": "recovery", "rebooted": False}
        def runner(cmd):
            joined = " ".join(cmd)
            if cmd[1:] == ["devices"]:
                st = "device" if state["rebooted"] else state["mode"]
                return sp.CompletedProcess(cmd, 0, f"List\nS1\t{st}\n", "")
            if "exec-out" in cmd:
                return sp.CompletedProcess(
                    cmd, 0, base64.b64encode(bytes(para)), b"")
            if "dd" in cmd and "of=" in joined:
                para[:2048] = b"\x00" * 2048
                return sp.CompletedProcess(cmd, 0, "", "")
            if "getprop" in cmd:
                return sp.CompletedProcess(cmd, 0, "1\n", "")
            if cmd[-1] == "reboot":
                state["rebooted"] = True
            return sp.CompletedProcess(cmd, 0, "", "")
        msgs = []
        ok = core.wait_for_boot("adb", "S1", emit=msgs.append, poll=3,
                                runner=runner, sleep=lambda _: None)
        self.assertTrue(ok)
        self.assertEqual(bytes(para[:2048]), b"\x00" * 2048)
        self.assertTrue(core.env_intact(bytes(para)))

    def test_plan_has_automated_steps(self):
        m = core.Manifest.load(HERE / "manifest.json")
        apps = core.load_apps(HERE / "manifest.json")
        steps = core.build_plan(m, HERE, core.InstallOptions())
        steps += core.app_install_steps(apps, ["firefox"], HERE / "apps",
                                        include_boot_wait=False)
        kinds = [st.kind for st in steps]
        self.assertIn("boot_wait", kinds)
        self.assertIn("app_fetch", kinds)
        self.assertEqual(kinds.count("boot_wait"), 1)



class P0DeviceGateTest(unittest.TestCase):
    def test_unlocked_none_blocks(self):
        info = core.DeviceInfo(mode="fastboot", serial="S1",
                               product="a05ba", unlocked=None)
        problems = core.validate_device_for_flash(info, "S1")
        self.assertTrue(any("unlocked" in p for p in problems))

    def test_swapped_device_blocks(self):
        info = core.DeviceInfo(mode="fastboot", serial="S2",
                               product="a05ba", unlocked=True)
        self.assertTrue(core.validate_device_for_flash(info, "S1"))
        self.assertEqual(core.validate_device_for_flash(info, "S2"), [])

    def test_wrong_product_blocks(self):
        info = core.DeviceInfo(mode="fastboot", serial="S1",
                               product="other", unlocked=True)
        self.assertTrue(core.validate_device_for_flash(info))

    def test_getvar_assertion(self):
        self.assertEqual(core.assert_getvar_output(
            "(bootloader) product: a05ba\nOKAY", "product", "a05ba"), "")
        self.assertNotEqual(core.assert_getvar_output(
            "(bootloader) unlocked: no", "unlocked", "yes"), "")
        self.assertNotEqual(core.assert_getvar_output(
            "FAILED (remote: unknown)", "unlocked", "yes"), "")

    def _fake_runner(self, state):
        import subprocess as sp
        def runner(cmd):
            joined = " ".join(cmd)
            if cmd[0] == "fastboot" and cmd[1:] == ["devices"]:
                out = "S1\tfastboot\n" if state["mode"] == "fastboot" else ""
                return sp.CompletedProcess(cmd, 0, out, "")
            if "getvar product" in joined:
                return sp.CompletedProcess(
                    cmd, 0, "", "(bootloader) product: a05ba\nOKAY")
            if "getvar unlocked" in joined:
                val = "yes" if state.get("unlocked", True) else "no"
                return sp.CompletedProcess(
                    cmd, 0, "", f"(bootloader) unlocked: {val}\nOKAY")
            if cmd[0] == "adb" and cmd[1:] == ["devices"]:
                st = "device" if state["mode"] == "adb" else "offline"
                return sp.CompletedProcess(cmd, 0, f"List\nS1\t{st}\n", "")
            if "getprop ro.product.model" in joined:
                return sp.CompletedProcess(cmd, 0, "TAB-A05-BA1\n", "")
            if "getprop" in joined:
                return sp.CompletedProcess(cmd, 0, "\n", "")
            if cmd[-2:] == ["reboot", "bootloader"]:
                state["mode"] = "fastboot"
                state["rebooted"] = True
                return sp.CompletedProcess(cmd, 0, "", "")
            return sp.CompletedProcess(cmd, 0, "", "")
        return runner

    def test_enter_fastboot_from_adb(self):
        state = {"mode": "adb"}
        info = core.enter_fastboot("adb", "fastboot", expected_serial="S1",
                                   runner=self._fake_runner(state),
                                   sleep=lambda _: None)
        self.assertIsNotNone(info)
        self.assertTrue(state["rebooted"])
        self.assertEqual(info.product, "a05ba")
        self.assertTrue(info.unlocked)

    def test_enter_fastboot_locked_blocks(self):
        state = {"mode": "adb", "unlocked": False}
        msgs = []
        info = core.enter_fastboot("adb", "fastboot", expected_serial="S1",
                                   emit=msgs.append,
                                   runner=self._fake_runner(state),
                                   sleep=lambda _: None)
        self.assertIsNone(info)
        self.assertTrue(any("アンロック" in m for m in msgs))

    def test_enter_fastboot_timeout_guidance(self):
        import subprocess as sp
        def runner(cmd):
            if cmd[0] == "fastboot" and cmd[1:] == ["devices"]:
                return sp.CompletedProcess(cmd, 0, "", "")
            if cmd[1:] == ["devices"]:
                return sp.CompletedProcess(cmd, 0, "List\n", "")
            return sp.CompletedProcess(cmd, 0, "", "")
        msgs = []
        info = core.enter_fastboot("adb", "fastboot", emit=msgs.append,
                                   runner=runner, sleep=lambda _: None,
                                   timeout=4, poll=2)
        self.assertIsNone(info)
        self.assertTrue(any("ケーブル" in m for m in msgs))

    def test_enter_fastboot_wait_timeout(self):
        # adb device reboots but fastboot never appears -> timeout guidance
        state = {"mode": "adb"}
        runner = self._fake_runner(state)
        import subprocess as sp
        def runner2(cmd):
            if cmd[-2:] == ["reboot", "bootloader"]:
                return sp.CompletedProcess(cmd, 0, "", "")  # stays adb
            return runner(cmd)
        msgs = []
        info = core.enter_fastboot("adb", "fastboot", expected_serial="S1",
                                   emit=msgs.append, runner=runner2,
                                   sleep=lambda _: None, timeout=4, poll=2)
        self.assertIsNone(info)
        self.assertTrue(any("fastboot端末が現れません" in m for m in msgs))


class P0ExecutorGateTest(unittest.TestCase):
    def _steps(self):
        return [
            core.Step("product判定", ["fastboot", "getvar", "product"],
                      kind="getvar_assert",
                      params={"key": "product", "expected": "a05ba"}),
            core.Step("unlocked判定", ["fastboot", "getvar", "unlocked"],
                      kind="getvar_assert",
                      params={"key": "unlocked", "expected": "yes"}),
            core.Step("system を書き込む",
                      ["fastboot", "flash", "system", "x.img"],
                      destructive=True),
        ]

    def test_dry_run_runs_no_commands(self):
        calls = []
        def runner(cmd):
            calls.append(cmd)
            raise AssertionError("dry-run must not run commands")
        def popen(*a, **k):
            calls.append(a)
            raise AssertionError("dry-run must not spawn processes")
        ok = core.execute_plan(self._steps(), dry_run=True,
                               context={"runner": runner, "popen": popen})
        self.assertTrue(ok)
        self.assertEqual(calls, [])

    def test_locked_device_never_flashes(self):
        import subprocess as sp
        flashed = []
        def runner(cmd):
            if cmd[-1] == "product":
                return sp.CompletedProcess(cmd, 0, "", "product: a05ba")
            return sp.CompletedProcess(cmd, 0, "", "unlocked: no")
        def popen(argv, **k):
            flashed.append(argv)
            raise AssertionError("must not flash a locked device")
        ok = core.execute_plan(self._steps(), dry_run=False,
                               context={"runner": runner, "popen": popen})
        self.assertFalse(ok)
        self.assertEqual(flashed, [])

    def test_destructive_without_gate_blocked(self):
        steps = [core.Step("system を書き込む",
                           ["fastboot", "flash", "system", "x.img"],
                           destructive=True)]
        def popen(*a, **k):
            raise AssertionError("ungated destructive step must not run")
        self.assertFalse(core.execute_plan(
            steps, dry_run=False, context={"popen": popen}))

    def test_gate_pass_then_flash_runs(self):
        import subprocess as sp
        ran = []
        def runner(cmd):
            key = cmd[-1]
            val = "a05ba" if key == "product" else "yes"
            return sp.CompletedProcess(cmd, 0, "", f"{key}: {val}")
        class Proc:
            stdout = iter(["OKAY\n"])
            def wait(self):
                return 0
        def popen(argv, **k):
            ran.append(argv)
            return Proc()
        ok = core.execute_plan(self._steps(), dry_run=False,
                               context={"runner": runner, "popen": popen})
        self.assertTrue(ok)
        self.assertEqual(len(ran), 1)
        self.assertIn("flash", ran[0])


class P0AppPrefetchTest(unittest.TestCase):
    def setUp(self):
        self.apps = core.load_apps(HERE / "manifest.json")

    def test_prefetch_before_destructive_in_full_order(self):
        m = core.Manifest.load(HERE / "manifest.json")
        steps = core.app_prefetch_steps(self.apps, ["firefox"], HERE / "apps")
        steps += core.build_plan(m, HERE, core.InstallOptions())
        steps += core.app_install_steps(self.apps, ["firefox"], HERE / "apps",
                                        include_boot_wait=False,
                                        include_fetch=False)
        kinds = [st.kind for st in steps]
        first_flash = next(i for i, st in enumerate(steps) if st.destructive)
        self.assertLess(kinds.index("app_prefetch"), first_flash)
        self.assertNotIn("app_fetch", kinds)
        install = [st for st in steps if st.argv and "install" in st.argv]
        self.assertTrue(all(st.optional for st in install))

    def test_prefetch_failure_is_partial_not_fatal(self):
        import subprocess as sp
        steps = core.app_prefetch_steps(self.apps, ["firefox"], HERE / "apps")
        steps.append(core.Step("product判定",
                               ["fastboot", "getvar", "product"],
                               kind="getvar_assert",
                               params={"key": "product", "expected": "a05ba"}))
        steps.append(core.Step("unlocked判定",
                               ["fastboot", "getvar", "unlocked"],
                               kind="getvar_assert",
                               params={"key": "unlocked", "expected": "yes"}))
        steps.append(core.Step("system を書き込む",
                               ["fastboot", "flash", "system", "x.img"],
                               destructive=True))
        steps += core.app_install_steps(self.apps, ["firefox"], HERE / "apps",
                                        include_boot_wait=False,
                                        include_fetch=False)
        def fetcher(app, apk_dir, emit=lambda m: None):
            raise ValueError("network down")
        def runner(cmd):
            key = cmd[-1]
            val = "a05ba" if key == "product" else "yes"
            return sp.CompletedProcess(cmd, 0, "", f"{key}: {val}")
        ran = []
        class Proc:
            stdout = iter([])
            def wait(self):
                return 0
        def popen(argv, **k):
            ran.append(argv)
            return Proc()
        events = []
        ctx = {"apps_by_id": {a.id: a for a in self.apps},
               "apk_dir": HERE / "apps", "fetcher": fetcher,
               "runner": runner, "popen": popen}
        ok = core.execute_plan(steps, dry_run=False, context=ctx,
                               on_event=lambda e: events.append(e))
        self.assertTrue(ok)                      # OS install succeeded
        self.assertTrue(ctx["partial_failures"])  # Firefox reported partial
        # flash ran, adb install of the failed app was skipped
        self.assertTrue(any("flash" in a for a in ran))
        self.assertFalse(any("install" in a for a in ran))
        self.assertTrue(any(e.kind == "partial" for e in events))

    def test_download_retry_and_timeout(self):
        app = core.AppEntry(id="x", name="X", package="x.y",
                            url="https://example.invalid/x.apk",
                            file="x.apk",
                            sha256=hashlib.sha256(b"apk").hexdigest())
        attempts = {"n": 0}
        class Resp:
            headers = {"Content-Length": "3"}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self, n):
                return b"apk" if not getattr(self, "_done", False) else b""
        # simpler: first attempt raises, second returns data once
        class Resp2(Resp):
            def __init__(self):
                self._sent = False
            def read(self, n):
                if self._sent:
                    return b""
                self._sent = True
                return b"apk"
        def opener(req, timeout=None):
            attempts["n"] += 1
            assert timeout == 7
            if attempts["n"] == 1:
                raise OSError("boom")
            return Resp2()
        with tempfile.TemporaryDirectory() as td:
            path = core.download_app(app, Path(td), timeout=7, retries=2,
                                     opener=opener, sleep=lambda _: None)
            self.assertEqual(path.read_bytes(), b"apk")
            self.assertEqual(attempts["n"], 2)
            self.assertFalse((Path(td) / "x.apk.part").exists())

    def test_download_final_failure_cleans_part(self):
        app = core.AppEntry(id="x", name="X", package="x.y",
                            url="https://example.invalid/x.apk",
                            file="x.apk", sha256="0" * 64)
        def opener(req, timeout=None):
            raise OSError("down")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                core.download_app(app, Path(td), retries=1, opener=opener,
                                  sleep=lambda _: None)
            self.assertEqual(list(Path(td).iterdir()), [])


class P0JournalTest(unittest.TestCase):
    def test_journal_lifecycle_and_resume(self):
        m = core.Manifest.load(HERE / "manifest.json")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jp = core.journal_path(base)
            core.start_journal(jp, m, core.InstallOptions(wipe=True),
                               ["firefox"], serial="S1", total_steps=10)
            core.journal_record(jp, 0, "prefetch", "completed")
            core.journal_record(jp, 3, "vendor を書き込む", "failed", "rc=1")
            data = core.incomplete_journal(base)
            self.assertIsNotNone(data)
            advice = core.resume_advice(data)
            self.assertIn("再試行", advice)
            self.assertIn("vendor", advice)
            self.assertNotIn("erase para", core.restore_guidance())
            core.finish_journal(jp, "completed")
            self.assertIsNone(core.incomplete_journal(base))

    def test_execute_writes_journal_and_log(self):
        import subprocess as sp
        steps = [
            core.Step("product判定", ["fastboot", "getvar", "product"],
                      kind="getvar_assert",
                      params={"key": "product", "expected": "a05ba"}),
            core.Step("unlocked判定", ["fastboot", "getvar", "unlocked"],
                      kind="getvar_assert",
                      params={"key": "unlocked", "expected": "yes"}),
        ]
        def runner(cmd):
            key = cmd[-1]
            val = "a05ba" if key == "product" else "yes"
            return sp.CompletedProcess(cmd, 0, "", f"{key}: {val}")
        m = core.Manifest.load(HERE / "manifest.json")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jp = core.journal_path(base)
            core.start_journal(jp, m, core.InstallOptions(), [],
                               total_steps=len(steps))
            ctx = {"runner": runner, "journal_path": jp,
                   "log_path": core.log_path(base)}
            self.assertTrue(core.execute_plan(steps, dry_run=False,
                                              context=ctx))
            data = core.load_journal(jp)
            self.assertEqual(data["status"], "completed")
            self.assertEqual(data["completed_steps"], [0, 1])
            self.assertIn("product判定",
                          core.log_path(base).read_text(encoding="utf-8"))

    def test_dry_run_writes_no_journal(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctx = {"journal_path": core.journal_path(base),
                   "log_path": core.log_path(base)}
            steps = [core.Step("x", ["/bin/false"])]
            self.assertTrue(core.execute_plan(steps, dry_run=True,
                                              context=ctx))
            self.assertFalse(core.journal_path(base).exists())
            self.assertFalse(core.log_path(base).exists())


class P0ComboGuardTest(unittest.TestCase):
    def setUp(self):
        self.manifest = core.Manifest.load(HERE / "manifest.json")

    def test_first_profile_requires_full_combo(self):
        for opts in (
            core.InstallOptions(profile="first", wipe=True,
                                flash_vendor=False),
            core.InstallOptions(profile="first", wipe=True,
                                flash_vbmeta=False),
            core.InstallOptions(profile="first", wipe=False),
            core.InstallOptions(profile="first", wipe=True,
                                clear_bcb=False),
        ):
            self.assertTrue(core.validate_options(opts), opts)
            with self.assertRaises(ValueError):
                core.build_plan(self.manifest, HERE, opts)

    def test_first_profile_full_combo_ok(self):
        opts = core.InstallOptions(profile="first", wipe=True)
        steps = core.build_plan(self.manifest, HERE, opts)
        text = core.plan_text(steps)
        for part in ("vbmeta", "vendor", "system"):
            self.assertIn(f"flash {part}", text)
        self.assertIn("format:ext4 userdata", text)

    def test_update_system_only_ok_but_bcb_locked(self):
        opts = core.InstallOptions(profile="update", wipe=False,
                                   flash_vendor=False, flash_vbmeta=False)
        self.assertEqual(core.validate_options(opts), [])
        opts.clear_bcb = False
        self.assertTrue(core.validate_options(opts))

    def test_vendor_vbmeta_mismatch_blocked(self):
        opts = core.InstallOptions(profile="update", flash_vendor=True,
                                   flash_vbmeta=False)
        self.assertTrue(core.validate_options(opts))

    def test_profile_recommendation(self):
        mefes = core.DeviceInfo(mode="adb", serial="S1",
                                model="Mefes vanilla", mefes_version="1.2")
        self.assertEqual(core.recommend_profile(mefes), "update")
        stock = core.DeviceInfo(mode="adb", serial="S1",
                                model="TAB-A05-BA1", product="a05ba")
        self.assertEqual(core.recommend_profile(stock), "first")
        unknown = core.DeviceInfo(mode="none")
        self.assertIsNone(core.recommend_profile(unknown))

    def test_non_mefes_cannot_use_update_profile(self):
        stock = core.DeviceInfo(mode="adb", serial="S1",
                                model="TAB-A05-BA1", product="a05ba")
        problems = core.validate_install_choice(
            stock, core.InstallOptions(profile="update"))
        self.assertTrue(any("初回" in p for p in problems))
        self.assertEqual(core.validate_install_choice(
            stock, core.InstallOptions(profile="first", wipe=True)), [])


if __name__ == "__main__":
    unittest.main()


class SupportReasonTest(unittest.TestCase):
    def test_mefes_vanilla_is_supported(self):
        d = core.DeviceInfo(mode="adb", model="Mefes vanilla",
                            product="sargo", mefes_version="1.5")
        self.assertTrue(d.model_ok)
        self.assertIn("✓ 対象端末です", d.support_reason)

    def test_unknown_device_reason(self):
        d = core.DeviceInfo(mode="adb", model="Pixel 3a", product="sargo")
        self.assertFalse(d.model_ok)
        self.assertIn("判定できません", d.support_reason)


class UnlockPlanTest(unittest.TestCase):
    def test_already_unlocked_is_guidance_only(self):
        d = core.DeviceInfo(mode="fastboot", serial="S1",
                            product="a05ba", unlocked=True)
        self.assertEqual(core.unlock_status(d), "already")
        steps = core.build_unlock_plan(d)
        self.assertTrue(all(st.argv is None for st in steps))

    def test_locked_plan_has_easyblu_prerequisite_and_unlock(self):
        d = core.DeviceInfo(mode="adb", serial="S1",
                            model="TAB-A05-BA1", product="a05ba",
                            unlocked=False)
        steps = core.build_unlock_plan(d, adb="adb", fastboot="fastboot")
        text = " ".join(st.title + st.guidance for st in steps)
        self.assertIn("EasyBLU", text)
        self.assertIn("OEMロック解除トグルが無く", text)
        argvs = [st.argv for st in steps if st.argv]
        self.assertIn(["fastboot", "-s", "S1", "flashing", "unlock"], argvs)
        self.assertTrue(any(st.destructive for st in steps))

    def test_no_device_status(self):
        self.assertEqual(core.unlock_status(core.DeviceInfo()), "no-device")


class UnlockWizardTest(unittest.TestCase):
    def test_already_unlocked_single_done_screen(self):
        d = core.DeviceInfo(mode="fastboot", serial="S1",
                            product="a05ba", unlocked=True)
        steps = core.build_unlock_wizard(d)
        self.assertEqual([s.id for s in steps], ["done"])
        self.assertTrue(all(s.action is None for s in steps))

    def test_adb_start_full_sequence(self):
        d = core.DeviceInfo(mode="adb", serial="S1",
                            model="TAB-A05-BA1", product="a05ba")
        steps = core.build_unlock_wizard(d, adb="adb",
                                         fastboot="fastboot")
        self.assertEqual(
            [s.id for s in steps],
            ["factory-reset", "connect-mtp", "xml-place",
             "setup-taps", "wifi", "easyblu-select", "easyblu",
             "reboot", "product", "unlock", "first-boot", "done"])
        by_id = {s.id: s for s in steps}
        self.assertEqual(by_id["easyblu"].detect, "manual")
        self.assertIsNone(by_id["easyblu"].action)
        self.assertEqual(by_id["reboot"].action,
                         ["adb", "-s", "S1", "reboot", "bootloader"])
        self.assertEqual(by_id["unlock"].action,
                         ["fastboot", "-s", "S1", "flashing", "unlock"])
        self.assertIn("音量+", by_id["unlock"].instruction)

    def test_fastboot_start_skips_connect_and_reboot(self):
        d = core.DeviceInfo(mode="fastboot", serial="S1",
                            product="a05ba", unlocked=False)
        steps = core.build_unlock_wizard(d)
        self.assertEqual(
            [s.id for s in steps],
            ["easyblu", "product", "unlock", "first-boot", "done"])

    def test_no_device_starts_at_factory_reset(self):
        steps = core.build_unlock_wizard(core.DeviceInfo())
        self.assertEqual(steps[0].id, "factory-reset")
        xml_step = [s for s in steps if s.id == "xml-place"][0]
        self.assertEqual(xml_step.action_kind, "first_install_prepare")


class FirstInstallTest(unittest.TestCase):
    def test_setup_xml_points_at_base_url(self):
        xml = core.setup_xml("http://192.168.1.2:8080/tok/").decode()
        self.assertIn("<url>http://192.168.1.2:8080/tok/</url>", xml)
        self.assertIn(core.SETUPLOGIN_VERSION, xml)

    def test_server_serves_only_apk_path(self):
        import tempfile, urllib.request, urllib.error
        with tempfile.TemporaryDirectory() as td:
            apk = pathlib.Path(td) / core.SETUPLOGIN_APK_NAME
            apk.write_bytes(b"APKDATA")
            server = core.SetupLoginServer(apk, host="127.0.0.1",
                                           token="tok")
            base = server.start()
            try:
                with urllib.request.urlopen(
                        base + "open/" + core.SETUPLOGIN_APK_NAME,
                        timeout=5) as resp:
                    self.assertEqual(resp.read(), b"APKDATA")
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(base + "open/other.apk",
                                           timeout=5)
            finally:
                server.stop()

    def test_place_xml_windows_failure_has_next_action(self):
        import tempfile
        def runner(cmd):
            return subprocess.CompletedProcess(cmd, 2, "", "no")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError) as ctx:
                core.place_xml_mtp(b"<x/>", platform="win32",
                                   runner=runner,
                                   tmp_dir=pathlib.Path(td))
        self.assertIn("ファイル転送", str(ctx.exception))

    def test_place_xml_linux_copies_to_mtp_mount(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            mount = pathlib.Path(td) / "mtp:host=dev"
            mount.mkdir()
            def runner(cmd):
                return subprocess.CompletedProcess(
                    cmd, 0, f"mount_root={mount}\n", "")
            note = core.place_xml_mtp(b"<x/>", platform="linux",
                                      runner=runner,
                                      tmp_dir=pathlib.Path(td))
            self.assertEqual((mount / core.XML_NAME).read_bytes(), b"<x/>")
            self.assertIn("置きました", note)

    def test_step_done_auto_detection(self):
        d = core.DeviceInfo(mode="adb", serial="S1", product="a05ba")
        steps = {s.id: s for s in core.build_unlock_wizard(d)}
        adb = core.DeviceInfo(mode="adb")
        fb_locked = core.DeviceInfo(mode="fastboot", product="a05ba",
                                    unlocked=False)
        fb_other = core.DeviceInfo(mode="fastboot", product="other",
                                   unlocked=False)
        fb_open = core.DeviceInfo(mode="fastboot", product="a05ba",
                                  unlocked=True)
        none = core.DeviceInfo()
        self.assertIsNone(core.wizard_step_done(steps["factory-reset"], adb))
        self.assertFalse(core.wizard_step_done(steps["reboot"], adb))
        self.assertTrue(core.wizard_step_done(steps["reboot"], fb_locked))
        self.assertTrue(core.wizard_step_done(steps["product"], fb_locked))
        self.assertFalse(core.wizard_step_done(steps["product"], fb_other))
        self.assertFalse(core.wizard_step_done(steps["unlock"], fb_locked))
        self.assertTrue(core.wizard_step_done(steps["unlock"], fb_open))
        # Manual steps are never auto-detected.
        self.assertIsNone(core.wizard_step_done(steps["easyblu"], adb))
        self.assertIsNone(core.wizard_step_done(steps["done"], fb_open))


class AdbUnlockedDetectTest(unittest.TestCase):
    """Already-unlocked must be known in Android too, not only
    in fastboot, or the unlock wizard opens on an unlocked device."""

    def _detect(self, props):
        import subprocess as sp

        def runner(cmd):
            joined = " ".join(cmd)
            if cmd[0] == "fastboot":
                return sp.CompletedProcess(cmd, 0, "", "")
            if cmd[1:] == ["devices"]:
                return sp.CompletedProcess(
                    cmd, 0, "List of devices attached\nS1\tdevice\n", "")
            if "getprop" in joined:
                return sp.CompletedProcess(
                    cmd, 0, props.get(cmd[-1], "") + "\n", "")
            return sp.CompletedProcess(cmd, 0, "", "")
        return core.detect_device("adb", "fastboot", runner=runner)

    def test_flash_locked_zero_is_unlocked(self):
        info = self._detect({"ro.boot.flash.locked": "0",
                             "ro.product.model": "TAB-A05-BA1"})
        self.assertEqual(info.mode, "adb")
        self.assertIs(info.unlocked, True)
        self.assertEqual(core.unlock_status(info), "already")
        self.assertEqual(core.unlock_gate(info), "already")
        steps = core.build_unlock_wizard(info)
        self.assertEqual([s.id for s in steps], ["done"])
        self.assertTrue(all(s.action is None for s in steps))

    def test_flash_locked_one_is_locked(self):
        info = self._detect({"ro.boot.flash.locked": "1"})
        self.assertIs(info.unlocked, False)
        self.assertEqual(core.unlock_gate(info), "open")

    def test_fallback_props(self):
        self.assertIs(core.unlocked_from_props(
            {"ro.boot.vbmeta.device_state": "unlocked"}), True)
        self.assertIs(core.unlocked_from_props(
            {"ro.boot.verifiedbootstate": "orange"}), True)
        self.assertIs(core.unlocked_from_props(
            {"ro.boot.verifiedbootstate": "green"}), False)
        self.assertIsNone(core.unlocked_from_props({}))
        self.assertIsNone(core.unlocked_from_props(
            {"ro.boot.flash.locked": ""}))


class FirstInstallFixTest(unittest.TestCase):
    """2027-01-01 real run: fastboot reboot Protocol error rc=1 was
    judged a failure although the device booted, so app steps never
    ran; and first-install on an already-Mefes device was blocked."""

    def _proc(self, lines, rc):
        class P:
            stdout = iter(lines)
            def wait(self):
                return rc
        return P()

    def test_reboot_protocol_error_continues_to_boot_and_apps(self):
        steps = [
            core.Step("再起動", ["fastboot", "reboot"], kind="reboot"),
            core.Step("起動待ち", kind="boot_wait",
                      params={"clear_bcb": True, "timeout": 30}),
            core.Step("アプリをインストール",
                      ["adb", "install", "-r", "x.apk"],
                      optional=True, params={"app_id": "x"}),
        ]
        def popen(argv, **kw):
            if argv[0] == "fastboot":
                return self._proc(
                    ["Rebooting...\n",
                     "FAILED (Write to device failed "
                     "(usb_read failed: Protocol error))\n"], 1)
            return self._proc(["Success\n"], 0)
        import subprocess as sp
        def runner(cmd):
            if cmd[1:] == ["devices"]:
                return sp.CompletedProcess(cmd, 0, "List of devices attached\nS1\tdevice\n", "")
            return sp.CompletedProcess(cmd, 0, "1\n", "")
        events = []
        ok = core.execute_plan(
            steps, dry_run=False,
            on_event=lambda e: events.append(e),
            context={"adb": "adb", "serial": "S1", "popen": popen,
                     "runner": runner, "sleep": lambda s: None})
        self.assertTrue(ok)
        self.assertFalse(any(e.kind == "error" for e in events))
        self.assertTrue(any("起動するか確認" in e.message for e in events))
        self.assertTrue(any("アプリをインストール" in e.message
                            for e in events))

    def test_non_reboot_failure_still_fails(self):
        steps = [core.Step("system を書き込む",
                           ["fastboot", "flash", "system", "s.img"],
                           destructive=True)]
        # gate not passed -> blocked before popen; use plain cmd instead
        steps = [core.Step("何か", ["fastboot", "flash", "system", "s"])]
        ok = core.execute_plan(
            steps, dry_run=False,
            context={"popen": lambda argv, **kw: self._proc([], 1)})
        self.assertFalse(ok)

    def test_first_install_on_mefes_device_not_blocked(self):
        mefes = core.DeviceInfo(mode="adb", serial="S1",
                                model="Mefes vanilla", mefes_version="2.1")
        self.assertEqual(core.validate_install_choice(
            mefes, core.InstallOptions(profile="first", wipe=True)), [])

    def test_plan_reboot_step_kind(self):
        manifest = core.Manifest.load(HERE / "manifest.json")
        steps = core.build_plan(
            manifest, HERE,
            core.InstallOptions(profile="first", wipe=True))
        reboot = [s for s in steps if s.title == "再起動"]
        self.assertEqual(len(reboot), 1)
        self.assertEqual(reboot[0].kind, "reboot")
        kinds = [s.kind for s in steps]
        self.assertLess(kinds.index("reboot"), kinds.index("boot_wait"))


class RiskFixTest(unittest.TestCase):
    """Stall detection, per-user dirs, single instance, partial kinds."""

    def test_flash_stall_is_killed_with_guidance(self):
        import time as _time
        class Hang:
            stdout = iter(())
            terminated = False
            def wait(self, timeout=None):
                return -15
            def terminate(self):
                Hang.terminated = True
        # stdout that never yields: reader thread blocks on it.
        class HangOut:
            def __iter__(self):
                while True:
                    _time.sleep(10)
                    yield "x\n"
        proc = Hang(); proc.stdout = HangOut()
        events = []
        started = _time.monotonic()
        ok = core.execute_plan(
            [core.Step("system を書き込む",
                       ["fastboot", "flash", "system", "s.img"])],
            dry_run=False,
            on_event=lambda e: events.append(e),
            context={"popen": lambda argv, **kw: proc,
                     "stall_timeout": 0.3, "step_timeout": 30})
        self.assertFalse(ok)
        self.assertLess(_time.monotonic() - started, 5)
        self.assertTrue(Hang.terminated)
        self.assertTrue(any("進まなかった" in e.message
                            and "もう一度実行" in e.message
                            for e in events))

    def test_cancel_kills_non_destructive_step(self):
        import time as _time
        class HangOut:
            def __iter__(self):
                while True:
                    _time.sleep(10)
                    yield "x\n"
        class P:
            stdout = HangOut()
            def wait(self, timeout=None):
                return -15
            def terminate(self):
                pass
        ok = core.execute_plan(
            [core.Step("アプリ", ["adb", "install", "x.apk"],
                       optional=True, params={"app_id": "x"})],
            dry_run=False, should_cancel=lambda: True,
            context={"popen": lambda argv, **kw: P()})
        self.assertFalse(ok)

    def test_state_and_apk_dirs_are_per_user(self):
        win = core.default_state_dir(
            platform="win32", home=Path("C:/Users/u"),
            environ={"LOCALAPPDATA": "C:/Users/u/AppData/Local"})
        self.assertEqual(win, Path("C:/Users/u/AppData/Local/Mefes"))
        self.assertEqual(
            core.default_apk_cache_dir(
                platform="win32", home=Path("C:/Users/u"),
                environ={"LOCALAPPDATA": "C:/Users/u/AppData/Local"}),
            Path("C:/Users/u/AppData/Local/Mefes/apps"))
        linux = core.default_state_dir(
            platform="linux", home=Path("/home/u"), environ={})
        self.assertEqual(linux, Path("/home/u/.local/state/Mefes"))
        self.assertEqual(core.journal_path(state_dir=win),
                         win / core.JOURNAL_NAME)

    def test_single_instance_lock(self):
        with tempfile.TemporaryDirectory() as td:
            a = core.SingleInstanceLock(Path(td))
            b = core.SingleInstanceLock(Path(td))
            self.assertTrue(a.acquire())
            self.assertFalse(b.acquire())
            a.release()
            self.assertTrue(b.acquire())
            b.release()

    def test_journal_records_root_choice(self):
        m = core.Manifest.load(HERE / "manifest.json")
        with tempfile.TemporaryDirectory() as td:
            jp = core.journal_path(state_dir=Path(td))
            data = core.start_journal(
                jp, m, core.InstallOptions(profile="first", wipe=True,
                                           root_magisk=True),
                ["firefox"], total_steps=3)
            self.assertTrue(data["root_magisk"])
            self.assertIsNotNone(core.incomplete_journal(
                state_dir=Path(td)))

    def test_partial_root_is_not_reported_as_app(self):
        steps = [core.Step("root化する (Magisk・任意)",
                           kind="root_patch", optional=True)]
        ctx = {"root_runner": lambda emit: False}
        events = []
        ok = core.execute_plan(steps, dry_run=False, context=ctx,
                               on_event=lambda e: events.append(e))
        self.assertTrue(ok)
        self.assertEqual(ctx["partial_details"][0]["kind"], "root_patch")
        self.assertTrue(any("root化だけ失敗" in e.message
                            for e in events))
        self.assertFalse(any("任意アプリ" in e.message for e in events))
