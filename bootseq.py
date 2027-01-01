"""Preloader bootseq: enter lk fastboot without USB debugging.

TAB-A05-BA1 (BOOTLOADER-ENTRY.md, 2026-12-31): power off, plug USB,
and during the ~3 s window where the MediaTek preloader appears as a
virtual COM port (VID 0E8D, PID 2000), send ASCII "FASTBOOT" at
115200 bps.  lk then starts fastboot.  Proven on this device family
(note report 2026-12-22; Neo verified, Next reported working).

Stdlib only: termios on Linux, Win32 CreateFile/DCB via ctypes on
Windows (the MediaTek VCOM driver provides the COM port there).
No pyserial dependency.
"""
from __future__ import annotations

import glob
import os
import re
import sys
from pathlib import Path


MTK_VID = "0e8d"
PRELOADER_PIDS = ("2000", "20ff")


def _linux_ports() -> list[str]:
    ports = []
    for dev in sorted(glob.glob("/dev/ttyACM*")):
        name = Path(dev).name
        sysfs = Path("/sys/class/tty") / name / "device"
        try:
            # Walk up to the USB device holding idVendor/idProduct.
            node = sysfs.resolve()
            for parent in [node, *node.parents]:
                vid = parent / "idVendor"
                pid = parent / "idProduct"
                if vid.is_file() and pid.is_file():
                    if (vid.read_text().strip().lower() == MTK_VID
                            and pid.read_text().strip().lower()
                            in PRELOADER_PIDS):
                        ports.append(dev)
                    break
        except OSError:
            continue
    return ports


def _windows_preloader_instances():
    """(port_name or None) per preloader USB instance, via registry.

    Fast (sub-ms) unlike a PowerShell PnP query, which takes seconds
    per call and cannot catch the ~3 s preloader window when polled
    (2027-01-01 Windows: device sat on the charging screen while the
    GUI kept waiting).  An instance with no PortName has no VCOM
    driver bound.
    """
    import winreg
    found = []
    for pid in PRELOADER_PIDS:
        base = (r"SYSTEM\CurrentControlSet\Enum\USB"
                rf"\VID_{MTK_VID.upper()}&PID_{pid.upper()}")
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
        except OSError:
            continue
        with key:
            i = 0
            while True:
                try:
                    inst = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                port = None
                try:
                    with winreg.OpenKey(
                            key, inst + r"\Device Parameters") as dp:
                        port, _ = winreg.QueryValueEx(dp, "PortName")
                except OSError:
                    pass
                found.append(port)
    return found


def _windows_present_com_ports() -> set[str]:
    """COM ports that exist right now (SERIALCOMM is live, Enum is not).

    HKLM\\...\\Enum\\USB keeps phantom instances after unplug, with
    their PortName.  HARDWARE\\DEVICEMAP\\SERIALCOMM only lists ports
    present now, so intersect the two.
    """
    import winreg
    present = set()
    try:
        with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            i = 0
            while True:
                try:
                    _name, value, _type = winreg.EnumValue(key, i)
                except OSError:
                    break
                i += 1
                if isinstance(value, str):
                    present.add(value.upper())
    except OSError:
        pass
    return present


def _port_sort_key(p: str):
    m = re.search(r"\d+", p or "")
    return int(m.group()) if m else 1 << 30


def _windows_ports(runner=None) -> list[str]:
    """COM ports of MediaTek preloader devices present now."""
    try:
        present = _windows_present_com_ports()
        ports = [p for p in _windows_preloader_instances()
                 if p and p.upper() in present]
    except Exception:
        ports = []
    return sorted(set(ports), key=_port_sort_key)


def preloader_without_driver() -> bool:
    """Preloader device present on Windows but no VCOM driver bound."""
    if not sys.platform.startswith("win"):
        return False
    try:
        inst = _windows_preloader_instances()
    except Exception:
        return False
    return bool(inst) and not any(inst)


def find_preloader_ports(runner=None) -> list[str]:
    if sys.platform.startswith("win"):
        return _windows_ports(runner=runner)
    return _linux_ports()


