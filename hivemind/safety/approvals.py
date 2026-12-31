"""Per-action approval queue supporting 'everything', 'balanced', and 'autopilot' policies."""

from __future__ import annotations

import itertools
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ApprovalRequest:
    id: str
    agent_id: str
    agent_name: str
    tool_name: str
    args: dict[str, Any]
    risk: str
    summary: str
    warnings: list[str]
    created_at: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    decision: str | None = None  # "approved" | "denied"
    final_args: dict[str, Any] | None = None
    feedback: str = ""


class ApprovalManager:
    def __init__(
        self,
        mode: str = "autopilot",
        approve_internal: bool = False,
        timeout_sec: int = 0,
        bus=None,
        kill_event: threading.Event | None = None,
    ) -> None:
        self._mode = mode
        self._approve_internal = approve_internal
        self._timeout_sec = timeout_sec
        self.bus = bus
        self.kill_event = kill_event or threading.Event()
        self._lock = threading.RLock()
        self._pending: dict[str, ApprovalRequest] = {}
        self._counter = itertools.count(1)

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        with self._lock:
            self._mode = value

    @property
    def approve_internal(self) -> bool:
        with self._lock:
            return self._approve_internal

    @approve_internal.setter
    def approve_internal(self, value: bool) -> None:
        with self._lock:
            self._approve_internal = value

    def get_pending(self) -> list[ApprovalRequest]:
        with self._lock:
            return sorted(self._pending.values(), key=lambda r: r.created_at)

    def get_request(self, req_id: str) -> ApprovalRequest | None:
        with self._lock:
            return self._pending.get(req_id)

    def should_auto_approve(self, risk: str) -> bool:
        with self._lock:
            mode = self._mode
            ai = self._approve_internal
        if risk == "internal":
            return not ai
        if mode == "autopilot":
            return True
        if mode == "balanced" and risk == "read":
            return True
        return False

    def request(
        self,
        agent_id: str,
        agent_name: str,
        tool_name: str,
        args: dict[str, Any],
        risk: str,
        summary: str,
        warnings: list[str] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, dict[str, Any], str]:
        """Block worker thread until approved/denied/aborted. Returns (approved, final_args, message)."""
        if self.kill_event.is_set() or (cancel_event and cancel_event.is_set()):
            return False, args, "Blocked: kill switch or agent stop is active."

        if self.should_auto_approve(risk):
            return True, dict(args), "Auto-approved"

        req = ApprovalRequest(
            id=f"APR-{uuid.uuid4().hex[:6].upper()}",
            agent_id=agent_id,
            agent_name=agent_name,
            tool_name=tool_name,
            args=dict(args),
            risk=risk,
            summary=summary,
            warnings=list(warnings or []),
        )
        with self._lock:
            if self.kill_event.is_set():
                return False, args, "Blocked by emergency stop."
            self._pending[req.id] = req
        if self.bus:
            self.bus.publish({"type": "approval_requested", "request": req, "pending_count": len(self.get_pending())})

        start = time.time()
        try:
            while True:
                if req.event.wait(timeout=0.15):
                    break
                if self.kill_event.is_set():
                    self._finish(req, "denied", None, "Cancelled by emergency STOP.")
                    break
                if cancel_event and cancel_event.is_set():
                    self._finish(req, "denied", None, "Cancelled because agent was stopped.")
                    break
                if self._timeout_sec and time.time() - start > self._timeout_sec:
                    self._finish(req, "denied", None, f"Approval timed out after {self._timeout_sec}s.")
                    break
        except Exception:
            self._finish(req, "denied", None, "Approval interrupted by internal error.")
        finally:
            with self._lock:
                self._pending.pop(req.id, None)

        if self.bus:
            self.bus.publish({
                "type": "approval_resolved",
                "request": req,
                "pending_count": len(self.get_pending()),
            })

        if req.decision == "approved":
            return True, (req.final_args if req.final_args is not None else req.args), "Approved by user"
        msg = "Denied by user."
        if req.feedback:
            msg += f" User feedback: {req.feedback}"
        return False, req.args, msg

    def _finish(self, req: ApprovalRequest, decision: str, modified_args: dict | None, feedback: str) -> bool:
        with self._lock:
            if req.id not in self._pending or req.event.is_set():
                return False
            req.decision = decision
            req.final_args = dict(modified_args) if modified_args is not None else dict(req.args)
            req.feedback = feedback
            req.event.set()
            return True

    def approve(self, req_id: str, modified_args: dict | None = None) -> bool:
        req = self.get_request(req_id)
        if not req:
            return False
        return self._finish(req, "approved", modified_args, "")

    def deny(self, req_id: str, feedback: str = "") -> bool:
        req = self.get_request(req_id)
        if not req:
            return False
        return self._finish(req, "denied", None, feedback)

    def approve_all(self) -> int:
        reqs = self.get_pending()
        n = 0
        for r in reqs:
            if self.approve(r.id):
                n += 1
        return n

    def deny_all(self, feedback: str = "") -> int:
        reqs = self.get_pending()
        n = 0
        for r in reqs:
            if self.deny(r.id, feedback):
                n += 1
        return n

    def cancel_for_agent(self, agent_id: str, reason: str = "Agent stopped by user") -> None:
        for r in self.get_pending():
            if r.agent_id == agent_id:
                self.deny(r.id, reason)
