"""Windows sign-in auto-start management for OpenHive (HKCU Run key + StartupApproved).

Starts OpenHive when the laptop boots and the user signs in to Windows (including from
sleep/lock sign-in). No admin rights required.
"""

from __future__ import annotations

import os
import shutil
import sys
import winreg
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
VALUE_NAME = "OpenHive"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER_PATH = PROJECT_ROOT / "run_hivemind.py"


def find_pythonw() -> str:
    """Return a windowless Python 3.13 executable suitable for GUI auto-start."""
    candidates: list[Path] = []
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        candidates.append(exe.with_name("pythonw.exe"))
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidates.append(Path(local_appdata) / "Microsoft" / "WindowsApps" / "pythonw.exe")
    which_pyw = shutil.which("pythonw")
    if which_pyw:
        candidates.append(Path(which_pyw))
    for c in candidates:
        try:
            if c.exists() and "python" in c.name.lower():
                return str(c)
        except Exception:
            continue
    return "pythonw.exe"


def startup_command(background: bool = True) -> str:
    pyw = find_pythonw()
    cmd = f'"{pyw}" "{LAUNCHER_PATH}"'
    if background:
        cmd += " --background"
    return cmd


def _is_approved_enabled() -> bool:
    """Check Explorer's StartupApproved\\Run override (first byte odd = disabled in Task Manager)."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY_PATH) as key:
            data, _ = winreg.QueryValueEx(key, VALUE_NAME)
            if isinstance(data, (bytes, bytearray)) and len(data) > 0:
                return (data[0] % 2) == 0
    except FileNotFoundError:
        return True
    except OSError:
        return True
    return True


def is_startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH) as key:
            val, _ = winreg.QueryValueEx(key, VALUE_NAME)
    except OSError:
        return False
    if not isinstance(val, str) or LAUNCHER_PATH.name.lower() not in val.lower():
        return False
    return _is_approved_enabled()


def set_startup_enabled(enabled: bool, background: bool = True) -> tuple[bool, str]:
    """Enable or disable launch-at-sign-in. Returns (ok, message)."""
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, startup_command(background=background))
            else:
                try:
                    winreg.DeleteValue(key, VALUE_NAME)
                except FileNotFoundError:
                    pass

        # Ensure Task Manager Startup tab agrees (02 = enabled, 03 = disabled, 12 bytes total)
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, APPROVED_KEY_PATH, 0, winreg.KEY_SET_VALUE) as akey:
                flag = 2 if enabled else 3
                winreg.SetValueEx(akey, VALUE_NAME, 0, winreg.REG_BINARY, bytes([flag]) + b"\x00" * 11)
        except OSError:
            pass

        actual = is_startup_enabled()
        if enabled and actual:
            return True, f"Startup enabled: OpenHive will launch automatically at Windows sign-in ({startup_command(background)})."
        if not enabled and not actual:
            return True, "Startup disabled: OpenHive will no longer launch automatically at sign-in."
        return False, f"Startup setting could not be verified (enabled={enabled}, actual={actual})."
    except Exception as e:
        return False, f"Failed to update Windows startup registry: {e}"


def startup_status_text() -> str:
    return "Enabled (runs in tray at sign-in)" if is_startup_enabled() else "Disabled"
