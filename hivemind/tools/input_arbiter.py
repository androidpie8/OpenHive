"""Fair FIFO input arbiter so dozens of agents share the one physical mouse & keyboard safely.

Windows only has one physical pointer and one foreground focus. The arbiter serializes real
pyautogui input while virtual cursors (drawn by CursorOverlay) move in parallel for everyone.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager

INPUT_OWNERS: dict[str, str] = {}


class InputArbiter:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._next_ticket = 0
        self._serving = 0
        self._queue: deque[int] = deque()
        self.owner_id: str | None = None
        self.owner_name: str = ""
        self.owner_since: float = 0.0
        self.owner_action: str = ""

    def acquire(self, agent_id: str, agent_name: str, action: str = "", timeout: float = 30.0) -> bool:
        with self._cond:
            ticket = self._next_ticket
            self._next_ticket += 1
            self._queue.append(ticket)
            deadline = time.time() + timeout
            while self._queue and self._queue[0] != ticket:
                remaining = deadline - time.time()
                if remaining <= 0:
                    try:
                        self._queue.remove(ticket)
                    except ValueError:
                        pass
                    self._cond.notify_all()
                    return False
                self._cond.wait(timeout=min(0.25, remaining))
            if not self._queue or self._queue[0] != ticket:
                return False
            # Popped when releasing; mark ownership now
            self.owner_id = agent_id
            self.owner_name = agent_name
            self.owner_since = time.time()
            self.owner_action = action
            INPUT_OWNERS[agent_id] = agent_name
            return True

    def release(self) -> None:
        with self._cond:
            if self._queue:
                self._queue.popleft()
            self._serving += 1
            self.owner_id = None
            self.owner_name = ""
            self.owner_action = ""
            self._cond.notify_all()

    def get_owner(self) -> tuple[str | None, str, float]:
        with self._cond:
            return self.owner_id, self.owner_name, self.owner_since

    @contextmanager
    def hold(self, agent_id: str, agent_name: str, action: str = "", timeout: float = 30.0):
        ok = self.acquire(agent_id, agent_name, action=action, timeout=timeout)
        try:
            yield ok
        finally:
            if ok:
                self.release()


DEFAULT_ARBITER = InputArbiter()


def clamp_screen_point(x: int, y: int, margin: int = 3) -> tuple[int, int]:
    """Clamp coordinates inside the screen and NEVER allow (0,0) (PyAutoGUI corner failsafe)."""
    try:
        import pyautogui

        w, h = pyautogui.size()
    except Exception:
        w, h = 1920, 1200
    x = max(margin, min(int(w) - 1 - margin, int(x)))
    y = max(margin, min(int(h) - 1 - margin, int(y)))
    if x <= 10 and y <= 10:
        x, y = margin + 20, margin + 20
    return x, y


@contextmanager
def physical_input(_context=None, action: str = "", timeout: float = 30.0):
    """Context manager: serialize access to the ONE physical mouse/keyboard across all agents.

    Non-blocking fallback after `timeout` so a stuck agent can never freeze the entire swarm.
    Also updates the CursorHub so the ACTIVE HAND cursor lights up on the desktop overlay.
    """
    agent_id = getattr(_context, "agent_id", "") or ""
    agent_name = getattr(_context, "agent_name", "") or ""
    swarm = getattr(_context, "swarm", None) if _context is not None else None
    hub = getattr(swarm, "cursor_hub", None) if swarm is not None else None
    ok = DEFAULT_ARBITER.acquire(agent_id, agent_name, action=action, timeout=timeout)
    if ok and hub is not None and agent_id:
        try:
            hub.set_action(agent_id, f"★ {action}" if action else "★ Physical input")
        except Exception:
            pass
    try:
        yield ok
    finally:
        if ok:
            DEFAULT_ARBITER.release()
