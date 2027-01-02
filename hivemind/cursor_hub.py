"""Thread-safe state hub for the swarm of visible desktop cursors and talking speech bubbles.

Worker agents, tools, and the orchestrator call these methods from background threads.
They NEVER touch Tk. The GUI's CursorOverlay (main thread only) polls `snapshot()` ~30x/sec
to draw smooth interpolated cursors, trails, click ripples, message beams, and speech bubbles.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Any

ACTIVE_STATES = {"thinking", "acting", "working", "running", "waiting_approval"}


def _screen_size() -> tuple[int, int]:
    try:
        import ctypes

        u32 = ctypes.windll.user32
        w = int(u32.GetSystemMetrics(0))
        h = int(u32.GetSystemMetrics(1))
        if w >= 640 and h >= 480:
            return w, h
    except Exception:
        pass
    return 1920, 1200


def clamp_point(x: float, y: float) -> tuple[float, float]:
    w, h = _screen_size()
    # Never go near (0,0) — that is PyAutoGUI's corner failsafe and also hard to read
    cx = max(60.0, min(float(w) - 60.0, float(x)))
    cy = max(70.0, min(float(h) - 90.0, float(y)))
    return cx, cy


class CursorHub:
    def __init__(self, config=None) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._cursors: dict[str, dict[str, Any]] = {}
        self._links: list[dict[str, Any]] = []
        self._ripples: list[dict[str, Any]] = []
        self._next_slot = 0
        self.enabled = bool(config.get("swarm_cursors_enabled", True)) if config else True
        self.bubbles_enabled = bool(config.get("speech_bubbles_enabled", True)) if config else True
        try:
            self.max_visible = max(0, min(80, int(config.get("max_visible_cursors", 80)))) if config else 80
        except Exception:
            self.max_visible = 80

    # ------------------------------------------------------------- lifecycle

    def ensure(self, agent_id: str, name: str = "", color: str = "#22D3EE", status: str = "idle") -> None:
        with self._lock:
            if agent_id in self._cursors:
                c = self._cursors[agent_id]
                if name:
                    c["name"] = name
                if color:
                    c["color"] = color
                return
            slot = self._next_slot
            self._next_slot += 1
            w, h = _screen_size()
            # Spread cursors in a golden-angle ring around screen center so 24+ don't stack
            angle = slot * 2.39996323
            radius = 110.0 + 62.0 * (slot % 6)
            hx = w * 0.5 + math.cos(angle) * radius * 1.35
            hy = h * 0.46 + math.sin(angle) * radius
            hx, hy = clamp_point(hx, hy)
            self._cursors[agent_id] = {
                "id": agent_id,
                "name": name or agent_id,
                "color": color or "#22D3EE",
                "slot": slot,
                "x": hx,
                "y": hy,
                "tx": hx,
                "ty": hy,
                "home_x": hx,
                "home_y": hy,
                "action": "",
                "status": status,
                "last_real_ts": 0.0,
                "last_trail_ts": 0.0,
                "trail": deque(maxlen=12),
                "bubble_text": "",
                "bubble_ts": 0.0,
                "bubble_dur": float(self.config.get("bubble_duration_sec", 9.0)) if self.config else 9.0,
                "bubble_to": "",
            }

    def remove(self, agent_id: str) -> None:
        with self._lock:
            self._cursors.pop(agent_id, None)
            self._links = [l for l in self._links if l["src_id"] != agent_id and l["dst_id"] != agent_id]

    def clear(self) -> None:
        with self._lock:
            self._cursors.clear()
            self._links.clear()
            self._ripples.clear()
            self._next_slot = 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_max_visible(self, n: int) -> None:
        with self._lock:
            try:
                self.max_visible = max(0, min(80, int(n)))
            except Exception:
                self.max_visible = 80

    def set_bubbles_enabled(self, enabled: bool) -> None:
        self.bubbles_enabled = bool(enabled)

    # ------------------------------------------------------------- updates

    def move_to(self, agent_id: str, x: float, y: float, action: str = "", real: bool = True) -> None:
        with self._lock:
            self.ensure(agent_id)
            c = self._cursors[agent_id]
            tx, ty = clamp_point(x, y)
            c["tx"], c["ty"] = tx, ty
            if action:
                c["action"] = action[:80]
            if real:
                c["last_real_ts"] = time.time()
            self._ripples.append({"x": c["x"], "y": c["y"], "ts": time.time(), "color": c["color"], "soft": True})

    def set_action(self, agent_id: str, action: str, x: float | None = None, y: float | None = None) -> None:
        with self._lock:
            if agent_id not in self._cursors:
                return
            c = self._cursors[agent_id]
            c["action"] = str(action or "")[:80]
            if x is not None and y is not None:
                c["tx"], c["ty"] = clamp_point(x, y)
                c["last_real_ts"] = time.time()

    def set_status(self, agent_id: str, status: str, activity: str = "") -> None:
        with self._lock:
            if agent_id not in self._cursors:
                return
            c = self._cursors[agent_id]
            c["status"] = status
            if activity and status in ACTIVE_STATES:
                c["action"] = str(activity)[:80]
            elif status == "idle":
                c["action"] = ""

    def speak(self, agent_id: str, text: str, to_name: str = "", duration: float | None = None) -> None:
        text = (text or "").strip()
        if not text:
            return
        with self._lock:
            if agent_id not in self._cursors:
                self.ensure(agent_id)
            c = self._cursors[agent_id]
            # Keep bubbles punchy so dozens of cursors can all talk without covering the whole screen
            clean = " ".join(text.split())
            if len(clean) > 190:
                cut = clean[:187].rsplit(" ", 1)[0]
                clean = (cut or clean[:187]) + "…"
            c["bubble_text"] = clean
            c["bubble_ts"] = time.time()
            dur = float(duration if duration is not None else (self.config.get("bubble_duration_sec", 9.0) if self.config else 9.0))
            c["bubble_dur"] = max(3.0, min(dur, 60.0))
            c["bubble_to"] = (to_name or "")[:24]

    def click(self, agent_id: str, x: float | None = None, y: float | None = None) -> None:
        with self._lock:
            if agent_id not in self._cursors:
                self.ensure(agent_id)
            c = self._cursors[agent_id]
            px = c["x"] if x is None else x
            py = c["y"] if y is None else y
            self._ripples.append({"x": float(px), "y": float(py), "ts": time.time(), "color": c["color"], "soft": False})

    def link(self, src_id: str, dst_id: str, text: str = "", color: str = "#A78BFA") -> None:
        with self._lock:
            if src_id == dst_id or src_id not in self._cursors or dst_id not in self._cursors:
                return
            self._links.append({"src_id": src_id, "dst_id": dst_id, "text": text[:40], "color": color, "ts": time.time()})

    # ------------------------------------------------------------- snapshot

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        w, h = _screen_size()
        out_cursors = []
        with self._lock:
            if not self.enabled:
                return {"enabled": False, "bubbles_enabled": self.bubbles_enabled, "cursors": [], "ripples": [], "links": []}
            self._ripples = [r for r in self._ripples if now - r["ts"] < 0.85]
            self._links = [l for l in self._links if now - l["ts"] < 1.8]

            # Limit how many cursors are drawn (user-controlled 0-80). Prioritize active/recently speaking.
            items = list(self._cursors.items())
            max_vis = getattr(self, "max_visible", 80)
            try:
                max_vis = max(0, min(80, int(max_vis)))
            except Exception:
                max_vis = 80
            if max_vis <= 0:
                return {"enabled": False, "bubbles_enabled": self.bubbles_enabled, "cursors": [], "ripples": [], "links": []}
            def _prio(it):
                aid,c = it
                bubble_live = 1 if (self.bubbles_enabled and now - c.get("bubble_ts",0) < c.get("bubble_dur",0)) else 0
                active = 1 if c.get("status") in ACTIVE_STATES else 0
                recent = c.get("last_real_ts", 0.0)
                return (bubble_live, active, recent)
            items.sort(key=_prio, reverse=True)
            visible_ids = {aid for aid,_ in items[:max_vis]}

            for aid, c in items:
                if aid not in visible_ids:
                    continue
                active = c["status"] in ACTIVE_STATES
                # Gentle patrol motion while working without a fresh physical target so every cursor looks alive
                if active and now - c["last_real_ts"] > 1.4:
                    ph = now * 0.55 + c["slot"] * 1.7
                    wob_x = math.cos(ph) * 120 + math.sin(ph * 0.37) * 60
                    wob_y = math.sin(ph * 0.83) * 85
                    c["tx"], c["ty"] = clamp_point(c["home_x"] + wob_x, c["home_y"] + wob_y)
                elif not active and now - c["last_real_ts"] > 6.0:
                    # Drift slowly toward home when idle so cursors don't pile up on the last click
                    c["tx"], c["ty"] = c["home_x"], c["home_y"]

                dx = c["tx"] - c["x"]
                dy = c["ty"] - c["y"]
                # Smooth exponential approach (~10 px/frame at rest, fast catch-up)
                c["x"] += dx * 0.22
                c["y"] += dy * 0.22
                if now - c["last_trail_ts"] > 0.055:
                    c["trail"].append((round(c["x"], 1), round(c["y"], 1)))
                    c["last_trail_ts"] = now

                bubble_text = c["bubble_text"] if (self.bubbles_enabled and now - c["bubble_ts"] < c["bubble_dur"]) else ""
                bubble_age = now - c["bubble_ts"] if bubble_text else 0.0
                out_cursors.append({
                    "id": aid,
                    "name": c["name"],
                    "color": c["color"],
                    "slot": c["slot"],
                    "x": round(c["x"], 1),
                    "y": round(c["y"], 1),
                    "action": c["action"],
                    "status": c["status"],
                    "active": active,
                    "trail": list(c["trail"]),
                    "bubble": bubble_text,
                    "bubble_to": c["bubble_to"],
                    "bubble_age": round(bubble_age, 2),
                    "bubble_dur": c["bubble_dur"],
                })

            links_out = []
            for l in self._links:
                a = self._cursors.get(l["src_id"])
                b = self._cursors.get(l["dst_id"])
                if a and b:
                    links_out.append({
                        "x1": a["x"], "y1": a["y"], "x2": b["x"], "y2": b["y"],
                        "color": l["color"], "age": now - l["ts"],
                    })

            try:
                from .tools.input_arbiter import DEFAULT_ARBITER

                owner_id, owner_name, _ = DEFAULT_ARBITER.get_owner()
            except Exception:
                owner_id, owner_name = None, ""

            return {
                "enabled": True,
                "bubbles_enabled": self.bubbles_enabled,
                "cursors": out_cursors,
                "ripples": [dict(r, age=now - r["ts"]) for r in self._ripples],
                "links": links_out,
                "owner_id": owner_id,
                "owner_name": owner_name,
                "screen": (w, h),
            }