def _send_linux(port: str, payload: bytes) -> bool:
    import termios
    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0
        attrs[1] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] = 0
        attrs[4] = termios.B115200
        attrs[5] = termios.B115200
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        view = memoryview(payload)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                return False
            view = view[n:]
        termios.tcdrain(fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _send_windows(port: str, payload: bytes) -> bool:
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateFileW(
        "\\\\.\\" + port, 0xC0000000, 0, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value or not handle:
        return False
    try:
        class DCB(ctypes.Structure):
            _fields_ = [("DCBlength", wintypes.DWORD),
                        ("BaudRate", wintypes.DWORD),
                        ("fBinary", wintypes.DWORD, 1),
                        ("fParity", wintypes.DWORD, 1),
                        ("fOutxCtsFlow", wintypes.DWORD, 1),
                        ("fOutxDsrFlow", wintypes.DWORD, 1),
                        ("fDtrControl", wintypes.DWORD, 2),
                        ("fDsrSensitivity", wintypes.DWORD, 1),
                        ("fTXContinueOnXoff", wintypes.DWORD, 1),
                        ("fOutX", wintypes.DWORD, 1),
                        ("fInX", wintypes.DWORD, 1),
                        ("fErrorChar", wintypes.DWORD, 1),
                        ("fNull", wintypes.DWORD, 1),
                        ("fRtsControl", wintypes.DWORD, 2),
                        ("fAbortOnError", wintypes.DWORD, 1),
                        ("fDummy2", wintypes.DWORD, 17),
                        ("wReserved", wintypes.WORD),
                        ("XonLim", wintypes.WORD),
                        ("XoffLim", wintypes.WORD),
                        ("ByteSize", wintypes.BYTE),
                        ("Parity", wintypes.BYTE),
                        ("StopBits", wintypes.BYTE),
                        ("XonChar", ctypes.c_char),
                        ("XoffChar", ctypes.c_char),
                        ("ErrorChar", ctypes.c_char),
                        ("EofChar", ctypes.c_char),
                        ("EvtChar", ctypes.c_char),
                        ("wReserved1", wintypes.WORD)]
        dcb = DCB()
        dcb.DCBlength = ctypes.sizeof(DCB)
        if not kernel32.GetCommState(handle, ctypes.byref(dcb)):
            return False
        dcb.BaudRate = 115200
        dcb.ByteSize = 8
        dcb.Parity = 0
        dcb.StopBits = 0
        dcb.fOutxCtsFlow = 0
        dcb.fOutxDsrFlow = 0
        dcb.fDsrSensitivity = 0
        dcb.fOutX = 0
        dcb.fInX = 0
        dcb.fDtrControl = 1  # DTR_CONTROL_ENABLE
        dcb.fRtsControl = 1  # RTS_CONTROL_ENABLE
        if not kernel32.SetCommState(handle, ctypes.byref(dcb)):
            return False

        class COMMTIMEOUTS(ctypes.Structure):
            _fields_ = [("ReadIntervalTimeout", wintypes.DWORD),
                        ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
                        ("ReadTotalTimeoutConstant", wintypes.DWORD),
                        ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
                        ("WriteTotalTimeoutConstant", wintypes.DWORD)]
        timeouts = COMMTIMEOUTS(0, 0, 0, 0, 500)
        kernel32.SetCommTimeouts(handle, ctypes.byref(timeouts))
        written = wintypes.DWORD(0)
        ok = kernel32.WriteFile(handle, payload, len(payload),
                                ctypes.byref(written), None)
        return bool(ok) and written.value == len(payload)
    finally:
        kernel32.CloseHandle(handle)


def send_fastboot(port: str) -> bool:
    """Send the bootseq string once.  Caller repeats during the
    ~3 s preloader window; success is judged by fastboot appearing,
    not by a serial reply."""
    if sys.platform.startswith("win"):
        return _send_windows(port, b"FASTBOOT")
    return _send_linux(port, b"FASTBOOT")
