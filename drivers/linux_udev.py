"""Linux USB permission setup via udev rules.

No kernel driver install is needed on Linux (cdc_acm/usbfs are in
tree); the only gap is device-node permission for adb/fastboot and
the preloader serial port.  We install one rules file with sudo/pkexec
once, then everything runs as the normal user.  Never run the whole
installer as root.
"""
from __future__ import annotations

try:
    import grp  # POSIX only; module is imported on Windows too
except ImportError:
    grp = None
import os

import hidden_process
from dataclasses import dataclass
from pathlib import Path

RULES_FILENAME = "51-mefes-android.rules"
RULES_PATH = Path("/etc/udev/rules.d") / RULES_FILENAME

# TAB-A05-BA1 personalities (measured) + Google fastboot/adb IDs.
MTK_PIDS = ("0003", "2000", "2001", "2008", "201c", "20ff")


def render_udev_rules() -> str:
    lines = [
        "# Mefes Installer: TAB-A05-BA1 (MediaTek) + Android fastboot/adb",
        "# Installed once with sudo; the installer itself runs as user.",
    ]
    for pid in MTK_PIDS:
        lines.append(
            f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="0e8d", '
            f'ATTR{{idProduct}}=="{pid}", MODE="0660", GROUP="plugdev", '
            f'TAG+="uaccess", ENV{{ID_MM_DEVICE_IGNORE}}="1"')
    # Preloader/BROM also appear as ttyACM serial ports.
    lines.append(
        'SUBSYSTEM=="tty", ATTRS{idVendor}=="0e8d", MODE="0660", '
        'GROUP="plugdev", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"')
    # Generic Android bootloader/adb (Google VID) for completeness.
    lines.append(
        'SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", MODE="0660", '
        'GROUP="plugdev", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"')
    return "\n".join(lines) + "\n"


@dataclass
class LinuxUsbStatus:
    rules_installed: bool
    rules_current: bool
    in_plugdev: bool
    plugdev_exists: bool
    needs_relogin: bool

    @property
    def ok(self) -> bool:
        # uaccess (systemd-logind) grants the seated user access even
        # without plugdev membership on most desktop distros.
        return self.rules_current


def check_status(rules_path: Path = RULES_PATH, username: str | None = None,
                 groups_of=None) -> LinuxUsbStatus:
    installed = rules_path.is_file()
    current = installed and rules_path.read_text(
        encoding="utf-8", errors="replace") == render_udev_rules()
    try:
        if grp is None:
            raise KeyError("grp unavailable")
        plugdev = grp.getgrnam("plugdev")
        plugdev_exists = True
        members = set(plugdev.gr_mem)
    except KeyError:
        plugdev_exists = False
        members = set()
    user = username or os.environ.get("USER", "")
    if groups_of is not None:
        in_plugdev = "plugdev" in groups_of(user)
    else:
        in_plugdev = user in members
    return LinuxUsbStatus(
        rules_installed=installed,
        rules_current=current,
        in_plugdev=in_plugdev,
        plugdev_exists=plugdev_exists,
        needs_relogin=bool(plugdev_exists and not in_plugdev),
    )


def install_plan(username: str) -> list[list[str]]:
    """Privileged commands, run via pkexec if available else sudo.

    Kept as data so the GUI can show exactly what will run and tests
    can assert on it without executing anything.
    """
    return [
        ["install", "-m", "0644", "<generated-rules>", str(RULES_PATH)],
        ["udevadm", "control", "--reload-rules"],
        ["udevadm", "trigger", "--subsystem-match=usb"],
        ["usermod", "-aG", "plugdev", username],
    ]


def install_rules(username: str, runner=None, which=None) -> list[str]:
    """Install rules + reload + plugdev membership.  Returns log lines.

    Uses pkexec (graphical prompt) when present, else sudo.  The
    generated rules are written to a temp file first; only the four
    commands in install_plan run privileged.
    """
    import shutil
    import tempfile
    run = runner or hidden_process.run
    find = which or shutil.which
    escalate = ["pkexec"] if find("pkexec") else ["sudo"]
    with tempfile.NamedTemporaryFile(
            "w", suffix=".rules", delete=False, encoding="utf-8") as f:
        f.write(render_udev_rules())
        tmp = f.name
    log = []
    try:
        for argv in install_plan(username):
            argv = [tmp if a == "<generated-rules>" else a for a in argv]
            # usermod fails if plugdev does not exist (some distros);
            # uaccess still covers the seated user, so warn, not fail.
            result = run(escalate + argv, capture_output=True, text=True)
            log.append(f"$ {' '.join(escalate + argv)} -> {result.returncode}")
            if result.returncode != 0 and argv[0] != "usermod":
                raise RuntimeError(
                    f"{argv[0]} failed: {result.stderr.strip()}")
    finally:
        os.unlink(tmp)
    log.append("udevルールを入れました。端末を抜き差ししてください。"
               "plugdevグループは再ログイン後に効きます "
               "(uaccessが効く環境では再ログインなしでも使えます)。")
    return log
