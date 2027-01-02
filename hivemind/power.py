"""Windows power management helpers so HiveMind keeps running at full speed in background / idle.

- Opts the process out of Windows EcoQoS / Power Throttling (critical on Snapdragon X laptops).
- Keeps Windows from entering sleep via SetThreadExecutionState while agents run (monitor may sleep).
- Reads GetLastInputInfo to know how long the human has been away from keyboard/mouse.
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
PROCESS_POWER_THROTTLING = 4
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


_throttle_lock = threading.Lock()
_throttling_disabled = False
_awake_lock = threading.Lock()
_awake_active = False


def disable_power_throttling() -> bool:
    """Disable Windows background power throttling for this process (idempotent)."""
    global _throttling_disabled
    with _throttle_lock:
        if _throttling_disabled:
            return True
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.SetProcessInformation.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            k32.SetProcessInformation.restype = wintypes.BOOL
            state = _PROCESS_POWER_THROTTLING_STATE(
                Version=1,
                ControlMask=PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                StateMask=0,
            )
            ok = k32.SetProcessInformation(
                k32.GetCurrentProcess(),
                PROCESS_POWER_THROTTLING,
                ctypes.byref(state),
                ctypes.sizeof(state),
            )
            _throttling_disabled = bool(ok)
            return _throttling_disabled
        except Exception:
            return False


def set_keep_awake(enabled: bool, keep_display_on: bool = False) -> bool:
    """Prevent (or allow) Windows idle sleep while agents are running. Safe from any thread."""
    global _awake_active
    with _awake_lock:
        try:
            flags = ES_CONTINUOUS
            if enabled:
                flags |= ES_SYSTEM_REQUIRED
                if keep_display_on:
                    flags |= ES_DISPLAY_REQUIRED
            res = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            _awake_active = bool(enabled and res != 0)
            return bool(res != 0)
        except Exception:
            return False


def seconds_since_user_input() -> float:
    """Seconds since the last keyboard/mouse input on this Windows session (0 if unknown)."""
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        u32 = ctypes.windll.user32
        if not u32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        now_ms = int(k32.GetTickCount64())
        last_ms = int(info.dwTime)
        diff_ms = (now_ms - last_ms) & 0xFFFFFFFF
        return max(0.0, diff_ms / 1000.0)
    except Exception:
        return 0.0


def is_workstation_locked() -> bool:
    """True if Windows session is on the lock/login screen (Winlogon desktop)."""
    try:
        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        hdesk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_READOBJECTS
        if not hdesk:
            return True
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD(0)
            ok = user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed))  # UOI_NAME=2
            name = buf.value.lower() if ok else ""
            return name != "default"
        finally:
            user32.CloseDesktop(hdesk)
    except Exception:
        return False
