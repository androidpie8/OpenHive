"""Global safety guard: emergency stop latch, child process tracking, hotkey kill switch, risk warnings."""

from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable


class SafetyGuard:
    def __init__(self, bus=None) -> None:
        self.kill_event = threading.Event()
        self.bus = bus
        self._lock = threading.RLock()
        self._children: set[subprocess.Popen] = set()
        self._on_kill_callbacks: list[Callable[[str], None]] = []
        self._hotkey_listener = None
        self.last_stop_reason = ""

    def register_kill_callback(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            self._on_kill_callbacks.append(cb)

    def register_child(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if self.kill_event.is_set():
                try:
                    proc.kill()
                except Exception:
                    pass
            else:
                self._children.add(proc)

    def unregister_child(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._children.discard(proc)

    def emergency_stop(self, reason: str = "Emergency stop triggered") -> None:
        self.kill_event.set()
        self.last_stop_reason = reason
        with self._lock:
            children = list(self._children)
            callbacks = list(self._on_kill_callbacks)
        for cb in callbacks:
            try:
                cb(reason)
            except Exception:
                pass
        for p in children:
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
        if self.bus:
            self.bus.publish({"type": "emergency_stop", "reason": reason})

    def reset(self) -> None:
        """Re-arm safety system after a kill switch activation."""
        self.kill_event.clear()
        self.last_stop_reason = ""
        if self.bus:
            self.bus.publish({"type": "safety_reset"})

    def start_hotkey(self, combo: str = "<ctrl>+<alt>+s", on_toggle_window: Callable[[], None] | None = None) -> bool:
        """Register global kill hotkey (Ctrl+Alt+S) and window toggle (Ctrl+Alt+H) via raw key events.

        Raw keyboard.Listener handles Windows AltGr properly (where Ctrl+Alt arrives as vk=83
        with char=None), unlike pynput.GlobalHotKeys which silently misses AltGr combos.
        """
        self.stop_hotkey()
        try:
            from pynput import keyboard

            pressed: set[int] = set()
            state_lock = threading.Lock()
            fired: set[str] = set()

            def _vk(key) -> int:
                vk = getattr(key, "vk", None)
                if vk is not None:
                    return int(vk)
                ch = getattr(key, "char", None)
                if ch:
                    return ord(ch.upper())
                # Map special modifier keys by name for reliable AltGr/ctrl_r detection
                name = getattr(key, "name", "") or str(key).split(".")[-1]
                mapping = {"ctrl_l": 162, "ctrl_r": 163, "alt_l": 164, "alt_r": 165, "alt_gr": 165, "shift": 160, "shift_l": 160, "shift_r": 161}
                return mapping.get(name, 0)

            def _mods() -> tuple[bool, bool]:
                ctrl = bool(pressed & {0x11, 0xA2, 0xA3})
                alt = bool(pressed & {0x12, 0xA4, 0xA5})
                return ctrl, alt

            def on_press(key):
                vk = _vk(key)
                if not vk:
                    return
                with state_lock:
                    pressed.add(vk)
                    ctrl, alt = _mods()
                    # Ctrl+Alt+S -> kill switch (VK_S = 0x53)
                    if ctrl and alt and vk == 0x53 and "s" not in fired:
                        fired.add("s")
                    elif ctrl and alt and vk == 0x48 and "h" not in fired:  # Ctrl+Alt+H -> toggle window
                        fired.add("h")
                        if on_toggle_window is not None:
                            threading.Thread(target=on_toggle_window, daemon=True).start()
                        return
                    else:
                        return
                self.emergency_stop(f"Global hotkey pressed ({combo})")

            def on_release(key):
                vk = _vk(key)
                with state_lock:
                    if vk in (0x11, 0xA2, 0xA3):
                        pressed.discard(0x11)
                        pressed.discard(0xA2)
                        pressed.discard(0xA3)
                    elif vk in (0x12, 0xA4, 0xA5):
                        pressed.discard(0x12)
                        pressed.discard(0xA4)
                        pressed.discard(0xA5)
                    else:
                        pressed.discard(vk)
                    if "s" not in pressed_vk_s(pressed):
                        fired.discard("s")
                    if 0x48 not in pressed:
                        fired.discard("h")

            def pressed_vk_s(p: set[int]) -> set[int]:
                return p & {0x53}

            listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            listener.daemon = True
            listener.start()
            self._hotkey_listener = listener
            return True
        except Exception as e:
            if self.bus:
                self.bus.publish({"type": "log", "level": "warn", "message": f"Could not register kill hotkey: {e}"})
            return False

    def stop_hotkey(self) -> None:
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
            self._hotkey_listener = None


DANGER_PATTERNS: list[tuple[str, str]] = [
    (r"\bRemove-Item\b|\brm\b|\bdel\b|\brmdir\b|shutil\.rmtree|os\.remove|os\.unlink|Path\(.*\)\.unlink", "Deletes files/folders (may not go to Recycle Bin)"),
    (r"Format-Volume|\bformat\s+[a-zA-Z]:|diskpart|Clear-Disk", "FORMATS OR MODIFIES A DISK DRIVE"),
    (r"Stop-Process|taskkill|os\.kill|\.kill\(\)|\bkill\b", "Terminates running processes"),
    (r"Restart-Computer|Stop-Computer|\bshutdown\b|os\.reboot", "SHUTS DOWN OR RESTARTS THE COMPUTER"),
    (r"Set-MpPreference|Add-MpPreference|DisableAntiSpyware|Set-ExecutionPolicy", "Changes antivirus or script security policy"),
    (r"Invoke-Expression|\biex\b|\biex\s*\(|Invoke-WebRequest|Invoke-RestMethod|\biwr\b|\birm\b|\bcurl\b|\bwget\b|DownloadString", "Downloads or executes content from the network"),
    (r"\bbcdedit\b|\bnetsh\b|\bschtasks\b|ScheduledTask|Set-ItemProperty.*Run\b|reg\s+add|reg\s+delete", "Modifies system boot, network, registry, or scheduled tasks"),
    (r"Set-LocalUser|New-LocalUser|net\s+user|\bRunAs\b|-Verb\s+runas", "Changes user accounts or requests elevated privileges"),
]


def analyze_warnings(tool_name: str, args: dict) -> list[str]:
    warnings: list[str] = []
    system_roots = (r"c:\windows", r"c:\program files", r"c:\programdata", r"c:\boot")

    def check_paths_in_args(obj) -> None:
        if isinstance(obj, str):
            low = obj.lower().replace("/", "\\")
            if any(low.startswith(r) or (r + "\\") in low for r in system_roots):
                warnings.append("Touches a Windows system directory (C:\\Windows or Program Files).")
        elif isinstance(obj, dict):
            for v in obj.values():
                check_paths_in_args(v)

    if tool_name in ("run_powershell",):
        cmd = str(args.get("command", ""))
        for pattern, label in DANGER_PATTERNS:
            if re.search(pattern, cmd, re.IGNORECASE):
                if label not in warnings:
                    warnings.append(label)
        check_paths_in_args(cmd)
    elif tool_name in ("run_python",):
        code = str(args.get("code", ""))
        for pattern, label in DANGER_PATTERNS:
            if re.search(pattern, code, re.IGNORECASE):
                if label not in warnings:
                    warnings.append(label)
        check_paths_in_args(code)

    if tool_name in ("write_file", "move_file", "copy_file", "create_folder", "delete_to_recycle"):
        check_paths_in_args(args)
    if tool_name == "write_file":
        p = Path(str(args.get("path", ""))).expanduser()
        if p.exists():
            warnings.append("OVERWRITES an existing file (contents will be replaced).")
    if tool_name in ("move_file", "copy_file") and args.get("overwrite"):
        warnings.append("Overwrite flag is enabled: an existing destination file may be replaced.")
    if tool_name == "press_keys":
        keys = str(args.get("keys", "")).lower()
        if "win+l" in keys or "lwin" in keys and "l" in keys:
            warnings.append("WILL LOCK YOUR SCREEN (Win+L).")
        if "alt+f4" in keys:
            warnings.append("Closes the currently focused application (Alt+F4) — unsaved work could be affected.")
        if "ctrl+w" in keys:
            warnings.append("Closes the current tab or window (Ctrl+W).")
    if tool_name == "type_text":
        txt = str(args.get("text", ""))
        warnings.append(f"Types {len(txt)} characters into whatever window currently has focus.")
    return list(dict.fromkeys(warnings))


def summarize_action(tool_name: str, args: dict) -> str:
    a = args
    try:
        if tool_name == "run_powershell":
            return f"Run PowerShell command:\n{a.get('command', '')}"
        if tool_name == "run_python":
            code = str(a.get("code", ""))
            return f"Run Python script ({len(code)} chars):\n{code[:600]}{'...' if len(code) > 600 else ''}"
        if tool_name == "list_directory":
            rec = " recursively" if a.get("recursive") else ""
            return f"List contents of '{a.get('path', '~')}'{rec}"
        if tool_name == "search_files":
            return f"Search in '{a.get('folder', '~')}' for pattern '{a.get('pattern', '*')}'" + (
                f" name containing '{a['name_contains']}'" if a.get("name_contains") else ""
            )
        if tool_name == "read_file":
            return f"Read file: {a.get('path', '')}"
        if tool_name == "write_file":
            content = str(a.get("content", ""))
            return f"Write {len(content)} chars to {a.get('path', '')} (overwrite={a.get('overwrite', False)})\n\nPreview:\n{content[:500]}"
        if tool_name == "append_file":
            return f"Append to {a.get('path', '')}: {str(a.get('content', ''))[:200]}"
        if tool_name == "create_folder":
            return f"Create folder: {a.get('path', '')}"
        if tool_name == "move_file":
            return f"Move '{a.get('src')}' -> '{a.get('dst')}' (overwrite={a.get('overwrite', False)})"
        if tool_name == "copy_file":
            return f"Copy '{a.get('src')}' -> '{a.get('dst')}' (overwrite={a.get('overwrite', False)})"
        if tool_name == "delete_to_recycle":
            return f"Move to Recycle Bin: {a.get('path', '')}"
        if tool_name == "open_app":
            return f"Open application: {a.get('target', '')}" + (f" (args: {a.get('args', '')})" if a.get("args") else "")
        if tool_name == "focus_window":
            return f"Bring window to front: '{a.get('title', '')}'"
        if tool_name == "close_window":
            return f"Close window: '{a.get('title', '')}' (asks the window to close, like clicking X)"
        if tool_name == "move_resize_window":
            return f"Move/resize '{a.get('title', '')}' to x={a.get('x')}, y={a.get('y')}, w={a.get('width')}, h={a.get('height')}"
        if tool_name in ("minimize_window", "maximize_window"):
            return f"{'Minimize' if tool_name == 'minimize_window' else 'Maximize'} window: '{a.get('title', '')}'"
        if tool_name == "get_ui_elements":
            return f"Inspect UI buttons/controls in window: '{a.get('window_title', 'foreground window')}'"
        if tool_name == "click_element":
            return f"Click UI element #{a.get('index')} from last UI inspection: '{a.get('expected_name', '')}'"
        if tool_name == "click_ui_element":
            return f"Find and click {a.get('control_type', 'control')} named '{a.get('name', '')}' in '{a.get('window_title', 'foreground')}'"
        if tool_name == "click_at":
            return f"{'Right-click' if a.get('button') == 'right' else 'Left-click'} at screen position ({a.get('x')}, {a.get('y')})"
        if tool_name == "double_click":
            return f"Double-click at ({a.get('x')}, {a.get('y')})"
        if tool_name == "type_text":
            return f"Type text into focused window:\n\"{a.get('text', '')}\""
        if tool_name == "press_keys":
            return f"Press keyboard shortcut/keys: {a.get('keys', '')}"
        if tool_name == "scroll":
            return f"Scroll {'down' if int(a.get('amount', 3)) > 0 else 'up'} by {abs(int(a.get('amount', 3)))} ticks"
        if tool_name == "screenshot":
            return "Capture a screenshot of the screen"
        if tool_name == "ocr_screen":
            return "Run offline Windows/NPU OCR to read text visible on screen" + (
                f" (region {a.get('x')},{a.get('y')} {a.get('width')}x{a.get('height')})" if a.get("width") else ""
            )
        if tool_name == "open_url":
            return f"Open URL in default browser: {a.get('url', '')}"
        if tool_name == "web_search":
            return f"Web search: \"{a.get('query', '')}\""
        if tool_name == "fetch_page":
            return f"Download and read web page text: {a.get('url', '')}"
        if tool_name == "set_clipboard":
            return f"Copy text to clipboard: \"{str(a.get('text', ''))[:200]}\""
        if tool_name == "get_clipboard":
            return "Read current clipboard contents"
        if tool_name == "system_info":
            return "Read CPU, memory, disk, and battery statistics"
        if tool_name == "list_processes":
            return f"List top {a.get('limit', 25)} running processes"
        # Orchestration / blackboard
        if tool_name == "spawn_agent":
            return f"Spawn a '{a.get('role')}' worker agent: {str(a.get('task', ''))[:300]}"
        if tool_name == "send_to_agent":
            return f"Send message to agent {a.get('agent_id')}: {str(a.get('message', ''))[:300]}"
        if tool_name == "wait_for_agents":
            return f"Wait up to {a.get('seconds', 30)}s for worker agents to finish"
        if tool_name == "finish_mission":
            return f"Mark mission complete and deliver final report"
        return f"{tool_name}({', '.join(f'{k}={v!r}' for k, v in list(a.items())[:4])})"
    except Exception:
        return f"{tool_name}({a})"
