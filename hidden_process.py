"""Run child processes without flashing a console window on Windows.

The GUI is built with PyInstaller console=False, so it has no console
of its own.  Every console child (adb, fastboot, pnputil, expand...)
would otherwise open a fresh black console window -- and device
detection polls every 2 seconds, so the windows kept popping up.
CREATE_NO_WINDOW suppresses that; output still goes through pipes.

Anything that must be seen (the UAC elevation prompt) does not go
through here.
"""
from __future__ import annotations

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000


def no_window_kwargs(os_name: str | None = None) -> dict:
    """creationflags kwarg for subprocess on Windows, empty elsewhere."""
    if (os_name or os.name) == "nt":
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


def _defaults(kwargs):
    if os.name == "nt":
        kwargs.setdefault("creationflags", CREATE_NO_WINDOW)
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    if kwargs.get("text") or kwargs.get("universal_newlines"):
        # adb/fastboot emit UTF-8; locale decode (cp932) can raise
        # UnicodeDecodeError mid-stream and kill the worker thread.
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    return kwargs


def run(cmd, **kwargs):
    """subprocess.run with no console window on Windows."""
    return subprocess.run(cmd, **_defaults(kwargs))


def popen(cmd, **kwargs):
    """subprocess.Popen with no console window on Windows."""
    return subprocess.Popen(cmd, **_defaults(kwargs))
