"""System tray icon for OpenHive (pystray) — lets agents run forever in the background.

Thread-safety: pystray invokes menu callbacks on its own thread. Those callbacks NEVER
touch Tk; they enqueue messages onto ``app._ui_queue`` (drained by the main Tk thread) or
call thread-safe safety/swarm methods directly.
"""

from __future__ import annotations

import threading


def _make_icon_image():
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Rounded dark badge
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=(18, 24, 38, 255), outline=(245, 178, 35, 255), width=3)
    # Honeycomb hexagon center
    import math

    cx, cy, r = 32, 32, 17
    pts = [(cx + r * math.cos(math.radians(60 * i - 30)), cy + r * math.sin(math.radians(60 * i - 30))) for i in range(6)]
    d.polygon(pts, fill=(245, 178, 35, 255))
    # Three small cells inside the hive
    for dx, dy in [(0, -6), (-6, 5), (6, 5)]:
        rr = 4
        hx, hy = cx + dx, cy + dy
        hp = [(hx + rr * math.cos(math.radians(60 * i)), hy + rr * math.sin(math.radians(60 * i))) for i in range(6)]
        d.polygon(hp, fill=(18, 24, 38, 255))
    return img


class TrayController:
    def __init__(self, app) -> None:
        self.app = app
        self._icon = None
        self._thread: threading.Thread | None = None
        self._running = False

    def _post(self, kind: str, payload=None) -> None:
        try:
            self.app._ui_queue.put((kind, payload))
        except Exception:
            pass

    def start(self) -> bool:
        try:
            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("Show OpenHive", lambda icon, item: self._post("show_window", None), default=True),
                pystray.MenuItem("Hide to Tray", lambda icon, item: self._post("hide_window", None)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("STOP SWARM (Kill Switch)", lambda icon, item: self._post("tray_stop_swarm", None)),
                pystray.MenuItem("Re-arm Safety", lambda icon, item: self._post("tray_rearm_safety", None)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit OpenHive (Exit)", lambda icon, item: self._post("quit_app", None)),
            )
            self._icon = pystray.Icon(
                "OpenHive",
                _make_icon_image(),
                "OpenHive — AI Agent Swarm (running)",
                menu,
            )
            self._running = True
            self._thread = threading.Thread(target=self._run, name="OpenHiveTray", daemon=True)
            self._thread.start()
            return True
        except Exception:
            self._icon = None
            self._running = False
            return False

    def _run(self) -> None:
        try:
            self._icon.run()
        except Exception:
            pass
        finally:
            self._running = False

    @property
    def is_running(self) -> bool:
        return bool(self._running and self._icon is not None)

    def notify(self, message: str, title: str = "OpenHive") -> None:
        try:
            if self._icon is not None and self._running:
                self._icon.notify(message, title)
        except Exception:
            pass

    def stop(self) -> None:
        self._running = False
        try:
            if self._icon is not None:
                self._icon.stop()
        except Exception:
            pass
