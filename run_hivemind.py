#!/usr/bin/env python3
"""OpenHive launcher - AI agent swarm desktop app with Qualcomm Hexagon NPU support.

Flags:
  --background   start hidden in the system tray (used by Windows sign-in auto-start)
  --minimized    start minimized to the taskbar
  --startup      synonym for startup launches (minimized)
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

# Enable per-monitor DPI awareness before any Tk window is created (crisp UI on high-DPI screens)
try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hivemind  # noqa: F401  (clears SSLKEYLOGFILE before ssl/requests initialize)


def _log_startup_error(exc: BaseException) -> Path:
    log_dir = Path.home() / ".openhive" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        log_dir = ROOT
    log_path = log_dir / "launcher_error.log"
    try:
        log_path.write_text(traceback.format_exc(), encoding="utf-8")
    except Exception:
        pass
    return log_path


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--minimized", action="store_true")
    parser.add_argument("--startup", action="store_true")
    args, _unknown = parser.parse_known_args()

    # Single instance: if OpenHive is already alive (e.g. in the tray from sign-in startup),
    # a second launch (double-click on the shortcut) just asks that instance to show its window.
    try:
        from hivemind.single_instance import ensure_single_instance_or_notify

        if not ensure_single_instance_or_notify():
            return 0
    except Exception:
        pass

    try:
        from hivemind.ui.app import run_app
    except Exception as exc:
        traceback.print_exc()
        log_path = _log_startup_error(exc)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("OpenHive failed to start", f"{type(exc).__name__}: {exc}\n\nLog: {log_path}\n\n{traceback.format_exc()[-1200:]}")
            r.destroy()
        except Exception:
            pass
        return 1

    try:
        run_app(
            start_background=bool(args.background),
            start_minimized=bool(args.minimized or args.startup),
        )
    except Exception as exc:
        traceback.print_exc()
        log_path = _log_startup_error(exc)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("OpenHive crashed", f"{type(exc).__name__}: {exc}\n\nLog: {log_path}\n\n{traceback.format_exc()[-1200:]}")
            r.destroy()
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
