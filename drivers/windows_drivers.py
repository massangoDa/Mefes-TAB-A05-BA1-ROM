"""Windows USB driver detection and automatic installation.

Device personalities of TAB-A05-BA1 (measured on Linux):
  0E8D:0003  BROM            (serial VCOM)
  0E8D:2000  Preloader       (serial VCOM, ~3s window)
  0E8D:2001  DA              (serial VCOM)
  0E8D:2008  Android (stock) (adb composite)
  0E8D:201C  Android / lk fastboot (adb composite / bootloader)
  0E8D:20FF  off-mode charge / preloader variant

What Windows needs:
- Preloader/BROM: MediaTek VCOM driver.  A Microsoft-signed package
  (3.0.1504.0) is on the Microsoft Update Catalog; we fetch that .cab
  from Microsoft, verify SHA-256, expand, and pnputil it in.
- adb/fastboot (201C): WinUSB binding with the Android device
  interface GUID.  Google's android_winusb.inf only lists VID_18D1,
  so pnputil /add-driver alone stages it but does not bind 0E8D:201C.
  The known manual route for this tablet family is Device Manager ->
  "Android" -> Update driver -> pick "Android Bootloader Interface"
  from the Google INF and accept the warning.  Programmatically we
  attempt the same force-bind via
  UpdateDriverForPlugAndPlayDevicesW(INSTALLFLAG_FORCE).  That call
  is UNPROVEN on Windows 11 for this device; if it fails, the
  installer must show the manual steps instead of pretending success.
  We never edit the INF (breaks its catalog signature) and never ask
  the user to disable driver signature enforcement or use Zadig.

Memory integrity (HVCI) blocks the VCOM driver: usb2ser.sys
(3.0.1504.0, 2016) is Microsoft-signed but not HVCI-compatible, so
with memory integrity on, Windows 11 Code Integrity refuses to load
it (event 3111; seen on a real machine 2027-01-01).  No signed,
HVCI-compatible replacement is publicly available (MediaTek's own
distribution is login-gated), so the installer only detects this
and explains it -- it must NEVER turn memory integrity off itself.

Driver installation needs administrator rights; the installer
relaunches only the driver step elevated (UAC prompt), the main
installer stays unelevated.
"""
from __future__ import annotations

import re
import subprocess

import hidden_process
from dataclasses import dataclass, field
from pathlib import Path

from . import artifacts

MTK_VID = "0E8D"
KNOWN_PIDS = {
    "0003": "brom",
    "2000": "preloader",
    "2001": "da",
    "2008": "android",
    "201C": "android-or-fastboot",
    "20FF": "off-charge",
}
# Android WinUSB device interface GUID from android_winusb.inf.
ANDROID_INTERFACE_GUID = "{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}"


@dataclass
class WindowsDevice:
    instance_id: str = ""
    description: str = ""
    hardware_ids: list[str] = field(default_factory=list)
    problem_code: str = ""
    driver_name: str = ""

    @property
    def vid_pid(self) -> tuple[str, str] | None:
        for hid in self.hardware_ids:
            m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})",
                          hid.upper())
            if m:
                return m.group(1), m.group(2)
        return None

    @property
    def is_target(self) -> bool:
        vp = self.vid_pid
        return bool(vp and vp[0] == MTK_VID and vp[1] in KNOWN_PIDS)

    @property
    def needs_driver(self) -> bool:
        # Problem code 28 = drivers not installed.  Empty/0 with a
        # driver name means bound.
        return self.problem_code not in ("", "0") or not self.driver_name


def parse_pnputil_devices(text: str) -> list[WindowsDevice]:
    """Parse `pnputil /enum-devices /connected /deviceids` output.

    Field labels are localized on Japanese Windows, so match on the
    value shapes (instance IDs, USB\\VID_..) rather than label text
    where possible, with English/Japanese labels as a bonus.
    """
    devices: list[WindowsDevice] = []
    current: WindowsDevice | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^(Instance ID|インスタンス ID)\s*:", line):
            if current is not None:
                devices.append(current)
            current = WindowsDevice(instance_id=line.split(":", 1)[1].strip())
            continue
        if current is None:
            # Some locales/versions omit the label; an instance path
            # like USB\VID_0E8D&PID_201C\... starts a block.
            if re.match(r"^USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}\\",
                        line.upper()):
                current = WindowsDevice(instance_id=line)
            else:
                continue
        upper = line.upper()
        if "USB\\VID_" in upper:
            for hid in re.findall(r"USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}"
                                  r"(?:&MI_[0-9A-F]{2})?", upper):
                if hid not in current.hardware_ids:
                    current.hardware_ids.append(hid)
        m = re.search(r"(?:Problem Code|問題コード)\s*:\s*(\d+)", line)
        if m:
            current.problem_code = m.group(1)
        m = re.search(r"(?:Driver Name|ドライバー名)\s*:\s*(\S+)", line)
        if m:
            current.driver_name = m.group(1)
        m = re.search(r"(?:Device Description|デバイスの説明)\s*:\s*(.+)",
                      line)
        if m:
            current.description = m.group(1).strip()
    if current is not None:
        devices.append(current)
    return devices


def enum_connected_devices(runner=None) -> list[WindowsDevice]:
    run = runner or hidden_process.run
    result = run(["pnputil", "/enum-devices", "/connected", "/deviceids"],
                 capture_output=True, text=True, encoding="cp932", errors="replace", timeout=60)
    return parse_pnputil_devices(result.stdout or "")


@dataclass
class DriverStep:
    title: str
    argv: list[str]
    needs_admin: bool = True
    note: str = ""


