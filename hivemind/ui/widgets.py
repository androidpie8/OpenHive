"""Small reusable CustomTkinter widgets (badges, NPU meter, tooltips)."""

from __future__ import annotations

import customtkinter as ctk

from .theme import BG_CARD, BORDER, CYAN, FONT_FAMILY, GREEN, TEXT_MUTED


class StatusBadge(ctk.CTkLabel):
    def __init__(self, master, text: str = "", color: str = "#64748B", **kwargs):
        super().__init__(
            master,
            text=text,
            fg_color=color,
            text_color="#0B0E14",
            corner_radius=6,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            padx=8,
            pady=2,
            **kwargs,
        )

    def set_status(self, text: str, color: str) -> None:
        self.configure(text=text, fg_color=color)


class NpuMeter(ctk.CTkFrame):
    """Compact NPU utilization gauge with glowing bar."""

    def __init__(self, master, **kwargs):
        super().__init__(master, fg_color=BG_CARD, corner_radius=8, border_width=1, border_color=BORDER, **kwargs)
        self._label = ctk.CTkLabel(
            self, text="NPU  --", text_color=TEXT_MUTED, anchor="w",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
        )
        self._label.pack(side="top", fill="x", padx=8, pady=(4, 0))
        self.bar = ctk.CTkProgressBar(self, height=6, progress_color=CYAN, fg_color="#0B0E14")
        self.bar.set(0)
        self.bar.pack(side="top", fill="x", padx=8, pady=(3, 6))

    def update_value(self, util: float, extra: str = "", active: bool = False) -> None:
        util = max(0.0, min(100.0, float(util)))
        suffix = f" · {extra}" if extra else ""
        prefix = "NPU ACTIVE" if active and util > 1.0 else "NPU"
        self._label.configure(text=f"{prefix}  {util:.0f}%{suffix}")
        self.bar.set(util / 100.0)
        color = CYAN if util < 70 else ("#FBBF24" if util < 92 else "#EF4444")
        self.bar.configure(progress_color=color)

    def update_htp(self, htp_loaded: bool, decode_tps: float = 0.0, active: bool = False) -> None:
        """Throughput-based meter for Hexagon HTP (HTP uses FastRPC, not Windows GPU-engine counters)."""
        decode_tps = max(0.0, float(decode_tps or 0.0))
        if active:
            speed = decode_tps if decode_tps > 0 else 20.0
            self._label.configure(text=f"NPU ACTIVE  {speed:.0f} t/s")
            self.bar.set(min(1.0, speed / 60.0))
            self.bar.configure(progress_color=GREEN)
        elif htp_loaded:
            self._label.configure(text="NPU READY  HTP0")
            self.bar.set(0.15)
            self.bar.configure(progress_color=CYAN)
        else:
            self._label.configure(text="NPU  Standby")
            self.bar.set(0.0)
            self.bar.configure(progress_color="#475569")


class Tooltip:
    """Simple hover tooltip for any Tk widget."""

    def __init__(self, widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self._win = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _event=None) -> None:
        if self._win is not None or not self.text:
            return
        try:
            import tkinter as tk

            x = self.widget.winfo_rootx() + 20
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
            self._win = tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            tw.wm_geometry(f"+{x}+{y}")
            tw.attributes("-topmost", True)
            lbl = tk.Label(
                tw, text=self.text, bg="#1E293B", fg="#E5E7EB",
                font=("Segoe UI", 9), padx=8, pady=4, relief="solid", bd=1,
            )
            lbl.pack()
        except Exception:
            self._win = None

    def _hide(self, _event=None) -> None:
        if self._win is not None:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None
