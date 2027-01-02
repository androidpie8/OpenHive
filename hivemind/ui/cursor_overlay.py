"""Desktop overlay of visible AI teammates' cursors with speech bubbles above them.

A click-through, always-on-top, color-key transparent Tk Toplevel spanning the virtual screen.
It is driven ONLY on the Tk main thread by an ``after`` tick that pulls a snapshot from the
thread-safe CursorHub ~20x/sec. Because it has no transient/ownership link to the main window,
it keeps drawing even while HiveMind lives in the system tray (main window withdrawn).
"""

from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import font as tkfont_mod
from typing import Any

TRANSPARENT_COLOR = "#010101"
BG_BUBBLE = "#0B1220"
TEXT_MAIN = "#F8FAFC"
AMBER = "#FBBF24"


class CursorOverlay:
    def __init__(self, app) -> None:
        self.app = app
        self.swarm = app.swarm
        self.hub = app.swarm.cursor_hub
        self._destroyed = False
        self._after_id = None
        self._win: tk.Toplevel | None = None
        self._canvas: tk.Canvas | None = None
        self._vx, self._vy, self._vw, self._vh = 0, 0, 1920, 1080
        self._font_name = None
        self._font_text = None
        self._font_bubble = None
        self._style_applied = False

        try:
            self._query_virtual_screen()
            win = tk.Toplevel(self.app)
            win.withdraw()
            win.overrideredirect(True)
            # Tk-level: no decoration, no focus stealing, topmost
            try:
                win.attributes("-topmost", True)
            except Exception:
                pass
            try:
                win.attributes("-transparentcolor", TRANSPARENT_COLOR)
            except Exception:
                pass
            win.configure(bg=TRANSPARENT_COLOR)
            win.geometry(f"{self._vw}x{self._vh}+{self._vx}+{self._vy}")
            canvas = tk.Canvas(win, bg=TRANSPARENT_COLOR, highlightthickness=0, bd=0, relief="flat")
            canvas.pack(fill="both", expand=True)
            self._win = win
            self._canvas = canvas
            try:
                self._font_name = tkfont_mod.Font(family="Segoe UI", size=8, weight="bold")
                self._font_bubble = tkfont_mod.Font(family="Segoe UI", size=9)
                self._font_head = tkfont_mod.Font(family="Segoe UI", size=8, weight="bold")
            except Exception:
                pass
            win.deiconify()
            win.update_idletasks()
            self._apply_win32_styles()
            win.withdraw()  # revealed on first tick via ShowWindow(SW_SHOWNOACTIVATE)
            self._after_id = self.app.after(40, self._tick)
        except Exception as e:  # never break the app because of the overlay
            print(f"[HiveMind Overlay] init error: {e}")
            self._win = None
            self._canvas = None

    # ------------------------------------------------------------- Win32 helpers

    def _query_virtual_screen(self) -> None:
        try:
            u32 = ctypes.windll.user32
            vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
            vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
            vw = int(u32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
            vh = int(u32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
            if vw >= 640 and vh >= 480:
                self._vx, self._vy, self._vw, self._vh = vx, vy, vw, vh
        except Exception:
            pass

    def _configure_win32_sigs(self) -> None:
        u32 = ctypes.windll.user32
        u32.GetParent.argtypes = [ctypes.c_void_p]
        u32.GetParent.restype = ctypes.c_void_p
        u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u32.ShowWindow.restype = ctypes.c_bool
        u32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint,
        ]
        u32.SetWindowPos.restype = ctypes.c_bool

    def _hwnd(self) -> int:
        if self._win is None:
            return 0
        try:
            self._configure_win32_sigs()
            h = int(self._win.winfo_id())
            parent = ctypes.windll.user32.GetParent(ctypes.c_void_p(h))
            return int(parent) if parent else h
        except Exception:
            return 0

    def _apply_win32_styles(self) -> None:
        hwnd = self._hwnd()
        if not hwnd:
            return
        try:
            u32 = ctypes.windll.user32
            self._configure_win32_sigs()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x00000080
            try:
                get_long = u32.GetWindowLongPtrW
                set_long = u32.SetWindowLongPtrW
                get_long.restype = ctypes.c_void_p
                get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
                set_long.restype = ctypes.c_void_p
                set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            except Exception:
                get_long = u32.GetWindowLongW
                set_long = u32.SetWindowLongW
            style = int(get_long(ctypes.c_void_p(hwnd), GWL_EXSTYLE) or 0)
            style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
            set_long(ctypes.c_void_p(hwnd), GWL_EXSTYLE, ctypes.c_void_p(style))
            # Position on all monitors as a topmost, no-activate tool window
            HWND_TOPMOST = ctypes.c_void_p(-1)
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020
            u32.SetWindowPos(
                ctypes.c_void_p(hwnd), HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
            self._style_applied = True
        except Exception as e:
            print(f"[HiveMind Overlay] style error: {e}")

    def ensure_visible(self) -> None:
        """Called after the main window hides to tray / minimizes so cursors stay on screen."""
        if self._win is None or self._destroyed:
            return
        try:
            self._win.update_idletasks()
            hwnd = self._hwnd()
            if hwnd:
                u32 = ctypes.windll.user32
                u32.ShowWindow(ctypes.c_void_p(hwnd), 4)  # SW_SHOWNOACTIVATE
                u32.SetWindowPos(
                    ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0,
                    0x0001 | 0x0002 | 0x0010 | 0x0040,  # NOSIZE|NOMOVE|NOACTIVATE|SHOWWINDOW
                )
        except Exception:
            pass

    def hide(self) -> None:
        if self._win is None:
            return
        try:
            hwnd = self._hwnd()
            if hwnd:
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 0)  # SW_HIDE
        except Exception:
            pass

    # ------------------------------------------------------------- lifecycle

    def set_enabled(self, enabled: bool) -> None:
        self.hub.set_enabled(enabled)
        if not enabled and self._canvas is not None:
            try:
                self._canvas.delete("all")
            except Exception:
                pass

    def destroy(self) -> None:
        self._destroyed = True
        if self._after_id is not None:
            try:
                self.app.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        try:
            if self._win is not None:
                self._win.destroy()
        except Exception:
            pass
        self._win = None
        self._canvas = None

    # ------------------------------------------------------------- drawing loop

    def _tick(self) -> None:
        if self._destroyed:
            return
        try:
            self._draw_frame()
        except Exception as e:
            # Keep ticking — a transient Tk error should never kill the overlay
            try:
                if self._canvas is not None:
                    self._canvas.delete("all")
            except Exception:
                pass
            _ = e
        if not self._destroyed:
            try:
                self._after_id = self.app.after(50, self._tick)
            except Exception:
                pass

    def _draw_frame(self) -> None:
        cv = self._canvas
        if cv is None or self._win is None:
            return
        snap = self.hub.snapshot()
        if not snap.get("enabled"):
            if self._style_applied:
                cv.delete("all")
                if self._win.winfo_viewable():
                    self.hide()
            return
        if not self._style_applied:
            self._apply_win32_styles()
        if not self._win.winfo_viewable() and self._style_applied:
            self.ensure_visible()
        cv.delete("all")

        ox, oy = -self._vx, -self._vy  # primary-screen coords -> virtual-screen canvas coords
        w, h = self._vw, self._vh

        # 1) peer message beams
        for l in snap.get("links", []):
            age = float(l.get("age", 0.0))
            frac = min(1.0, age / 1.2)
            try:
                x1 = l["x1"] + ox
                y1 = l["y1"] + oy
                x2 = l["x2"] + ox
                y2 = l["y2"] + oy
                cv.create_line(x1, y1, x2, y2, fill=l.get("color", "#A78BFA"), width=2, dash=(6, 4))
                # travelling dot along the beam
                px = x1 + (x2 - x1) * frac
                py = y1 + (y2 - y1) * frac
                cv.create_oval(px - 4, py - 4, px + 4, py + 4, fill="#FFFFFF", outline=l.get("color", "#A78BFA"))
            except Exception:
                pass

        # 2) ripples (movement + clicks)
        for r in snap.get("ripples", []):
            try:
                age = float(r.get("age", 0.0))
                soft = bool(r.get("soft"))
                rr = (8.0 if soft else 12.0) + age * (46.0 if soft else 90.0)
                cx = r["x"] + ox
                cy = r["y"] + oy
                cv.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline=r.get("color", "#22D3EE"), width=1 if soft else 2)
            except Exception:
                pass

        owner_id = snap.get("owner_id")
        cursors = snap.get("cursors", [])

        # 3) Draw idle/inactive cursors first so active ones and bubbles sit on top
        ordered = sorted(cursors, key=lambda c: (1 if c.get("active") else 0, c.get("slot", 0)))
        for c in ordered:
            if c.get("bubble"):
                # bubbles are drawn last (below) so nothing overlaps them
                continue
            self._draw_cursor(cv, c, ox, oy, owner_id, w, h)

        # 4) Bubbles above cursors (on top of everything)
        for c in ordered:
            if c.get("bubble"):
                self._draw_cursor(cv, c, ox, oy, owner_id, w, h)
                self._draw_bubble(cv, c, ox, oy, w, h)

    def _draw_cursor(self, cv: tk.Canvas, c: dict[str, Any], ox: int, oy: int, owner_id, w: int, h: int) -> None:
        color = c.get("color") or "#22D3EE"
        x = float(c.get("x", 0)) + ox
        y = float(c.get("y", 0)) + oy
        active = bool(c.get("active"))
        is_owner = bool(owner_id and c.get("id") == owner_id)

        # trail dots
        trail = c.get("trail") or []
        for i, pt in enumerate(trail[-5:]):
            try:
                tx = float(pt[0]) + ox
                ty = float(pt[1]) + oy
                rr = 1.5 + i * 0.5
                cv.create_oval(tx - rr, ty - rr, tx + rr, ty + rr, fill=color, outline="")
            except Exception:
                pass

        # soft glow halo while active
        if active:
            cv.create_oval(x - 16, y - 16, x + 16, y + 16, outline=color, width=2)
            cv.create_oval(x - 24, y - 24, x + 24, y + 24, outline=color, width=1, dash=(2, 4))

        # arrow pointer (classic mouse arrow, scaled up so it reads well on the desktop)
        s = 1.45
        pts = [
            (0, 0), (0, 16.5), (4.3, 12.7), (7.2, 18.6), (10.1, 17.2), (7.2, 11.4), (12.6, 11.2),
        ]
        poly = []
        for px, py in pts:
            poly.extend([x + px * s, y + py * s])
        cv.create_polygon(poly, fill=color, outline="#0B1220", width=1.6)

        # name tag
        name = str(c.get("name", ""))[:18]
        tag = name.upper()
        try:
            font = self._font_name
            cv.create_rectangle(x + 19, y + 21, x + 19 + max(44, len(tag) * 6.6 + 12), y + 36, fill="#0B1220", outline=color, width=1)
            cv.create_text(x + 25, y + 28.5, text=tag, anchor="w", fill=color, font=font)
            if is_owner:
                badge_y = y + 40
                cv.create_rectangle(x + 19, badge_y, x + 121, badge_y + 16, fill="#78350F", outline=AMBER, width=1)
                cv.create_text(x + 70, badge_y + 8, text="* ACTIVE HAND", anchor="center", fill="#FDE68A", font=self._font_name)
        except Exception:
            pass

        act = str(c.get("action") or "")[:36]
        if act and active and not c.get("bubble"):
            try:
                cv.create_text(x + 24, y + (58 if is_owner else 42), text=act, anchor="w", fill="#CBD5E1", font=self._font_bubble)
            except Exception:
                pass

    def _draw_bubble(self, cv: tk.Canvas, c: dict[str, Any], ox: int, oy: int, w: int, h: int) -> None:
        text = str(c.get("bubble") or "").strip()
        if not text:
            return
        color = c.get("color") or "#22D3EE"
        name = str(c.get("name", ""))
        to_name = str(c.get("bubble_to", ""))
        x = float(c.get("x", 0)) + ox
        y = float(c.get("y", 0)) + oy

        wrap_px = 236
        font = self._font_bubble or ("Segoe UI", 9)
        # estimate wrapped height using the real font metrics
        try:
            f = font if isinstance(font, tkfont.Font) else tkfont.Font(font=font)
            lines = 0
            for para in text.split("\n"):
                words = para.split(" ")
                cur = ""
                n = 1
                for word in words:
                    trial = (cur + " " + word).strip()
                    if f.measure(trial) <= wrap_px:
                        cur = trial
                    else:
                        n += 1
                        cur = word
                lines += n
            line_h = int(f.metrics("linespace"))
        except Exception:
            lines = max(1, math.ceil(len(text) / 34))
            line_h = 15
        text_h = max(line_h + 4, lines * line_h + 4)
        header = f"{name}" + (f"  →  {to_name}" if to_name and to_name not in ("(thinking)", "You") else ("  →  You" if to_name == "You" else ""))
        header_h = 15
        bw = wrap_px + 22
        bh = header_h + text_h + 16

        bx = x - 16
        by = y - 24 - bh
        bx = max(6.0, min(float(w) - bw - 6.0, bx))
        by = max(6.0, min(float(h) - bh - 6.0, by))
        bx2 = bx + bw
        by2 = by + bh

        # rounded rectangle (smooth polygon)
        r = 10
        pts = [
            bx + r, by, bx2 - r, by, bx2, by, bx2, by + r,
            bx2, by2 - r, bx2, by2, bx2 - r, by2, bx + r, by2,
            bx, by2, bx, by2 - r, bx, by + r, bx, by,
        ]
        cv.create_polygon(pts, smooth=True, fill=BG_BUBBLE, outline=color, width=2)
        # tail pointing down toward the cursor head
        tail_x = max(bx + 18.0, min(bx2 - 18.0, x + 4.0))
        cv.create_polygon(tail_x - 8, by2 - 1, tail_x + 8, by2 - 1, x + 3, y - 3, smooth=False, fill=BG_BUBBLE, outline=color, width=2)
        # cover the seam line between tail and bubble
        cv.create_line(tail_x - 6, by2, tail_x + 6, by2, fill=BG_BUBBLE, width=3)

        # Header (speaker)
        cv.create_text(bx + 11, by + 9, text=header[:40], anchor="w", fill=color, font=self._font_head or ("Segoe UI", 8, "bold"))
        # Body text
        cv.create_text(bx + 11, by + header_h + 6, text=text, anchor="nw", fill=TEXT_MAIN, width=wrap_px, font=font)
