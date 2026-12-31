"""Live radial swarm topology canvas (Commander at center, orbiting specialist agents)."""

from __future__ import annotations

import math
import time
import tkinter as tk

from .theme import BG_DARK, BORDER, TEXT, TEXT_DIM, TEXT_MUTED


class SwarmCanvas(tk.Canvas):
    def __init__(self, master, on_select_agent=None, **kwargs):
        super().__init__(master, bg=BG_DARK, highlightthickness=0, **kwargs)
        self.on_select_agent = on_select_agent
        self._nodes: dict[str, dict] = {}  # agent_id -> {name, role_label, color, status, parent_id, activity}
        self._selected: str | None = None
        self._pulses: list[dict] = []  # {src, dst, color, t}
        self._phase = 0.0
        self._node_positions: dict[str, tuple[float, float, float]] = {}
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._on_click)
        self._tick()

    def upsert_agent(self, agent_id: str, **info) -> None:
        node = self._nodes.setdefault(agent_id, {})
        node.update(info)
        self._draw()

    def remove_all(self) -> None:
        self._nodes.clear()
        self._pulses.clear()
        self._selected = None
        self._draw()

    def select(self, agent_id: str | None) -> None:
        self._selected = agent_id
        self._draw()

    def pulse(self, src_id: str | None, dst_id: str | None = None, color: str = "#22D3EE") -> None:
        if src_id is None:
            src_id = next((k for k, v in self._nodes.items() if v.get("role_key") == "commander"), None)
        if dst_id is None:
            # Pick a random active worker or commander
            keys = [k for k, v in self._nodes.items() if k != src_id]
            if keys:
                import random
                dst_id = random.choice(keys)
            else:
                dst_id = src_id
        if src_id and dst_id:
            self._pulses.append({"src": src_id, "dst": dst_id, "color": color, "t": 0.0})

    def _on_click(self, event) -> None:
        for aid, (x, y, r) in self._node_positions.items():
            if (event.x - x) ** 2 + (event.y - y) ** 2 <= (r + 8) ** 2:
                self._selected = aid
                self._draw()
                if self.on_select_agent:
                    self.on_select_agent(aid)
                return

    def _tick(self) -> None:
        self._phase += 0.025
        for p in list(self._pulses):
            p["t"] += 0.035
            if p["t"] >= 1.0:
                self._pulses.remove(p)
        self._draw()
        self.after(60, self._tick)

    def _draw(self) -> None:
        try:
            w = self.winfo_width()
            h = self.winfo_height()
        except Exception:
            return
        if w < 40 or h < 40:
            return
        self.delete("all")

        cx, cy = w / 2.0, h / 2.0
        radius = min(w, h) * 0.33

        # Subtle radar rings
        for rr in (radius * 0.55, radius, radius * 1.32):
            if rr < 12:
                continue
            self.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline="#151C29", width=1)

        agents = list(self._nodes.items())
        commanders = [(k, v) for k, v in agents if v.get("role_key") == "commander"]
        workers = [(k, v) for k, v in agents if v.get("role_key") != "commander"]

        self._node_positions = {}

        # Draw links first (under nodes)
        if workers:
            hub_id = commanders[0][0] if commanders else None
            for i, (aid, info) in enumerate(workers):
                angle = (2 * math.pi * i / len(workers)) - math.pi / 2 + math.sin(self._phase * 0.4) * 0.06
                nx = cx + radius * math.cos(angle)
                ny = cy + radius * math.sin(angle)
                self._node_positions[aid] = (nx, ny, 27)

                if hub_id:
                    hx, hy = cx, cy
                    color = info.get("color", "#6366F1")
                    active = info.get("status") in ("working", "acting", "thinking")
                    link_col = self._mix("#1E293B", color, 0.45 if active else 0.2)
                    self.create_line(hx, hy, nx, ny, fill=link_col, width=2 if active else 1)
                    if active:
                        # Subtle animated wave along active link
                        t = (self._phase * 1.5 + i * 0.23) % 1.0
                        px, py = hx + (nx - hx) * t, hy + (ny - hy) * t
                        self.create_oval(px - 3, py - 3, px + 3, py + 3, fill=color, outline="")
                else:
                    self.create_line(cx, cy, nx, ny, fill="#1E293B", width=1)

        for aid, info in commanders:
            self._node_positions[aid] = (cx, cy, 34)

        # Pulses
        for p in self._pulses:
            src = self._node_positions.get(p["src"])
            dst = self._node_positions.get(p["dst"])
            if src and dst:
                t = p["t"]
                px = src[0] + (dst[0] - src[0]) * t
                py = src[1] + (dst[1] - src[1]) * t
                c = p["color"]
                self.create_oval(px - 5, py - 5, px + 5, py + 5, fill=c, outline="")

        # Draw nodes
        for aid, (nx, ny, r) in self._node_positions.items():
            info = self._nodes.get(aid, {})
            color = info.get("color", "#6366F1")
            status = info.get("status", "idle")
            name = info.get("name", aid)
            badge = info.get("badge", "") or name[:4]

            selected = aid == self._selected
            # Outer glow ring when active or selected
            if selected:
                self.create_oval(nx - r - 7, ny - r - 7, nx + r + 7, ny + r + 7, outline=color, width=2)
            elif status in ("working", "acting", "thinking"):
                glow = r + 4 + 3 * (0.5 + 0.5 * math.sin(self._phase * 4))
                self.create_oval(nx - glow, ny - glow, nx + glow, ny + glow, outline=self._mix("#0B0E14", color, 0.45), width=2)

            fill_col = self._mix("#121722", color, 0.22 if status not in ("idle",) else 0.12)
            self.create_oval(nx - r, ny - r, nx + r, ny + r, fill=fill_col, outline=color, width=2)

            # Badge text inside node
            self.create_text(nx, ny, text=badge[:6], fill=color, font=("Segoe UI", 9, "bold"))

            # Status dot top-right
            from .theme import STATUS_COLORS
            sc = STATUS_COLORS.get(status, "#64748B")
            self.create_oval(nx + r - 9, ny - r - 2, nx + r + 3, ny - r + 10, fill=sc, outline=BG_DARK, width=1)

            # Label below
            label_y = ny + r + 14
            short_name = name if len(name) <= 16 else name[:15] + "…"
            self.create_text(nx, label_y, text=short_name, fill=TEXT, font=("Segoe UI", 9, "bold"))
            self.create_text(nx, label_y + 13, text=status.upper(), fill=sc, font=("Segoe UI", 8))

        if not agents:
            self.create_text(
                cx, cy - 8, text="SWARM IDLE", fill=TEXT_MUTED, font=("Segoe UI", 13, "bold")
            )
            self.create_text(
                cx, cy + 14, text="Launch a mission or spawn an agent", fill=TEXT_DIM, font=("Segoe UI", 9)
            )

    @staticmethod
    def _mix(hex1: str, hex2: str, ratio: float) -> str:
        try:
            h1 = hex1.lstrip("#")
            h2 = hex2.lstrip("#")
            r1, g1, b1 = int(h1[0:2], 16), int(h1[2:4], 16), int(h1[4:6], 16)
            r2, g2, b2 = int(h2[0:2], 16), int(h2[2:4], 16), int(h2[4:6], 16)
            r = int(r1 + (r2 - r1) * ratio)
            g = int(g1 + (g2 - g1) * ratio)
            b = int(b1 + (b2 - b1) * ratio)
            return f"#{r:02x}{g:02x}{b:02x}"
        except Exception:
            return hex1
