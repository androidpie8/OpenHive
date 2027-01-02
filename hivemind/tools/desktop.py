"""Desktop tools: windows, UI Automation controls, mouse/keyboard, screenshots, and offline NPU-accelerated OCR."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import mss
import psutil
import pyautogui
import pyperclip
import win32con
import win32gui
import win32process
from PIL import Image

from ..config import SCREENSHOTS_DIR
from .input_arbiter import physical_input
from .registry import AgentContext, Tool, props_schema

pyautogui.FAILSAFE = True  # Slamming mouse to top-left corner (0,0) triggers emergency failsafe
pyautogui.PAUSE = 0.12

APP_ALIASES = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "explorer": "explorer.exe",
    "explorer.exe": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "chrome": "chrome.exe",
    "firefox": "firefox.exe",
    "word": "winword.exe",
    "excel": "excel.exe",
    "task manager": "taskmgr.exe",
    "taskmgr": "taskmgr.exe",
    "settings": "ms-settings:",
}

INTERESTING_TYPES = {
    "Button", "Edit", "MenuItem", "TabItem", "ListItem", "ComboBox", "CheckBox",
    "RadioButton", "Hyperlink", "TreeItem", "SplitButton", "Document", "MenuBar",
    "ToolBar", "TitleBar", "Custom", "Pane",
}


def _enum_windows() -> list[dict]:
    results: list[dict] = []

    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title or not title.strip():
                return True
            # Skip owned/tool tiny windows with empty class cloaked (UWP hidden)
            rect = win32gui.GetWindowRect(hwnd)
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]
            if w <= 0 or h <= 0:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            try:
                proc_name = psutil.Process(pid).name()
            except Exception:
                proc_name = ""
            placement = win32gui.GetWindowPlacement(hwnd)
            state = {1: "normal", 2: "minimized", 3: "maximized"}.get(placement[1], "normal")
            results.append({
                "hwnd": hwnd, "title": title, "rect": rect, "w": w, "h": h,
                "x": rect[0], "y": rect[1], "state": state, "process": proc_name, "pid": pid,
            })
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return results


def _find_window(title: str = "") -> tuple[dict | None, list[dict]]:
    wins = _enum_windows()
    if not title or not title.strip():
        # Foreground window
        fg = win32gui.GetForegroundWindow()
        for w in wins:
            if w["hwnd"] == fg:
                return w, wins
        return (wins[0] if wins else None), wins
    q = title.strip().lower()
    # Exact match first
    for w in wins:
        if w["title"].lower() == q:
            return w, wins
    for w in wins:
        if q in w["title"].lower():
            return w, wins
    # Also match by process name (e.g. "notepad.exe" or "msedge")
    for w in wins:
        if q in w["process"].lower():
            return w, wins
    return None, wins


def _bring_to_front(hwnd: int) -> None:
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    except Exception:
        pass
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # Windows foreground lock workaround: simulate Alt key press
        try:
            import win32api
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
    time.sleep(0.25)


def _wrap_uia(hwnd: int):
    from pywinauto import Desktop

    return Desktop(backend="uia").window(handle=hwnd)


def _collect_uia_elements(hwnd: int, max_elements: int = 80) -> tuple[list[dict], dict]:
    win = _wrap_uia(hwnd)
    try:
        wrect = win.rectangle()
        win_l, win_t, win_r, win_b = wrect.left, wrect.top, wrect.right, wrect.bottom
    except Exception:
        win_l, win_t, win_r, win_b = 0, 0, 99999, 99999

    collected: list[dict] = []
    raw_scanned = 0
    try:
        descendants = win.descendants()
    except Exception as e:
        raise RuntimeError(f"Could not inspect UI elements of window: {e}")

    for ctrl in descendants:
        raw_scanned += 1
        if len(collected) >= max_elements or raw_scanned > 900:
            break
        try:
            ctype = ctrl.element_info.control_type
        except Exception:
            continue
        if ctype not in INTERESTING_TYPES:
            continue
        try:
            if not ctrl.is_visible():
                continue
        except Exception:
            pass
        try:
            r = ctrl.rectangle()
            w, h = r.right - r.left, r.bottom - r.top
            if w <= 1 or h <= 1:
                continue
            # Skip items outside the visible window area (scrolled offscreen)
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if cx < max(0, win_l) or cx > min(3840, win_r) or cy < max(0, win_t) or cy > min(3000, win_b):
                continue
        except Exception:
            continue
        try:
            name = ctrl.element_info.name or ""
        except Exception:
            name = ""
        if not name and ctype not in ("Edit", "Document", "ComboBox", "Pane", "Custom"):
            continue
        try:
            enabled = bool(ctrl.is_enabled())
        except Exception:
            enabled = True
        collected.append({
            "index": len(collected) + 1,
            "type": ctype,
            "name": name[:120],
            "x": cx,
            "y": cy,
            "w": w,
            "h": h,
            "enabled": enabled,
            "_wrapper": ctrl,
        })
    return collected, {"title": win.window_text()}


def _ocr_image(img: Image.Image) -> tuple[str, list[dict]]:
    """Run Windows 11 built-in OCR (NPU/accelerated offline OCR engine) on a PIL image.

    Returns (full_text, lines_with_screen_coords). Bounding box coords are relative to image top-left.
    """
    import winrt.windows.graphics.imaging as imaging
    import winrt.windows.media.ocr as ocr
    import winrt.windows.storage.streams as streams

    engine = ocr.OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("No OCR engine available for the user profile languages.")

    # OCR engine has a max image dimension (typically 2600px); scale down if needed
    max_dim = 2600
    if max(img.size) > max_dim:
        scale = max_dim / max(img.size)
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()

    async def _run():
        stream = streams.InMemoryRandomAccessStream()
        writer = streams.DataWriter(stream)
        writer.write_bytes(data)
        await writer.store_async()
        stream.seek(0)
        decoder = await imaging.BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
        out_lines = []
        for line in result.lines:
            words = list(line.words)
            text = " ".join(w.text for w in words)
            if not words:
                continue
            xs0 = [w.bounding_rect.x for w in words]
            ys0 = [w.bounding_rect.y for w in words]
            xs1 = [w.bounding_rect.x + w.bounding_rect.width for w in words]
            ys1 = [w.bounding_rect.y + w.bounding_rect.height for w in words]
            out_lines.append({
                "text": text,
                "cx": int((min(xs0) + max(xs1)) / 2),
                "cy": int((min(ys0) + max(ys1)) / 2),
            })
        return result.text, out_lines

    return asyncio.run(_run())


def build_desktop_tools() -> list[Tool]:
    tools = []

    def list_windows() -> str:
        wins = _enum_windows()
        if not wins:
            return "No visible windows found."
        lines = [f"{len(wins)} visible window(s):"]
        for w in wins:
            lines.append(
                f"- \"{w['title']}\" [{w['process']}] pos=({w['x']},{w['y']}) size={w['w']}x{w['h']} state={w['state']}"
            )
        return "\n".join(lines)

    tools.append(Tool(
        name="list_windows",
        description="List all open, visible windows with their exact titles, positions, sizes, and states.",
        parameters=props_schema({}),
        risk="read", category="desktop", func=list_windows,
    ))

    def open_app(target: str, args: str = "") -> str:
        t = target.strip()
        low = t.lower()
        if low.startswith("http://") or low.startswith("https://"):
            webbrowser.open(t)
            time.sleep(1.2)
            return f"Opened URL in default browser: {t}"

        mapped = APP_ALIASES.get(low, t)
        before = {w["hwnd"] for w in _enum_windows()}
        try:
            if mapped.endswith(":") or ":\\" in mapped or mapped.startswith("\\\\") or low.endswith((".lnk", ".url", ".docx", ".pdf", ".xlsx", ".txt")):
                if not args.strip():
                    os.startfile(mapped)  # noqa: S606 - user approved local path open
                else:
                    subprocess.Popen([mapped] + args.split())  # GUI-visible launch (no hidden console flag)
            else:
                exe = shutil.which(mapped) or mapped
                cmd = [exe] + (args.split() if args.strip() else [])
                subprocess.Popen(cmd)
        except Exception as e:
            # Fallback 1: os.startfile
            try:
                os.startfile(mapped)  # noqa: S606
            except Exception as e2:
                # Fallback 2: Microsoft Store / UWP apps via shell:AppsFolder AUMID lookup
                launched_store = False
                try:
                    import winreg

                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Shell\AppsFolder") as _k:
                        pass
                    out = subprocess.run(
                        ["powershell", "-NoProfile", "-Command",
                         f"(Get-StartApps | Where-Object {{ $_.Name -like '*{low.split()[0]}*' }} | Select-Object -First 1).AppID"],
                        capture_output=True, text=True, timeout=8, creationflags=0x08000000,
                    )
                    aumid = (out.stdout or "").strip().splitlines()[-1] if (out.stdout or "").strip() else ""
                    if aumid:
                        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{aumid}"])
                        launched_store = True
                except Exception:
                    pass
                if not launched_store:
                    return f"Error opening '{target}': {e}; fallback also failed: {e2}"

        # Wait briefly for a window to show up
        time.sleep(1.5)
        after = _enum_windows()
        new_wins = [w["title"] for w in after if w["hwnd"] not in before]
        matched = [w["title"] for w in after if low.split()[0][:4] in w["title"].lower()]
        msg = f"Launched '{target}'."
        if new_wins:
            msg += f" New window title(s): {new_wins}"
        elif matched:
            msg += f" Matching window(s) now open: {matched[:3]}"
        else:
            msg += " (App may still be starting, or opened without a standard title. Call list_windows to check.)"
        return msg

    tools.append(Tool(
        name="open_app",
        description="Launch an application by name (e.g. 'notepad', 'calculator', 'explorer', 'paint', 'msedge', or a full .exe/path), optionally with command-line args.",
        parameters=props_schema({
            "target": {"type": "string", "description": "App name, exe name, or path to open"},
            "args": {"type": "string", "description": "Optional command-line arguments", "default": ""},
        }, ["target"]),
        risk="write", category="desktop", func=open_app,
    ))

    def focus_window(title: str, _context: AgentContext | None = None) -> str:
        w, wins = _find_window(title)
        if not w:
            avail = ", ".join(f"'{x['title']}'" for x in wins[:10])
            return f"Window matching '{title}' not found. Currently open: {avail}"
        with physical_input(_context, action=f"focus {w['title'][:30]}") as ok:
            _bring_to_front(w["hwnd"])
            time.sleep(0.15 if ok else 0.0)
        fg = win32gui.GetWindowText(win32gui.GetForegroundWindow())
        return f"Requested focus for '{w['title']}'. Current foreground window: '{fg}'"

    tools.append(Tool(
        name="focus_window",
        description="Bring a specific window to the foreground and give it keyboard focus.",
        parameters=props_schema({"title": {"type": "string", "description": "Window title (partial match ok)"}}, ["title"]),
        risk="read", category="desktop", func=focus_window,
    ))

    def close_window(title: str) -> str:
        w, wins = _find_window(title)
        if not w:
            return f"Window '{title}' not found."
        win32gui.PostMessage(w["hwnd"], win32con.WM_CLOSE, 0, 0)
        return (
            f"Sent close request to '{w['title']}' (equivalent to clicking X). "
            "If the app prompts to save unsaved changes, inspect it with get_ui_elements."
        )

    tools.append(Tool(
        name="close_window",
        description="Gracefully close a window by sending its close message (lets the app prompt to save unsaved work).",
        parameters=props_schema({"title": {"type": "string"}}, ["title"]),
        risk="write", category="desktop", func=close_window,
    ))

    def move_resize_window(title: str, x: int, y: int, width: int, height: int) -> str:
        w, _ = _find_window(title)
        if not w:
            return f"Window '{title}' not found."
        win32gui.ShowWindow(w["hwnd"], win32con.SW_RESTORE)
        time.sleep(0.15)
        win32gui.MoveWindow(w["hwnd"], int(x), int(y), int(width), int(height), True)
        return f"Moved/resized '{w['title']}' to ({x},{y}) size {width}x{height}."

    tools.append(Tool(
        name="move_resize_window",
        description="Move and resize a window to exact screen coordinates.",
        parameters=props_schema({
            "title": {"type": "string"},
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "width": {"type": "integer"}, "height": {"type": "integer"},
        }, ["title", "x", "y", "width", "height"]),
        risk="write", category="desktop", func=move_resize_window,
    ))

    def _win_state(title: str, flag: int, label: str) -> str:
        w, _ = _find_window(title)
        if not w:
            return f"Window '{title}' not found."
        win32gui.ShowWindow(w["hwnd"], flag)
        return f"Window '{w['title']}' {label}."

    tools.append(Tool(
        name="minimize_window",
        description="Minimize a window.",
        parameters=props_schema({"title": {"type": "string"}}, ["title"]),
        risk="write", category="desktop", func=lambda title: _win_state(title, win32con.SW_MINIMIZE, "minimized"),
    ))
    tools.append(Tool(
        name="maximize_window",
        description="Maximize a window to fill the screen.",
        parameters=props_schema({"title": {"type": "string"}}, ["title"]),
        risk="write", category="desktop", func=lambda title: _win_state(title, win32con.SW_MAXIMIZE, "maximized"),
    ))

    def get_ui_elements(window_title: str = "", max_elements: int = 80, _context: AgentContext | None = None) -> str:
        w, wins = _find_window(window_title)
        if not w:
            avail = ", ".join(f"'{x['title']}'" for x in wins[:8])
            return f"Window '{window_title}' not found. Open windows: {avail}"
        max_elements = max(10, min(int(max_elements), 150))
        try:
            elements, meta = _collect_uia_elements(w["hwnd"], max_elements)
        except Exception as e:
            return f"Error reading UI controls: {e}. Tip: try screenshot + ocr_screen instead."
        if _context is not None:
            _context.state["last_ui_elements"] = elements
            _context.state["last_ui_title"] = w["title"]
        lines = [f"Window: '{w['title']}' ({w['w']}x{w['h']} at {w['x']},{w['y']}) — {len(elements)} interactive controls:"]
        for e in elements:
            flag = "" if e["enabled"] else " [DISABLED]"
            nm = e["name"].replace("\n", " ")
            lines.append(f"#{e['index']} {e['type']} \"{nm}\" center=({e['x']},{e['y']}){flag}")
        if not elements:
            lines.append("(No standard UIA controls found — this app may draw its own UI. Use ocr_screen + click_text or screenshot.)")
        return "\n".join(lines)

    tools.append(Tool(
        name="get_ui_elements",
        description=(
            "Inspect clickable buttons, text boxes, menus, and tabs inside a window using Windows UI Automation. "
            "Returns numbered elements (#1, #2...) with names and center coordinates. Follow up with click_element(index) "
            "or type_text after clicking an input box."
        ),
        parameters=props_schema({
            "window_title": {"type": "string", "description": "Window title (empty = focused window)", "default": ""},
            "max_elements": {"type": "integer", "default": 80},
        }),
        risk="read", category="desktop", func=get_ui_elements,
    ))

    def click_element(index: int, expected_name: str = "", _context: AgentContext | None = None) -> str:
        elements = (_context.state.get("last_ui_elements") if _context is not None else None) or []
        item = next((e for e in elements if e["index"] == int(index)), None)
        if not item:
            return f"No cached element #{index}. Call get_ui_elements(window_title=...) first, then click by its index."
        if expected_name.strip() and expected_name.strip().lower() not in item["name"].lower():
            return (
                f"Safety check: element #{index} is named \"{item['name']}\", not \"{expected_name}\". "
                "Not clicking. Call get_ui_elements again to refresh."
            )
        x, y = item["x"], item["y"]
        if _context is not None:
            _context.state["cursor_x"], _context.state["cursor_y"] = int(x), int(y)
            try:
                if _context.swarm is not None:
                    _context.swarm.cursor_hub.move_to(_context.agent_id, x, y, action=f"click {item['name'][:24]}", real=False)
            except Exception:
                pass
        with physical_input(_context, action=f"click {item['name'][:26]}"):
            pyautogui.click(x, y)
            time.sleep(0.2)
        return f"Clicked {item['type']} \"{item['name']}\" at ({x}, {y})."

    tools.append(Tool(
        name="click_element",
        description="Click a numbered element returned by the most recent get_ui_elements call. Always inspect first, then click by index.",
        parameters=props_schema({
            "index": {"type": "integer", "description": "Element number (e.g. 3 for '#3')"},
            "expected_name": {"type": "string", "description": "Optional safety check of expected button/control name", "default": ""},
        }, ["index"]),
        risk="write", category="desktop", func=click_element,
    ))

    def click_ui_element(name: str, control_type: str = "", window_title: str = "", _context: AgentContext | None = None) -> str:
        w, wins = _find_window(window_title)
        if not w:
            return f"Window '{window_title}' not found."
        elements, _ = _collect_uia_elements(w["hwnd"], 200)
        q = name.lower().strip()
        matches = [
            e for e in elements
            if q in e["name"].lower() and (not control_type or control_type.lower() == e["type"].lower())
        ]
        if not matches:
            sample = ", ".join(f"{e['type']}:'{e['name'][:30]}'" for e in elements[:12])
            return f"Control '{name}' ({control_type}) not found in '{w['title']}'. Sample controls: {sample}"
        target = matches[0]
        if _context is not None:
            _context.state["cursor_x"], _context.state["cursor_y"] = int(target["x"]), int(target["y"])
            try:
                if _context.swarm is not None:
                    _context.swarm.cursor_hub.move_to(_context.agent_id, target["x"], target["y"], action=f"click {target['name'][:24]}", real=False)
            except Exception:
                pass
        with physical_input(_context, action=f"click {target['name'][:26]}"):
            pyautogui.click(target["x"], target["y"])
            time.sleep(0.2)
        return f"Clicked {target['type']} \"{target['name']}\" in '{w['title']}' at ({target['x']}, {target['y']})."

    tools.append(Tool(
        name="click_ui_element",
        description="Find a button/control by its visible name in a window and click it.",
        parameters=props_schema({
            "name": {"type": "string"},
            "control_type": {"type": "string", "description": "Optional filter like 'Button' or 'Edit'", "default": ""},
            "window_title": {"type": "string", "description": "Optional window title (empty = focused window)", "default": ""},
        }, ["name"]),
        risk="write", category="desktop", func=click_ui_element,
    ))

    def _note_cursor(_context: AgentContext | None, x: int, y: int, action: str) -> None:
        if _context is None:
            return
        _context.state["cursor_x"], _context.state["cursor_y"] = int(x), int(y)
        try:
            if _context.swarm is not None:
                _context.swarm.cursor_hub.move_to(_context.agent_id, x, y, action=action[:60], real=True)
        except Exception:
            pass

    def move_mouse(x: int, y: int, _context: AgentContext | None = None) -> str:
        x, y = int(x), int(y)
        w, h = pyautogui.size()
        if not (0 <= x < w and 0 <= y < h):
            return f"Coordinates ({x},{y}) are outside the screen ({w}x{h})."
        if x <= 8 and y <= 8:
            return "Refused: (near) top-left corner is the PyAutoGUI failsafe zone. Pick a point away from (0,0)."
        _note_cursor(_context, x, y, f"hover {x},{y}")
        with physical_input(_context, action="move mouse"):
            pyautogui.moveTo(x, y, duration=0.18)
            time.sleep(0.05)
        return f"Moved mouse to ({x}, {y})."

    tools.append(Tool(
        name="move_mouse",
        description="Move the mouse pointer to exact screen coordinates without clicking (hover). Never use (0,0).",
        parameters=props_schema({"x": {"type": "integer"}, "y": {"type": "integer"}}, ["x", "y"]),
        risk="read", category="desktop", func=move_mouse,
    ))

    def click_at(x: int, y: int, button: str = "left", _context: AgentContext | None = None) -> str:
        x, y = int(x), int(y)
        w, h = pyautogui.size()
        if not (0 <= x < w and 0 <= y < h):
            return f"Coordinates ({x},{y}) are outside the screen ({w}x{h})."
        if x <= 8 and y <= 8:
            return "Refused: top-left corner is the PyAutoGUI failsafe zone. Choose a point away from (0,0)."
        b = str(button).lower()
        btn = "right" if b == "right" else ("middle" if b == "middle" else "left")
        _note_cursor(_context, x, y, f"{btn} click {x},{y}")
        with physical_input(_context, action=f"{btn} click"):
            pyautogui.click(x, y, button=btn)
            time.sleep(0.08)
        return f"Clicked {btn} button at ({x}, {y})."

    tools.append(Tool(
        name="click_at",
        description="Click at exact pixel coordinates on the screen. Use coordinates from ocr_screen, screenshot, or get_ui_elements.",
        parameters=props_schema({
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "button": {"type": "string", "description": "'left', 'right', or 'middle'", "default": "left"},
        }, ["x", "y"]),
        risk="write", category="desktop", func=click_at,
    ))

    def double_click(x: int, y: int, _context: AgentContext | None = None) -> str:
        x, y = int(x), int(y)
        w, h = pyautogui.size()
        if not (0 <= x < w and 0 <= y < h):
            return f"Coordinates ({x},{y}) are outside the screen ({w}x{h})."
        if x <= 8 and y <= 8:
            return "Refused: top-left corner is the PyAutoGUI failsafe zone. Choose a point away from (0,0)."
        _note_cursor(_context, x, y, f"double-click {x},{y}")
        with physical_input(_context, action="double-click"):
            pyautogui.doubleClick(x, y)
            time.sleep(0.1)
        return f"Double-clicked at ({x}, {y})."

    tools.append(Tool(
        name="double_click",
        description="Double-click at exact screen coordinates (e.g. opening a desktop icon or file).",
        parameters=props_schema({"x": {"type": "integer"}, "y": {"type": "integer"}}, ["x", "y"]),
        risk="write", category="desktop", func=double_click,
    ))

    KEY_MAP = {
        "control": "ctrl", "escape": "esc", "return": "enter", "windows": "win", "super": "win",
        "cmd": "win", "alt": "alt", "option": "alt", "delete": "delete", "del": "delete",
        "backspace": "backspace", "space": "space", " ": "space", "tab": "tab", "capslock": "capslock",
        "up": "up", "down": "down", "left": "left", "right": "right", "pageup": "pageup", "pagedown": "pagedown",
        "home": "home", "end": "end", "shift": "shift",
    }

    def press_keys(keys: str, _context: AgentContext | None = None) -> str:
        raw = keys.strip().lower()
        if not raw:
            return "Error: Empty keys string."
        with physical_input(_context, action=f"keys {raw[:30]}"):
            if "+" in raw:
                parts = [KEY_MAP.get(p.strip(), p.strip()) for p in raw.split("+") if p.strip()]
                pyautogui.hotkey(*parts)
                return f"Pressed hotkey combination: {raw}"
            # Space-separated sequence of keys (e.g. "enter" or "ctrl+a enter")
            if " " in raw and all(len(tok) > 1 or tok == " " for tok in raw.split()):
                tokens = raw.split()
                if len(tokens) > 1:
                    done = []
                    for tok in tokens:
                        if "+" in tok:
                            parts = [KEY_MAP.get(p, p) for p in tok.split("+")]
                            pyautogui.hotkey(*parts)
                        else:
                            pyautogui.press(KEY_MAP.get(tok, tok))
                        time.sleep(0.1)
                        done.append(tok)
                    return f"Pressed key sequence: {' -> '.join(done)}"
            key = KEY_MAP.get(raw, raw)
            pyautogui.press(key)
            return f"Pressed key: {key}"

    tools.append(Tool(
        name="press_keys",
        description="Press keyboard keys or shortcuts like 'ctrl+s', 'ctrl+v', 'alt+f4', 'win+e', 'enter', 'esc', 'alt+tab'.",
        parameters=props_schema({"keys": {"type": "string"}}, ["keys"]),
        risk="write", category="desktop", func=press_keys,
    ))

    def type_text(text: str, _context: AgentContext | None = None) -> str:
        if not text:
            return "Nothing to type (empty text)."
        with physical_input(_context, action="typing"):
            # Use direct keyboard typing for short ASCII; clipboard paste for unicode/long text
            if text.isascii() and len(text) <= 120 and "\n" not in text:
                pyautogui.write(text, interval=0.02)
                return f"Typed {len(text)} characters into focused window."
            old_clip = None
            try:
                old_clip = pyperclip.paste()
            except Exception:
                pass
            pyperclip.copy(text)
            time.sleep(0.15)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.4)
            if isinstance(old_clip, str):
                try:
                    pyperclip.copy(old_clip)
                except Exception:
                    pass
            return f"Pasted/typed {len(text)} characters into focused window (via clipboard for unicode/length safety)."

    tools.append(Tool(
        name="type_text",
        description="Type text into the currently focused input field/window. Click the input field first (or use focus_window).",
        parameters=props_schema({"text": {"type": "string"}}, ["text"]),
        risk="write", category="desktop", func=type_text,
    ))

    def scroll(amount: int = 3, _context: AgentContext | None = None) -> str:
        amt = int(amount)
        with physical_input(_context, action="scroll"):
            pyautogui.scroll(-amt)  # pyautogui positive = up; our positive = down
        return f"Scrolled {'down' if amt > 0 else 'up'} by {abs(amt)} wheel ticks."

    tools.append(Tool(
        name="scroll",
        description="Scroll mouse wheel. Positive amount scrolls DOWN, negative scrolls UP.",
        parameters=props_schema({"amount": {"type": "integer", "default": 3}}),
        risk="write", category="desktop", func=scroll,
    ))

    def _grab_image(x: int | None = None, y: int | None = None, width: int | None = None, height: int | None = None) -> tuple[Image.Image, int, int]:
        with mss.MSS() as sct:
            mon = sct.monitors[1]
            if x is not None and y is not None and width and height:
                region = {"left": int(x), "top": int(y), "width": int(width), "height": int(height)}
            else:
                region = mon
            raw = sct.grab(region)
            img = Image.frombytes("RGB", raw.size, raw.rgb)
            return img, int(region["left"]), int(region["top"])

    def screenshot(save_to_desktop: bool = False) -> str:
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        img, _, _ = _grab_image()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-4]
        out = SCREENSHOTS_DIR / f"screen_{ts}.png"
        img.save(str(out), format="PNG")
        extra = ""
        if save_to_desktop:
            desktop_copy = Path.home() / "Desktop" / out.name
            try:
                img.save(str(desktop_copy), format="PNG")
                extra = f"\nAlso saved a copy to: {desktop_copy}"
            except Exception:
                pass
        return (
            f"Screenshot saved ({img.width}x{img.height}) to: {out}{extra}\n"
            "Use get_ui_elements for button coordinates or ocr_screen to read text on screen."
        )

    tools.append(Tool(
        name="screenshot",
        description="Capture a screenshot of the desktop and save it to a PNG file (also updates the Mission Control screen preview).",
        parameters=props_schema({
            "save_to_desktop": {"type": "boolean", "default": False},
        }),
        risk="read", category="desktop", func=screenshot,
    ))

    def ocr_screen(x: int | None = None, y: int | None = None, width: int | None = None, height: int | None = None) -> str:
        try:
            img, ox, oy = _grab_image(x, y, width, height)
            full_text, lines = _ocr_image(img)
        except Exception as e:
            return f"OCR error: {e}"
        if not lines:
            return "OCR found no readable text in that screen region."
        out = [f"OCR detected {len(lines)} lines of text on screen (offline Windows/NPU OCR). Clickable text centers:"]
        for ln in lines[:120]:
            cx, cy = ln["cx"] + ox, ln["cy"] + oy
            txt = ln["text"].strip()
            if txt:
                out.append(f"\"{txt}\" @ ({cx}, {cy})")
        if len(lines) > 120:
            out.append(f"...({len(lines) - 120} more lines omitted)")
        return "\n".join(out)

    tools.append(Tool(
        name="ocr_screen",
        description=(
            "Read all text visible on screen using offline Windows/NPU OCR, with exact clickable (x,y) coordinates for each line. "
            "Works on any app, custom canvas, terminal, or website. Pass optional region x,y,width,height to OCR part of the screen."
        ),
        parameters=props_schema({
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "width": {"type": "integer"}, "height": {"type": "integer"},
        }),
        risk="read", category="desktop", func=ocr_screen,
    ))

    def click_text(
        text_query: str,
        occurrence: int = 1,
        double: bool = False,
        region_only_window: str = "",
        _context: AgentContext | None = None,
    ) -> str:
        try:
            # Optionally focus a window first so its text is on screen
            if region_only_window:
                w, _ = _find_window(region_only_window)
                if w:
                    with physical_input(_context, action=f"focus {w['title'][:26]}"):
                        _bring_to_front(w["hwnd"])
                    x, y, width, height = w["x"], w["y"], w["w"], w["h"]
                    img, ox, oy = _grab_image(x, y, width, height)
                else:
                    img, ox, oy = _grab_image()
            else:
                img, ox, oy = _grab_image()
            _, lines = _ocr_image(img)
        except Exception as e:
            return f"OCR error in click_text: {e}"
        q = text_query.strip().lower()
        matches = [ln for ln in lines if q in ln["text"].strip().lower()]
        if not matches:
            sample = " | ".join(ln["text"][:40] for ln in lines[:15])
            return f"Text '{text_query}' not found on screen via OCR. Visible text includes: {sample}"
        idx = max(1, int(occurrence)) - 1
        if idx >= len(matches):
            return f"Only found {len(matches)} occurrence(s) of '{text_query}', not #{occurrence}."
        target = matches[idx]
        cx, cy = target["cx"] + ox, target["cy"] + oy
        if cx <= 8 and cy <= 8:
            return "Refused: OCR target is inside the top-left corner PyAutoGUI failsafe zone."
        _note_cursor(_context, cx, cy, f"{'double-click' if double else 'click'} \"{target['text'][:20]}\"")
        with physical_input(_context, action=f"click text '{target['text'][:20]}'"):
            if double:
                pyautogui.doubleClick(cx, cy)
            else:
                pyautogui.click(cx, cy)
            time.sleep(0.1)
        return f"Clicked OCR-detected text \"{target['text']}\" at ({cx}, {cy})."

    tools.append(Tool(
        name="click_text",
        description=(
            "Find visible text on the screen using offline OCR and click it. Very reliable for menus, buttons, links, "
            "and files drawn on canvas (like File Explorer icons). Set double=true to double-click."
        ),
        parameters=props_schema({
            "text_query": {"type": "string", "description": "Exact or partial visible text to click"},
            "occurrence": {"type": "integer", "default": 1},
            "double": {"type": "boolean", "default": False},
            "region_only_window": {"type": "string", "description": "Optional window title to focus and search inside first", "default": ""},
        }, ["text_query"]),
        risk="write", category="desktop", func=click_text,
    ))

    def switch_virtual_desktop(direction: str = "right", _context: AgentContext | None = None) -> str:
        d = str(direction or "right").strip().lower()
        if d not in ("left", "right", "next", "prev", "previous"):
            return "Error: direction must be left/right/next/prev."
        key = "right" if d in ("right", "next") else "left"
        with physical_input(_context, action=f"switch desktop {key}"):
            pyautogui.hotkey("win", "ctrl", key)
            time.sleep(0.6)
        return (
            f"Switched active Windows virtual desktop {key} (Win+Ctrl+{key.title()}). "
            "IMPORTANT: Windows virtual-desktop switching is global (it switches the user's view too) and "
            "mouse/keyboard automation only works on the currently ACTIVE desktop. "
            "If you want to avoid disturbing the user, prefer background work (files/web/scripts) on the current desktop, "
            "or coordinate in chat before switching."
        )

    tools.append(Tool(
        name="switch_virtual_desktop",
        description="Switch Windows virtual desktop left/right (Win+Ctrl+Left/Right). NOTE: this switches the whole user's active desktop (global). Desktop mouse/keyboard automation only works on the currently active desktop; for no-disturb work prefer background files/web/scripts.",
        parameters=props_schema({"direction": {"type": "string", "description": "left/right/next/prev", "default": "right"}}),
        risk="write", category="desktop", func=switch_virtual_desktop,
    ))

    def create_virtual_desktop(_context: AgentContext | None = None) -> str:
        with physical_input(_context, action="create virtual desktop"):
            pyautogui.hotkey("win", "ctrl", "d")
            time.sleep(0.7)
        return (
            "Created and switched to a new Windows virtual desktop (Win+Ctrl+D). "
            "NOTE: this also switches the active desktop view globally. "
            "Agents can use it for organization, but desktop mouse/keyboard control only affects the currently active desktop."
        )

    tools.append(Tool(
        name="create_virtual_desktop",
        description="Create/switch to a new Windows virtual desktop (Win+Ctrl+D). Useful for workspace organization. NOTE: switching is global and desktop automation only works on the active desktop.",
        parameters=props_schema({}),
        risk="write", category="desktop", func=create_virtual_desktop,
    ))

    def close_virtual_desktop(_context: AgentContext | None = None) -> str:
        with physical_input(_context, action="close virtual desktop"):
            pyautogui.hotkey("win", "ctrl", "f4")
            time.sleep(0.5)
        return "Closed current Windows virtual desktop (Win+Ctrl+F4). Windows moved to the adjacent desktop."

    tools.append(Tool(
        name="close_virtual_desktop",
        description="Close the current Windows virtual desktop (Win+Ctrl+F4). Use carefully; avoid closing the user's desktop.",
        parameters=props_schema({}),
        risk="write", category="desktop", func=close_virtual_desktop,
    ))

    return tools