def driver_install_plan(cache_dir: Path) -> list[DriverStep]:
    """Commands the elevated helper runs, in order.  Fetching happens
    unelevated beforehand; only pnputil/force-bind need admin."""
    mtk_dir = cache_dir / "mtk-vcom-driver-3.0.1504.0"
    google_inf = (cache_dir / "google-usb-driver-r13" / "usb_driver"
                  / "android_winusb.inf")
    return [
        DriverStep(
            "MediaTek VCOMドライバを導入 (preloader/BROM用)",
            ["pnputil", "/add-driver", str(mtk_dir / "cdc-acm.inf"),
             "/install"],
            note="Microsoft Update Catalog署名パッケージ"),
        DriverStep(
            "Google USBドライバを登録 (adb/fastboot用WinUSB)",
            ["pnputil", "/add-driver", str(google_inf), "/install"],
            note="VID_18D1用。0E8D:201Cへの紐付けは次の強制バインド"),
        DriverStep(
            "0E8D:201CへAndroid Bootloader Interfaceを強制バインド",
            ["<UpdateDriverForPlugAndPlayDevicesW>",
             r"USB\VID_0E8D&PID_201C", str(google_inf)],
            note="Windows 11実機未検証。失敗時は手動手順を表示"),
        DriverStep(
            "デバイスを再スキャン",
            ["pnputil", "/scan-devices"]),
    ]


def fetch_driver_packages(cache_dir: Path, opener=None,
                          runner=None) -> dict[str, Path]:
    """Unelevated: fetch+verify both driver packages into cache."""
    return {
        "mtk-vcom": artifacts.ensure_artifact(
            artifacts.ARTIFACTS["mtk-vcom-driver"], cache_dir,
            opener=opener, runner=runner),
        "google-usb": artifacts.ensure_artifact(
            artifacts.ARTIFACTS["google-usb-driver"], cache_dir,
            opener=opener, runner=runner),
    }


def is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated(argv: list[str]) -> bool:
    """Relaunch this program elevated for the driver step only.

    Returns False if the UAC prompt was declined.  Windows only;
    raises elsewhere so dry-runs do not fake it.
    """
    import ctypes
    import sys
    params = subprocess.list2cmdline(argv)
    rc = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, params, None, 1)
    return rc > 32


def force_bind_google_inf(hardware_id: str, inf_path: Path) -> tuple[bool, int]:
    """UpdateDriverForPlugAndPlayDevicesW with INSTALLFLAG_FORCE.

    UNPROVEN for 0E8D:201C on Windows 11.  Returns (ok, win32_error).
    ERROR_NO_SUCH_DEVINST (0xE000020B signed) means the device is not
    currently plugged in in that mode.
    """
    import ctypes
    INSTALLFLAG_FORCE = 0x1
    INSTALLFLAG_NONINTERACTIVE = 0x4
    reboot = ctypes.c_bool(False)
    ok = ctypes.windll.newdev.UpdateDriverForPlugAndPlayDevicesW(
        None, hardware_id, str(inf_path),
        INSTALLFLAG_FORCE | INSTALLFLAG_NONINTERACTIVE,
        ctypes.byref(reboot))
    return bool(ok), (0 if ok else ctypes.get_last_error())


# Shown before installing when HVCI is on, and after a failed bind
# as a possible cause.  Short on purpose; every line flush-left so
# the GUI log filter keeps it.
HVCI_GUIDANCE_JA = """\
メモリ整合性（HVCI）が有効なWindowsでは、MediaTekドライバ（usb2ser.sys）がブロックされ、導入しても読み込めません。
一時的に切る場合：Windowsセキュリティ → デバイスセキュリティ → コア分離 → メモリ整合性をオフ → 再起動
切っている間はセキュリティが下がります。終わったら同じ場所で必ずオンに戻し、再起動してください。
切らずに済ませたい場合はLinux版で実行してください。"""

HVCI_POSSIBILITY_JA = (
    "ドライバが当たらない場合は、メモリ整合性（HVCI）が"
    "原因の可能性があります。\n" + HVCI_GUIDANCE_JA)

_HVCI_REGISTRY_KEY = (
    r"SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios"
    r"\HypervisorEnforcedCodeIntegrity")


def _read_hvci_enabled_value():
    """Registry Enabled DWORD for HVCI, or None if not present."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            _HVCI_REGISTRY_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "Enabled")
    except OSError:
        return None
    return value


def memory_integrity_enabled(reader=None):
    """True/False if HVCI is configured on/off, None if unknown.

    Reads HKLM\\...\\HypervisorEnforcedCodeIntegrity\\Enabled, the
    value the Windows Security memory-integrity toggle sets.
    A missing key/value, a non-Windows host, or any read error is
    None (unknown), never a guess.  Read-only: this never writes
    the registry or changes the setting.  Enabled is the configured
    state; a toggle still waiting for a reboot is not distinguished
    from the running state, which is why a failed bind also shows
    the guidance as a possibility.
    """
    read = reader or _read_hvci_enabled_value
    try:
        value = read()
    except Exception:
        return None
    if value is None:
        return None
    return bool(value)


MANUAL_FALLBACK_JA = """\
自動でドライバを紐付けられませんでした。手動で一度だけ設定してください。
1. 端末をfastbootモードにしてPCに接続する
2. デバイスマネージャーを開く (Win+X → デバイスマネージャー)
3. 「ほかのデバイス」→「Android」を右クリック →「ドライバーの更新」
4. 「コンピューターを参照してドライバーを検索」
   →「コンピューター上の利用可能なドライバーを選択します」
5. 「Android Phone」→「Android Bootloader Interface」を選んで次へ
6. 警告が出たら「はい」
終わったらインストーラーが自動で端末を探します。
ドライバー署名の無効化やZadigでの差し替えは不要です。"""
