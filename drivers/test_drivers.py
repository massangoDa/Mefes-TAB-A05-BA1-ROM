"""Mock tests for drivers/ — no device, no admin, no network."""
import hashlib
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from drivers import artifacts, linux_udev, platform_support, windows_drivers


def make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class ArtifactTests(unittest.TestCase):
    def fake_artifact(self, payload: bytes) -> artifacts.Artifact:
        return artifacts.Artifact(
            name="fake", version="1.0", url="https://example.invalid/x.zip",
            sha256=hashlib.sha256(payload).hexdigest(), size=len(payload),
            kind="zip", expect_dir="platform-tools")

    def test_pinned_artifacts_are_official_and_hashed(self):
        for art in artifacts.ARTIFACTS.values():
            self.assertTrue(
                art.url.startswith("https://dl.google.com/")
                or art.url.startswith(
                    "https://catalog.s.download.windowsupdate.com/"),
                art.url)
            self.assertRegex(art.sha256, r"^[0-9a-f]{64}$")
            self.assertGreater(art.size, 0)

    def test_download_verify_and_extract(self):
        payload = make_zip({"platform-tools/adb": b"#!/bin/sh\n",
                            "platform-tools/fastboot": b"#!/bin/sh\n"})
        art = self.fake_artifact(payload)
        with tempfile.TemporaryDirectory() as td:
            out = artifacts.ensure_artifact(
                art, Path(td),
                opener=lambda url: FakeResponse(payload))
            self.assertTrue((out / "platform-tools" / "adb").is_file())
            # Second call uses cache, opener must not be called.
            def boom(url):
                raise AssertionError("network on cache hit")
            out2 = artifacts.ensure_artifact(art, Path(td), opener=boom)
            self.assertEqual(out, out2)

    def test_download_mismatch_discarded(self):
        payload = make_zip({"platform-tools/adb": b"x"})
        art = self.fake_artifact(payload)
        bad = payload[:-1] + b"y"
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                artifacts.ensure_artifact(
                    art, Path(td),
                    opener=lambda url: FakeResponse(bad))
            self.assertFalse(list(Path(td).glob("*.part")))

    def test_zip_traversal_rejected(self):
        payload = make_zip({"../evil": b"x"})
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "x.zip"
            zp.write_bytes(payload)
            with self.assertRaises(ValueError):
                artifacts.safe_extract_zip(zp, Path(td) / "out")

    def test_cache_dir_per_os(self):
        win = artifacts.cache_dir_for(
            "windows", environ={"LOCALAPPDATA": r"C:\Users\a\AppData\Local"},
            home=Path("/home/a"))
        self.assertTrue(str(win).endswith("Mefes/cache")
                        or str(win).endswith(r"Mefes\cache"))
        lin = artifacts.cache_dir_for("linux", environ={},
                                      home=Path("/home/a"))
        self.assertEqual(lin, Path("/home/a/.cache/mefes"))


class PlatformTests(unittest.TestCase):
    def test_detect_os(self):
        self.assertEqual(platform_support.detect_os("win32"), "windows")
        self.assertEqual(platform_support.detect_os("linux"), "linux")
        self.assertEqual(platform_support.detect_os("darwin"), "unsupported")

    def test_tool_filename(self):
        self.assertEqual(
            platform_support.tool_filename("adb", "windows"), "adb.exe")
        self.assertEqual(
            platform_support.tool_filename("adb", "linux"), "adb")

    def test_find_tools_prefers_cache(self):
        with tempfile.TemporaryDirectory() as td:
            base, cache = Path(td) / "base", Path(td) / "cache"
            tool_dir = (cache / "platform-tools-linux-37.0.1"
                        / "platform-tools")
            tool_dir.mkdir(parents=True)
            (tool_dir / "adb").write_bytes(b"x")
            (tool_dir / "fastboot").write_bytes(b"x")
            tools = platform_support.find_tools(
                "linux", base, cache, which=lambda n: None)
            self.assertEqual(tools["adb"], tool_dir / "adb")
            self.assertEqual(tools["fastboot"], tool_dir / "fastboot")

    def test_arch_supported(self):
        self.assertTrue(platform_support.arch_supported("windows", "AMD64"))
        self.assertFalse(platform_support.arch_supported("windows", "ARM64"))
        self.assertFalse(platform_support.arch_supported("linux", "aarch64"))


PNPUTIL_SAMPLE = """\
Microsoft PnP Utility

Instance ID:                USB\\VID_0E8D&PID_201C\\0123456789ABCDEF
Device Description:         Android
Class Name:                 Unknown
Manufacturer Name:          Unknown
Status:                     Problem
Problem Code:               28 (0x1C)
Driver Name:                oem42.inf
Hardware IDs:               USB\\VID_0E8D&PID_201C&REV_0100
                            USB\\VID_0E8D&PID_201C

Instance ID:                USB\\VID_18D1&PID_4EE7\\XYZ
Device Description:         Android Composite ADB Interface
Status:                     Started
Driver Name:                oem7.inf
Hardware IDs:               USB\\VID_18D1&PID_4EE7
"""


