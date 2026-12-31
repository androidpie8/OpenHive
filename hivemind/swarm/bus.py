"""Thread-safe event bus for UI updates and shared blackboard memory for inter-agent coordination."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any


class EventBus:
    def __init__(self) -> None:
        self.q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=5000)

    def publish(self, event: dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault("ts", time.time())
        try:
            self.q.put_nowait(event)
        except queue.Full:
            # Drop oldest low-priority event rather than blocking worker threads
            try:
                self.q.get_nowait()
                self.q.put_nowait(event)
            except Exception:
                pass

    def drain(self, max_events: int = 200) -> list[dict[str, Any]]:
        out = []
        for _ in range(max_events):
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                break
        return out


class Blackboard:
    """Shared key/value memory and shared notes that all agents can read and write."""

    def __init__(self, bus: EventBus | None = None) -> None:
        self.bus = bus
        self._lock = threading.RLock()
        self._kv: dict[str, str] = {}
        self._log: list[dict[str, Any]] = []

    def write(self, key: str, value: str, author: str = "system") -> None:
        with self._lock:
            self._kv[str(key)] = str(value)
            entry = {"ts": time.time(), "author": author, "key": str(key), "value": str(value)}
            self._log.append(entry)
        if self.bus:
            self.bus.publish({"type": "blackboard_update", "key": str(key), "author": author})

    def read(self, key: str | None = None) -> str:
        with self._lock:
            if key:
                if key in self._kv:
                    return f"[{key}]:\n{self._kv[key]}"
                matches = [k for k in self._kv if str(key).lower() in k.lower()]
                if matches:
                    return "\n\n".join(f"[{k}]:\n{self._kv[k]}" for k in matches)
                keys = ", ".join(self._kv.keys())
                return f"Key '{key}' not found on blackboard. Existing keys: {keys or '(empty)'}"
            if not self._kv:
                return "Blackboard is currently empty."
            return "\n\n".join(f"[{k}]:\n{self._kv[k]}" for k, v in self._kv.items())

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._kv)

    def clear(self) -> None:
        with self._lock:
            self._kv.clear()
            self._log.clear()
        if self.bus:
            self.bus.publish({"type": "blackboard_update", "key": "", "author": "system"})