class WindowsTests(unittest.TestCase):
    def test_parse_pnputil(self):
        devices = windows_drivers.parse_pnputil_devices(PNPUTIL_SAMPLE)
        self.assertEqual(len(devices), 2)
        target = devices[0]
        self.assertTrue(target.is_target)
        self.assertEqual(target.vid_pid, ("0E8D", "201C"))
        self.assertEqual(target.problem_code, "28")
        self.assertTrue(target.needs_driver)
        self.assertFalse(devices[1].is_target)

    def test_driver_plan_order_and_admin(self):
        plan = windows_drivers.driver_install_plan(Path("/cache"))
        titles = [s.title for s in plan]
        self.assertIn("VCOM", titles[0])
        self.assertTrue(all(s.needs_admin for s in plan))
        flat = " ".join(" ".join(s.argv) for s in plan)
        self.assertIn("cdc-acm.inf", flat)
        self.assertIn("android_winusb.inf", flat)
        self.assertIn(r"USB\VID_0E8D&PID_201C", flat)
        # Never weaken signature enforcement.
        self.assertNotIn("testsigning", flat)
        self.assertNotIn("bcdedit", flat)

    def test_memory_integrity_detection(self):
        check = windows_drivers.memory_integrity_enabled
        self.assertIs(check(reader=lambda: 1), True)
        self.assertIs(check(reader=lambda: 0), False)
        self.assertIsNone(check(reader=lambda: None))

        def boom():
            raise OSError("no registry")
        self.assertIsNone(check(reader=boom))
        # Off Windows (the test host) the real reader is unknown
        # and must not raise.
        if not sys.platform.startswith("win"):
            self.assertIsNone(check())

    def test_hvci_guidance_content(self):
        text = windows_drivers.HVCI_GUIDANCE_JA
        for part in ("メモリ整合性", "usb2ser.sys",
                     "Windowsセキュリティ", "デバイスセキュリティ",
                     "コア分離", "オフ", "再起動",
                     "セキュリティが下がります", "必ずオンに戻し",
                     "Linux版"):
            self.assertIn(part, text)
        self.assertIn("可能性", windows_drivers.HVCI_POSSIBILITY_JA)
        self.assertIn(text, windows_drivers.HVCI_POSSIBILITY_JA)

    def test_never_disables_memory_integrity(self):
        # Detection + guidance only: no registry writes, no
        # boot-config weakening anywhere in the module.
        src = Path(windows_drivers.__file__).read_text(
            encoding="utf-8")
        for forbidden in ("SetValueEx", "CreateKey", "DeleteValue",
                          "bcdedit", "testsigning"):
            self.assertNotIn(forbidden, src)


class LinuxTests(unittest.TestCase):
    def test_rules_content(self):
        rules = linux_udev.render_udev_rules()
        for pid in linux_udev.MTK_PIDS:
            self.assertIn(f'ATTR{{idProduct}}=="{pid}"', rules)
        self.assertIn('GROUP="plugdev"', rules)
        self.assertIn('TAG+="uaccess"', rules)
        self.assertIn("ID_MM_DEVICE_IGNORE", rules)
        self.assertNotIn('MODE="0666"', rules)

    def test_status_and_plan(self):
        with tempfile.TemporaryDirectory() as td:
            rules = Path(td) / "51-mefes-android.rules"
            status = linux_udev.check_status(
                rules, username="mass", groups_of=lambda u: [])
            self.assertFalse(status.ok)
            rules.write_text(linux_udev.render_udev_rules())
            status = linux_udev.check_status(
                rules, username="mass", groups_of=lambda u: ["plugdev"])
            self.assertTrue(status.ok)
            self.assertTrue(status.in_plugdev)
        plan = linux_udev.install_plan("mass")
        self.assertEqual(plan[0][0], "install")
        self.assertTrue(any("udevadm" in a[0] for a in plan))
        self.assertTrue(any(a[:3] == ["usermod", "-aG", "plugdev"]
                            for a in plan))

    def test_install_rules_mocked(self):
        calls = []

        class R:
            returncode = 0
            stderr = ""

        def fake_run(argv, capture_output, text):
            calls.append(argv)
            return R()

        log = linux_udev.install_rules(
            "mass", runner=fake_run,
            which=lambda n: "/usr/bin/pkexec" if n == "pkexec" else None)
        self.assertTrue(all(c[0] == "pkexec" for c in calls))
        self.assertEqual(len(calls), 4)
        self.assertTrue(log)


if __name__ == "__main__":
    unittest.main()
