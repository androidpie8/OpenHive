"""Swarm orchestrator: persistent teammates, peer/leader messaging, Team Tasks, tools, approvals, idle auto-work."""

from __future__ import annotations

import inspect
import json
import re
import threading
import time
import traceback
from collections import deque
from contextlib import contextmanager
from typing import Any

from ..cursor_hub import CursorHub
from ..llm.mock_client import MockClient
from ..llm.ollama_client import OllamaClient
from ..llm.openai_client import OpenAICompatibleClient
from ..power import disable_power_throttling, is_workstation_locked, seconds_since_user_input, set_keep_awake
from ..safety.approvals import ApprovalManager
from ..safety.guard import SafetyGuard, analyze_warnings, summarize_action
from ..tools.desktop import build_desktop_tools
from ..tools.files import build_files_tools
from ..tools.registry import AgentContext, Tool, ToolRegistry, props_schema
from ..tools.system import build_system_tools
from ..tools.web import build_web_tools
from .agent import Agent
from .bus import Blackboard, EventBus
from .roles import ROLES, describe_roles_for_commander, get_role_tool_names

HUMAN_TARGETS = {"user", "leader", "team-leader", "team_leader", "human", "me", "you", "boss"}
ALL_TARGETS = {"all", "everyone", "team", "everybody", "broadcast", "*"}
VALID_TASK_STATUSES = {"pending", "in_progress", "completed", "cancelled"}


class SwarmManager:
    def __init__(self, config) -> None:
        self.config = config
        self.bus = EventBus()
        self.blackboard = Blackboard(self.bus)
        self.cursor_hub = CursorHub(config)
        self.guard = SafetyGuard(self.bus)
        self.approvals = ApprovalManager(
            mode=str(config.get("approval_mode", "autopilot")),
            approve_internal=bool(config.get("approve_internal", False)),
            timeout_sec=int(config.get("approval_timeout_sec", 0)),
            bus=self.bus,
            kill_event=self.guard.kill_event,
        )

        self.agents: dict[str, Agent] = {}
        self._lock = threading.RLock()
        self._name_counter: dict[str, int] = {}
        self.mission_id = 0
        self.current_mission_goal = ""
        self.mission_active = False
        self._mission_started_at = 0.0
        self._mission_baseline: dict[str, int] = {}
        self.last_mission_summary = ""

        # Team Tasks board (shared by all teammates and the human Team Leader)
        self.team_tasks: dict[str, dict[str, Any]] = {}
        self._tasks_lock = threading.RLock()
        self._task_seq = 0

        # Team Chat transcript cache (GUI renders live via bus events)
        self.chat_history: deque[dict[str, Any]] = deque(maxlen=500)
        self._last_notify_ts = 0.0

        # LLM concurrency semaphore (NPU has one model slot; bound parallel prompts)
        self._llm_sem_lock = threading.Lock()
        self._llm_sem_limit = max(1, int(config.get("llm_concurrency", 4)))
        self._llm_sem = threading.BoundedSemaphore(self._llm_sem_limit)

        # Idle auto-work / power supervision
        self._idle_stop = threading.Event()
        self._last_idle_wake = 0.0
        self._last_idle_sig = ""
        self._idle_cycles_since_return = 0
        self.user_idle_seconds = 0.0
        self.user_is_idle = False
        self.idle_status_note = ""
        self._keep_awake_state: bool | None = None

        # Free-Time Mode: agents pursue their own interests when nothing is assigned
        self.free_time_enabled = bool(config.get("free_time_enabled", False))
        self.free_time_note = ""
        self._free_time_next = 0.0
        self._free_time_cycle = 0

        # Cache backend clients keyed by config tuple so HTTP pools/sessions stay warm
        self._client_cache: dict[tuple, Any] = {}
        self._custom_client: Any = None  # for tests

        self.registry = ToolRegistry()
        self._register_tools()

        self.guard.register_kill_callback(self._on_emergency_stop)
        disable_power_throttling()
        self._idle_thread = threading.Thread(target=self._idle_supervisor_loop, name="HiveMindIdleSupervisor", daemon=True)
        self._idle_thread.start()

    # ------------------------------------------------------------------ tools

    def _register_tools(self) -> None:
        for builder in (build_files_tools, build_desktop_tools, build_web_tools, build_system_tools):
            for t in builder():
                self.registry.register(t)

        r = self.registry
        r.register(Tool(
            name="spawn_agent",
            description=(
                "Spawn (recruit) a specialist teammate to work on a subtask in parallel and stay online with the team. "
                + describe_roles_for_commander()
            ),
            parameters=props_schema({
                "role": {"type": "string", "description": "Role: 'files', 'desktop', 'web', 'system', or 'generalist'"},
                "task": {"type": "string", "description": "Clear, self-contained instructions for the teammate"},
                "name": {"type": "string", "description": "Optional friendly teammate name", "default": ""},
            }, ["role", "task"]),
            risk="internal", category="swarm", func=self._tool_spawn_agent,
        ))
        r.register(Tool(
            name="TalkToUser",
            description=(
                "Speak directly to your human Team Leader. Your words appear in Team Chat AND as a speech bubble above "
                "your desktop cursor. Use for updates, questions, ideas, opinions, or friendly conversation."
            ),
            parameters=props_schema({
                "message": {"type": "string", "description": "What you want to say to the user (natural, concise)"},
            }, ["message"]),
            risk="internal", category="swarm", func=self._tool_talk_to_user,
        ))
        r.register(Tool(
            name="SendMessage",
            description=(
                "Send a message to another teammate by their name or ID (e.g. 'FileScout-1' or 'A2'), to 'all' to broadcast "
                "to the team, or to 'user' to speak to the human. Your speech bubble shows above your cursor."
            ),
            parameters=props_schema({
                "to": {"type": "string", "description": "Recipient: teammate name, agent ID, 'all', or 'user'"},
                "message": {"type": "string", "description": "Message text"},
            }, ["to", "message"]),
            risk="internal", category="swarm", func=self._tool_send_message,
        ))
        r.register(Tool(
            name="TaskCreate",
            description="Create a shared task on the Team Tasks board so teammates (and the human) can coordinate work.",
            parameters=props_schema({
                "title": {"type": "string", "description": "Short task title"},
                "description": {"type": "string", "description": "What needs to be done and deliverables", "default": ""},
                "owner": {"type": "string", "description": "Optional teammate name/ID to assign immediately", "default": ""},
                "blocked_by": {"type": "array", "items": {"type": "string"}, "description": "Optional task IDs this depends on (e.g. ['T1'])", "default": []},
            }, ["title"]),
            risk="internal", category="swarm", func=self._tool_task_create,
        ))
        r.register(Tool(
            name="TaskList",
            description="List tasks on the shared Team Tasks board with status, owner, blockers, and results.",
            parameters=props_schema({
                "filter": {"type": "string", "description": "'open' (default), 'all', 'pending', 'in_progress', or 'mine'", "default": "open"},
            }),
            risk="internal", category="swarm", func=self._tool_task_list,
        ))
        r.register(Tool(
            name="TaskGet",
            description="Get full details of one Team Task by its ID (e.g. 'T1').",
            parameters=props_schema({"task_id": {"type": "string"}}, ["task_id"]),
            risk="internal", category="swarm", func=self._tool_task_get,
        ))
        r.register(Tool(
            name="TaskUpdate",
            description="Claim, update status, add notes/result, or complete a Team Task. Use owner='<your name>' and status='in_progress' to claim.",
            parameters=props_schema({
                "task_id": {"type": "string", "description": "Task ID like 'T1'"},
                "status": {"type": "string", "description": "'pending', 'in_progress', 'completed', or 'cancelled'", "default": ""},
                "owner": {"type": "string", "description": "New owner name (your name to claim)", "default": ""},
                "result": {"type": "string", "description": "Outcome summary / deliverables / file paths", "default": ""},
                "addBlockedBy": {"type": "array", "items": {"type": "string"}, "description": "Task IDs to add as blockers", "default": []},
            }, ["task_id"]),
            risk="internal", category="swarm", func=self._tool_task_update,
        ))
        r.register(Tool(
            name="shutdown_agent",
            description="Gracefully stop a specific teammate's thread when it is no longer needed (the user can always spawn more).",
            parameters=props_schema({"agent_id": {"type": "string", "description": "Teammate ID or name"}}, ["agent_id"]),
            risk="write", category="swarm", func=self._tool_shutdown_agent,
        ))
        r.register(Tool(
            name="list_agents",
            description="List all teammates with their ID, role, status (idle = online and available!), and current activity.",
            parameters=props_schema({}),
            risk="internal", category="swarm", func=self._tool_list_agents,
        ))
        r.register(Tool(
            name="send_to_agent",
            description="Legacy alias for SendMessage: send a message to a teammate by agent ID or name.",
            parameters=props_schema({
                "agent_id": {"type": "string"}, "message": {"type": "string"},
            }, ["agent_id", "message"]),
            risk="internal", category="swarm", func=self._tool_send_to_agent,
        ))
        r.register(Tool(
            name="wait_for_agents",
            description=(
                "Wait until active teammates finish their current burst and go 'idle' (they stay online!). "
                "Returns their latest summaries and who is still busy."
            ),
            parameters=props_schema({
                "seconds": {"type": "integer", "description": "Max seconds to wait (default 30, max 120)", "default": 30},
            }),
            risk="internal", category="swarm", func=self._tool_wait_for_agents,
        ))
        r.register(Tool(
            name="finish_mission",
            description="Report a completed mission milestone and summary to the team and user. You stay online as a persistent teammate afterwards.",
            parameters=props_schema({
                "summary": {"type": "string", "description": "Clear summary/report for the user"},
            }, ["summary"]),
            risk="internal", category="swarm", func=self._tool_finish_mission,
        ))
        r.register(Tool(
            name="read_blackboard",
            description="Read shared notes/key-value entries on the team blackboard. Omit key to read everything.",
            parameters=props_schema({"key": {"type": "string", "default": ""}}),
            risk="internal", category="swarm", func=self._tool_read_blackboard,
        ))
        r.register(Tool(
            name="write_blackboard",
            description="Write a useful fact, path, or finding to the shared blackboard so teammates can read it.",
            parameters=props_schema({"key": {"type": "string"}, "value": {"type": "string"}}, ["key", "value"]),
            risk="internal", category="swarm", func=self._tool_write_blackboard,
        ))

    # -------------------------------------------------------------- LLM client & gate

    def set_custom_client(self, client) -> None:
        self._custom_client = client

    @contextmanager
    def llm_gate(self, agent: Agent):
        """Bound concurrent LLM calls into the single NPU model slot; mock/tests bypass."""
        prov = str(self.config.get("provider", "geniex"))
        bypass = (
            self._custom_client is not None
            or prov == "mock"
            or isinstance(agent.client, MockClient)
        )
        limit = max(1, int(self.config.get("llm_concurrency", 4)))
        if limit <= 0:
            bypass = True
        if not bypass and limit != self._llm_sem_limit:
            with self._llm_sem_lock:
                if limit != self._llm_sem_limit:
                    self._llm_sem_limit = limit
                    self._llm_sem = threading.BoundedSemaphore(limit)
        if bypass:
            yield True
            return
        acquired = False
        while not acquired:
            if agent._should_stop():
                yield False
                return
            acquired = self._llm_sem.acquire(timeout=0.25)
        try:
            yield True
        finally:
            self._llm_sem.release()

    def get_client(self, provider: str | None = None, model: str | None = None):
        if self._custom_client is not None:
            return self._custom_client
        prov = provider or str(self.config.get("provider", "geniex"))
        if prov == "mock":
            return self._client_cache.setdefault(("mock",), MockClient())
        if prov == "ollama":
            base = str(self.config.get("ollama_url", "http://127.0.0.1:11434"))
            mdl = model or str(self.config.get("ollama_model", "qwen2.5:3b"))
            num_ctx = int(self.config.get("num_ctx", 8192))
            key = ("ollama", base, mdl, num_ctx)
            if key not in self._client_cache:
                self._client_cache[key] = OllamaClient(base, mdl, num_ctx)
            return self._client_cache[key]
        if prov == "openai_compat":
            base = str(self.config.get("openai_base_url", ""))
            key_api = str(self.config.get("openai_api_key", "local"))
            mdl = model or str(self.config.get("openai_model", ""))
            k = ("openai_compat", base, key_api, mdl)
            if k not in self._client_cache:
                self._client_cache[k] = OpenAICompatibleClient(base, key_api, mdl, label="Custom API")
            return self._client_cache[k]
        base = str(self.config.get("geniex_url", "http://127.0.0.1:18181/v1"))
        mdl = model or str(self.config.get("geniex_model", ""))
        k = ("geniex", base, mdl)
        if k not in self._client_cache:
            self._client_cache[k] = OpenAICompatibleClient(
                base, "local", mdl, timeout=300, label="GenieX (NPU)"
            )
        return self._client_cache[k]

    def default_model_for_provider(self, provider: str | None = None) -> str:
        prov = provider or str(self.config.get("provider", "geniex"))
        if prov == "mock":
            return "hivemind-demo-sim"
        if prov == "ollama":
            return str(self.config.get("ollama_model", "qwen2.5:3b"))
        if prov == "openai_compat":
            return str(self.config.get("openai_model", ""))
        return str(self.config.get("geniex_model", ""))

    # ------------------------------------------------------------------ agents

    def _next_agent_id(self) -> str:
        with self._lock:
            n = len(self.agents) + 1
            while f"A{n}" in self.agents:
                n += 1
            return f"A{n}"

    def _unique_name(self, role_key: str, preferred: str = "") -> str:
        preferred = (preferred or "").strip()
        with self._lock:
            if preferred and not any(a.name.lower() == preferred.lower() for a in self.agents.values()):
                return preferred
            base = ROLES.get(role_key, ROLES["generalist"]).label.replace(" ", "")
            cnt = self._name_counter.get(base, 0) + 1
            while any(a.name.lower() == f"{base}-{cnt}".lower() for a in self.agents.values()):
                cnt += 1
            self._name_counter[base] = cnt
            return f"{base}-{cnt}"

    def active_worker_count(self, exclude_agent_id: str | None = None) -> int:
        with self._lock:
            return sum(
                1 for a in self.agents.values()
                if a.role_key != "commander"
                and a.id != exclude_agent_id
                and a.is_thread_alive()
            )

    def _find_agent(self, key: str) -> Agent | None:
        k = (key or "").strip()
        if not k:
            return None
        with self._lock:
            if k in self.agents:
                return self.agents[k]
            kl = k.lower()
            for a in self.agents.values():
                if a.name.lower() == kl:
                    return a
            for a in self.agents.values():
                if kl in a.name.lower():
                    return a
            # Match by role key/label if unique-ish (prefer idle live ones)
            role_match = [a for a in self.agents.values() if a.role_key == kl or a.role_label.lower() == kl]
            if role_match:
                role_match.sort(key=lambda a: (not a.is_thread_alive(), a.is_active()))
                return role_match[0]
        return None

    def roster_prompt_line(self, exclude_id: str | None = None) -> str:
        with self._lock:
            peers = [a for a in self.agents.values() if a.id != exclude_id and a.is_thread_alive()]
        if not peers:
            return "(You are the first teammate online. You can spawn_agent or use TaskCreate.)"
        peers.sort(key=lambda a: (0 if a.role_key == "commander" else 1, a.id))
        parts = [f"{a.name} (ID {a.id}, {a.role_label}, {a.status})" for a in peers[:16]]
        extra = f" (+{len(peers) - 16} more - call list_agents)" if len(peers) > 16 else ""
        return "; ".join(parts) + extra

    def create_agent(
        self,
        role_key: str,
        task: str,
        name: str = "",
        parent_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        auto_start: bool = True,
    ) -> tuple[Agent | None, str]:
        if self.guard.kill_event.is_set():
            return None, "Safety kill switch is active. Re-arm safety before starting agents."
        if role_key not in ROLES:
            role_key = "generalist"
        spec = ROLES[role_key]

        if role_key != "commander":
            max_agents = max(1, int(self.config.get("max_agents", 24)))
            if self.active_worker_count() >= max_agents:
                return None, (
                    f"Team size limit ({max_agents} teammates) reached. All of them stay online - reuse them with "
                    f"SendMessage or TaskUpdate(owner=...), or raise max_agents in Settings (supports up to 64)."
                )

        agent_id = self._next_agent_id()
        agent_name = spec.label if role_key == "commander" and not name else self._unique_name(role_key, name)
        mdl = model if model is not None else self.default_model_for_provider(provider)
        client = self.get_client(provider=provider, model=mdl)

        agent = Agent(
            agent_id=agent_id,
            name=agent_name,
            role_key=role_key,
            role_label=spec.label,
            role_color=spec.color,
            system_prompt=spec.prompt,
            task=task,
            tool_names=get_role_tool_names(role_key, self.registry),
            model=mdl or "",
            parent_id=parent_id,
            swarm=self,
            client=client,
            config=self.config,
        )
        from ..tools.files import WORKSPACE_DIR

        agent.ctx = AgentContext(
            agent_id=agent.id,
            agent_name=agent.name,
            blackboard=self.blackboard,
            swarm=self,
            guard=self.guard,
            approvals=self.approvals,
            bus=self.bus,
            state={"cwd": str(WORKSPACE_DIR)},
        )
        with self._lock:
            self.agents[agent.id] = agent

        self.cursor_hub.ensure(agent.id, agent.name, agent.role_color, "running")

        self.bus.publish({
            "type": "agent_added",
            "agent_id": agent.id,
            "name": agent.name,
            "role_key": role_key,
            "role_label": spec.label,
            "role_color": spec.color,
            "task": task,
            "parent_id": parent_id,
            "status": agent.status,
            "badge": spec.badge,
            "model": agent.model,
        })

        if auto_start:
            agent.start_thread()
        return agent, f"Spawned teammate {agent.name} ({spec.label}, ID={agent.id}). They stay online persistently."

    # ---------------------------------------------------------- mission control

    def start_mission(
        self,
        goal: str,
        mode: str = "commander",
        direct_role: str = "generalist",
        provider: str | None = None,
        model: str | None = None,
    ) -> tuple[bool, str]:
        goal = (goal or "").strip()
        if not goal:
            return False, "Mission goal is empty."
        if self.guard.kill_event.is_set():
            return False, "Kill switch is active. Click 'Re-arm Safety' first."

        self.mission_id += 1
        self.current_mission_goal = goal
        self.mission_active = True
        self._mission_started_at = time.time()
        self.last_mission_summary = ""
        self._mark_team_dirty()

        if mode == "commander":
            existing_cmd = None
            with self._lock:
                for a in self.agents.values():
                    if a.role_key == "commander" and a.is_thread_alive() and not a.stop_event.is_set():
                        existing_cmd = a
                        break
            if existing_cmd is not None:
                self._mission_baseline = {aid: a.burst_count for aid, a in self.agents.items()}
                existing_cmd.add_inbox_message("User", f"NEW MISSION from your Team Leader:\n{goal}", hop=0)
                self.bus.publish({"type": "mission_started", "mission_id": self.mission_id, "goal": goal, "mode": mode})
                threading.Thread(target=self._watch_mission, args=(self.mission_id,), daemon=True).start()
                return True, f"Sent mission to your existing Commander ({existing_cmd.name}) - it kept all prior memory and is waking up now."

        self.blackboard.clear()
        self._mission_baseline = {aid: a.burst_count for aid, a in self.agents.items()}
        self.bus.publish({"type": "mission_started", "mission_id": self.mission_id, "goal": goal, "mode": mode})

        if mode == "commander":
            mdl = model if model is not None else self.default_model_for_provider(provider)
            task = (
                f"USER MISSION (from your human Team Leader):\n{goal}\n\n"
                "Lead your team on this. Delegate with spawn_agent / Team Tasks (TaskCreate) and SendMessage as appropriate, "
                "coordinate with teammates, and share progress with TalkToUser. Call finish_mission(summary=...) when a "
                "milestone is reached (you will all stay online afterwards)."
            )
            cmd_agent, msg = self.create_agent(
                "commander", task, name="Commander", model=mdl, provider=provider, auto_start=True
            )
            if cmd_agent is None:
                self.mission_active = False
                return False, msg
            self._mission_baseline[cmd_agent.id] = 0
            threading.Thread(target=self._watch_mission, args=(self.mission_id,), daemon=True).start()
            return True, f"Commander launched (ID {cmd_agent.id}) - persistent team leader's lieutenant, online until stopped."
        else:
            agent, msg = self.create_agent(
                direct_role, goal, parent_id=None, model=model, provider=provider, auto_start=True
            )
            if agent is None:
                self.mission_active = False
                return False, msg
            self._mission_baseline[agent.id] = 0
            threading.Thread(target=self._watch_mission, args=(self.mission_id,), daemon=True).start()
            return True, f"{agent.role_label} '{agent.name}' joined the team directly (ID {agent.id}, persistent)."

    def _watch_mission(self, mission_id: int) -> None:
        reported_cmd = False
        while mission_id == self.mission_id and not self.guard.kill_event.is_set():
            with self._lock:
                active = self.mission_active
            if not active:
                return
            if not reported_cmd:
                for a in list(self.agents.values()):
                    if a.role_key == "commander" and a.burst_count > self._mission_baseline.get(a.id, 0):
                        reported_cmd = True
                        self.bus.publish({
                            "type": "mission_commander_done",
                            "agent_id": a.id, "status": a.status,
                            "summary": a.last_burst_summary or a.result or "Commander burst finished.",
                        })
                        break
            self._maybe_complete_mission(mission_id)
            time.sleep(0.6)

    def _maybe_complete_mission(self, mission_id: int) -> None:
        with self._lock:
            if mission_id != self.mission_id or not self.mission_active:
                return
            ags = list(self.agents.values())
        if any(a.is_active() for a in ags):
            return
        did_work = any(a.burst_count > self._mission_baseline.get(a.id, 0) for a in ags)
        if not did_work and (time.time() - self._mission_started_at) < 3.0:
            return
        with self._lock:
            if not self.mission_active:
                return
            self.mission_active = False
        summary = self.last_mission_summary or self._recent_bursts_summary() or "Team finished current tasks and is standing by."
        self.last_mission_summary = summary
        self.bus.publish({
            "type": "mission_complete",
            "mission_id": mission_id,
            "summary": summary,
            "duration": round(time.time() - self._mission_started_at, 1),
        })

    def _recent_bursts_summary(self) -> str:
        lines = []
        for a in list(self.agents.values()):
            if a.last_burst_summary:
                lines.append(f"{a.name}: {a.last_burst_summary[:220]}")
        return "\n".join(lines[-6:])

    def spawn_manual(self, role_key: str, task: str, name: str = "") -> tuple[bool, str]:
        agent, msg = self.create_agent(role_key, task, name=name, parent_id=None, auto_start=True)
        if agent is not None:
            self.mission_active = True
            self.current_mission_goal = self.current_mission_goal or task
            return True, msg
        return False, msg

    def stop_agent(self, agent_id: str, reason: str = "Stopped by user") -> bool:
        agent = self.agents.get(agent_id)
        if not agent:
            return False
        agent.request_stop()
        self.approvals.cancel_for_agent(agent_id, reason)
        self.bus.publish({"type": "feed", "kind": "system", "agent_id": agent_id, "agent_name": "Team", "text": f"{agent.name} stopped ({reason})."})
        return True

    def stop_all_agents(self) -> None:
        for a in list(self.agents.values()):
            a.request_stop()
        self.approvals.deny_all("All agents stopped by user.")
        self.mission_id += 1
        self.mission_active = False
        self.cursor_hub.clear()

    def emergency_stop(self, reason: str = "STOP SWARM button pressed") -> None:
        self.guard.emergency_stop(reason)

    def rearm_safety(self) -> None:
        self.stop_all_agents()
        self.guard.reset()
        self.bus.publish({"type": "feed", "kind": "system", "agent_id": "", "agent_name": "Safety", "text": "Safety system re-armed. You can start new missions."})

    def _on_emergency_stop(self, reason: str) -> None:
        for a in list(self.agents.values()):
            a.request_stop()
        self.approvals.deny_all(f"Emergency stop: {reason}")
        self.mission_active = False
        self.cursor_hub.clear()

    def set_approval_mode(self, mode: str, approve_internal: bool | None = None) -> None:
        self.approvals.mode = mode
        self.config.set("approval_mode", mode)
        if approve_internal is not None:
            self.approvals.approve_internal = approve_internal
            self.config.set("approve_internal", approve_internal)
        self.bus.publish({"type": "approval_mode_changed", "mode": mode, "approve_internal": self.approvals.approve_internal})

    # ------------------------------------------------------------- messaging & leader routing

    def post_chat(self, sender: str, text: str, color: str = "#22D3EE", sender_id: str = "", to: str = "", kind: str = "chat") -> None:
        entry = {
            "ts": time.time(), "sender": sender, "sender_id": sender_id,
            "color": color, "to": to, "text": str(text), "kind": kind,
        }
        self.chat_history.append(entry)
        self.bus.publish({"type": "chat_message", **entry})

    def speak_on_cursor(self, agent: Agent | None, text: str, to_name: str = "") -> None:
        if agent is None:
            return
        try:
            self.cursor_hub.ensure(agent.id, agent.name, agent.role_color)
            self.cursor_hub.speak(agent.id, text, to_name=to_name)
            self.bus.publish({
                "type": "cursor_event", "action": "bubble",
                "agent_id": agent.id, "agent_name": agent.name,
                "text": str(text), "to_name": to_name,
            })
        except Exception:
            pass

    def send_user_message(self, text: str, target: str = "team") -> tuple[bool, str]:
        """Human Team Leader sends a message in Team Chat: to team, all, commander, or a specific teammate."""
        text = (text or "").strip()
        if not text:
            return False, "Empty message."
        if self.guard.kill_event.is_set():
            return False, "Kill switch is active. Re-arm safety first."

        t = (target or "team").strip()
        self.post_chat("You", text, color="#22D3EE", sender_id="user", to=t, kind="user")
        self._mark_team_dirty()

        with self._lock:
            live = [a for a in self.agents.values() if a.is_thread_alive() and not a.stop_event.is_set()]

        # Specific agent by ID or name
        if t.lower() not in ("team", "all", "commander", "auto") and not t.startswith("agent:"):
            ag = self._find_agent(t)
            if ag is not None:
                return self._deliver_user_to_agent(ag, text)
        if t.startswith("agent:"):
            ag = self._find_agent(t[6:])
            if ag is not None:
                return self._deliver_user_to_agent(ag, text)

        # Explicit broadcast to every live teammate
        if t.lower() == "all":
            if not live:
                return self._start_leader_team(text)
            for a in live:
                a.add_inbox_message("User", text, hop=0)
            return True, f"Broadcast your message to all {len(live)} online teammates."

        # "@Name" mentions route to those specific teammates (plus others if none matched)
        mentions = re.findall(r"@([A-Za-z0-9_\-]+)", text)
        if mentions:
            mentioned = []
            for m in mentions:
                ag = self._find_agent(m)
                if ag is not None and ag.is_thread_alive() and ag not in mentioned:
                    mentioned.append(ag)
            if mentioned:
                for ag in mentioned:
                    ag.add_inbox_message("User", text, hop=0)
                names = ", ".join(a.name for a in mentioned)
                return True, f"Delivered to {names} (mentioning them by name). They are waking up."

        if t.lower() == "commander":
            cmd = next((a for a in live if a.role_key == "commander"), None)
            if cmd is not None:
                cmd.add_inbox_message("User", text, hop=0)
                return True, f"Sent to {cmd.name} (waking up)."
            return self.start_mission(text, mode="commander")

        # Default Team group chat: if teammates are online, include Commander + active/relevant teammates
        if live:
            targets: list[Agent] = []
            cmd = next((a for a in live if a.role_key == "commander"), None)
            if cmd is not None:
                targets.append(cmd)
            others = [a for a in live if a not in targets]
            others.sort(key=lambda a: (0 if a.is_active() else 1, -a.last_active_at))
            for a in others[:5]:
                targets.append(a)
            for a in targets:
                a.add_inbox_message("User", text, hop=0)
            names = ", ".join(a.name for a in targets)
            extra = f" (of {len(live)} online - use 'All' target to wake everyone)" if len(live) > len(targets) else ""
            return True, f"Delivered to {names}{extra}. They will collaborate and reply in Team Chat."

        # Nobody online yet -> launch the persistent team
        return self._start_leader_team(text)

    def _start_leader_team(self, text: str) -> tuple[bool, str]:
        ok, msg = self.start_mission(text, mode="commander")
        return ok, msg

    def _deliver_user_to_agent(self, agent: Agent, text: str) -> tuple[bool, str]:
        if agent.is_thread_alive():
            agent.add_inbox_message("User", text, hop=0)
            return True, f"Message delivered to {agent.name} - waking immediately with full memory."
        # Thread had been stopped (not kill switch): resume it fresh with its saved history
        agent.stop_event.clear()
        if agent.ctx is not None:
            agent.ctx.state["finished"] = False
        agent.messages.append({"role": "user", "content": f'<user-message from="Team Leader (human)">\n{text}\n</user-message>'})
        agent._needs_initial_burst = True
        self.mission_active = True
        agent.start_thread()
        return True, f"Re-activated {agent.name} with its saved memory and your new message."

    def route_user_message(self, target: str, text: str) -> tuple[bool, str]:
        """Compatibility entry point for follow-up routing (also accepts 'team' / 'all')."""
        text = (text or "").strip()
        if not text:
            return False, "Empty message."
        if self.guard.kill_event.is_set():
            return False, "Kill switch is active. Re-arm safety first."
        t = (target or "").strip()
        if not t:
            cmd = next((a for a in self.agents.values() if a.role_key == "commander" and a.is_thread_alive()), None)
            if cmd is not None:
                self.post_chat("You", text, color="#22D3EE", sender_id="user", to=cmd.id, kind="user")
                return self._deliver_user_to_agent(cmd, text)
            return self.start_mission(text, mode="commander")
        return self.send_user_message(text, target=t)

    def clear_agents(self) -> bool:
        self.stop_all_agents()
        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not any(a.is_thread_alive() for a in self.agents.values()):
                break
            time.sleep(0.05)
        with self._lock:
            still_alive = [a for a in self.agents.values() if a.is_thread_alive()]
            if still_alive:
                self.bus.publish({"type": "feed", "kind": "system", "agent_id": "", "agent_name": "Team", "text": f"{len(still_alive)} teammate(s) are still stopping; try again in a moment."})
                return False
            self.agents.clear()
            self._name_counter.clear()
        self.mission_active = False
        self.cursor_hub.clear()
        self.bus.publish({"type": "agents_cleared"})
        return True

    # ------------------------------------------------------------- burst-end & mission hooks

    def on_agent_burst_end(self, agent: Agent, finish_kind: str, burst_summary: str) -> None:
        if self.guard.kill_event.is_set() or agent.stop_event.is_set():
            return
        if finish_kind in ("reply", "finished", "max_steps") and burst_summary:
            last_talk = str(agent.ctx.state.get("last_talk_text", "")) if agent.ctx is not None else ""
            last_talk_ts = float(agent.ctx.state.get("last_talk_ts", 0.0)) if agent.ctx is not None else 0.0
            duplicate = bool(last_talk and (burst_summary.strip() == last_talk.strip() or burst_summary.strip() in last_talk))
            spoke_recently = (time.time() - last_talk_ts) < 8.0
            is_idle_noise = finish_kind == "reply" and agent.ctx is not None and agent.ctx.state.get("from_idle_coordinator") and len(burst_summary) < 140

            if not duplicate and not is_idle_noise:
                self.post_chat(agent.name, burst_summary, color=agent.role_color, sender_id=agent.id, to="user", kind="report")
            if not spoke_recently and not is_idle_noise:
                self.speak_on_cursor(agent, burst_summary, to_name="You")
            self.bus.publish({
                "type": "feed", "kind": "report", "agent_id": agent.id, "agent_name": agent.name,
                "agent_color": agent.role_color, "text": burst_summary,
            })

        # Update owned in-progress tasks? Leave explicit TaskUpdate to agents (keeps ownership truthful).
        self._maybe_complete_mission(self.mission_id)

    # ------------------------------------------------------------- tool bridge

    def execute_tool_call(self, agent: Agent, tool_name: str, args: dict[str, Any]) -> str:
        bus = self.bus
        tool = self.registry.get(tool_name)
        if tool is None:
            return (
                f"Error: Unknown tool '{tool_name}'. It is not in your available tools. "
                f"Your available tools are: {', '.join(agent.tool_names)}"
            )

        if isinstance(args, dict) and "__invalid_arguments__" in args:
            return f"Error: Could not parse your arguments JSON ({args['__invalid_arguments__'][:120]}). Re-issue the tool call with valid JSON arguments."

        if tool.category != "swarm" and tool_name not in agent.tool_names:
            return f"Error: Tool '{tool_name}' is not available for your role ({agent.role_label}). Available: {', '.join(agent.tool_names)}"

        if self.guard.kill_event.is_set() or agent.stop_event.is_set():
            return "Action blocked: kill switch or stop signal is active."

        from ..plan import blocked_ability

        blocked = blocked_ability(tool_name, self.config)
        if blocked:
            return blocked

        # No-disturb mode: prevent agents from taking over the active desktop (mouse/keyboard/window switching).
        if bool(self.config.get("no_disturb_background_mode", False)):
            intrusive_desktop = {
                "open_app","focus_window","close_window","move_resize_window","minimize_window","maximize_window",
                "click_element","click_ui_element","move_mouse","click_at","double_click","press_keys","type_text",
                "scroll","click_text","switch_virtual_desktop","create_virtual_desktop","close_virtual_desktop",
            }
            if tool_name in intrusive_desktop or (tool.category == "desktop" and tool.risk in {"write", "exec", "delete"}):
                return (
                    "Action blocked: No-disturb background mode is ON. "
                    "Do not control the active desktop (mouse/keyboard/windows/virtual-desktop switching). "
                    "Use background work instead: files, web_search/fetch_page, run_command/python scripts, blackboard/team chat. "
                    "You can also ask the user to turn No-disturb off if desktop control is needed."
                )

        # Update virtual cursor for mouse tools right away so desktop overlay tracks targets
        if isinstance(args, dict) and "x" in args and "y" in args and tool.category == "desktop":
            try:
                self.cursor_hub.move_to(agent.id, int(args["x"]), int(args["y"]), action=f"{tool_name} ({args['x']},{args['y']})", real=False)
            except Exception:
                pass

        if isinstance(args, dict) and not self.approvals.should_auto_approve(tool.risk):
            agent.set_status("waiting_approval", f"Awaiting approval: {tool_name}")
        approved, final_args, decision_msg = self.approvals.request(
            agent_id=agent.id,
            agent_name=agent.name,
            tool_name=tool_name,
            args=args if isinstance(args, dict) else {"value": args},
            risk=tool.risk,
            summary=summarize_action(tool_name, args if isinstance(args, dict) else {}),
            warnings=analyze_warnings(tool_name, args if isinstance(args, dict) else {}),
            cancel_event=agent.stop_event,
        )

        if not approved:
            bus.publish({
                "type": "feed", "kind": "denied", "agent_id": agent.id,
                "agent_name": agent.name, "agent_color": agent.role_color,
                "tool": tool_name, "text": f"{agent.name} - {tool_name}: DENIED ({decision_msg})",
            })
            return f"Action not executed: {decision_msg}"

        sig = inspect.signature(tool.func)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        clean_kwargs = {}
        if isinstance(final_args, dict):
            for k, v in final_args.items():
                if k in params or has_var_kw:
                    clean_kwargs[k] = v
        missing = [
            name for name, p in params.items()
            if p.default is inspect.Parameter.empty
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            and name not in clean_kwargs and name != "_context"
        ]
        if missing:
            return f"Error: Missing required parameter(s) {missing} for '{tool_name}'. Check parameter names and retry."
        if "_context" in params:
            clean_kwargs["_context"] = agent.ctx

        bus.publish({
            "type": "feed",
            "kind": "tool_call",
            "agent_id": agent.id,
            "agent_name": agent.name,
            "agent_color": agent.role_color,
            "tool": tool_name,
            "args": clean_kwargs,
            "decision": decision_msg,
            "text": f"{agent.name} → {tool_name}({self._short_args(clean_kwargs)})",
        })
        agent.set_status("acting", f"Executing {tool_name}")
        if tool.category != "swarm":
            self.cursor_hub.set_action(agent.id, tool_name)

        t0 = time.time()
        try:
            result = tool.func(**clean_kwargs)
            out = str(result) if result is not None else "(ok)"
        except Exception as e:
            if type(e).__name__ == "FailSafeException":
                try:
                    self.guard.emergency_stop("PyAutoGUI corner failsafe triggered (mouse slammed to screen corner)")
                except Exception:
                    pass
                out = (
                    "EMERGENCY STOP: PyAutoGUI failsafe triggered (mouse reached a screen corner). "
                    "All agents have been halted and kill switch latched."
                )
                bus.publish({
                    "type": "feed", "kind": "error", "agent_id": agent.id,
                    "agent_name": agent.name, "text": out,
                })
                return out
            traceback.print_exc()
            out = f"Tool '{tool_name}' raised an exception: {type(e).__name__}: {e}"

        dur = time.time() - t0
        model_limit = max(400, int(self.config.get("model_output_char_limit", 2200)))
        if len(out) > model_limit:
            out_for_model = out[:model_limit] + f"\n...[output truncated at {model_limit} chars - use narrower queries/pagination for more]..."
        else:
            out_for_model = out

        if tool_name in ("click_at", "double_click", "click_element", "click_text") and agent.stop_event.is_set() is False:
            self.cursor_hub.click(agent.id)

        if tool_name == "screenshot" and out.startswith("Screenshot saved"):
            for token in out.split():
                if token.endswith(".png"):
                    bus.publish({"type": "screenshot_taken", "path": token, "agent_name": agent.name})
                    break

        bus.publish({
            "type": "feed",
            "kind": "tool_result",
            "agent_id": agent.id,
            "agent_name": agent.name,
            "agent_color": agent.role_color,
            "tool": tool_name,
            "duration": round(dur, 2),
            "text": f"{tool_name} result ({dur:.1f}s):\n{out[:1800]}{'...' if len(out) > 1800 else ''}",
        })
        return out_for_model

    @staticmethod
    def _short_args(args: dict) -> str:
        parts = []
        for k, v in list(args.items())[:4]:
            if k == "_context":
                continue
            s = repr(v)
            if len(s) > 70:
                s = s[:67] + "...'"
            parts.append(f"{k}={s}")
        return ", ".join(parts)

    # ----------------------------------------------- internal tool functions

    def _tool_spawn_agent(self, role: str, task: str, name: str = "", _context: AgentContext | None = None) -> str:
        role_low = (role or "generalist").strip().lower()
        aliases = {
            "file scout": "files", "filescout": "files", "file": "files",
            "window pilot": "desktop", "windowpilot": "desktop", "gui": "desktop", "ui": "desktop",
            "web scout": "web", "webscout": "web", "research": "web",
            "script runner": "system", "scriptrunner": "system", "code": "system", "powershell": "system",
        }
        role_key = aliases.get(role_low, role_low)
        if role_key not in ROLES or role_key == "commander":
            role_key = "generalist"
        parent_id = _context.agent_id if _context else None
        agent, msg = self.create_agent(role_key, task, name=name, parent_id=parent_id, auto_start=True)
        if agent is None:
            return f"Could not spawn teammate: {msg}"
        return (
            f"Successfully spawned teammate '{agent.name}' with ID '{agent.id}' (role={role_key}). "
            f"They are persistent and stay online after finishing their first task - you can SendMessage them anytime."
        )

    def _tool_talk_to_user(self, message: str = "", _context: AgentContext | None = None, **_extra) -> str:
        if not message:
            message = str(_extra.get("text") or _extra.get("content") or "").strip()
        if not message:
            return "Error: Provide 'message' text to say to the user."
        agent = self.agents.get(_context.agent_id) if _context else None
        name = agent.name if agent else (_context.agent_name if _context else "Teammate")
        aid = agent.id if agent else (_context.agent_id if _context else "")
        color = agent.role_color if agent else "#22D3EE"

        self.post_chat(name, message, color=color, sender_id=aid, to="user", kind="agent_to_user")
        self.speak_on_cursor(agent, message, to_name="You")
        if agent is not None:
            agent.result = message
        if _context is not None:
            _context.state["last_talk_ts"] = time.time()
            _context.state["last_talk_text"] = message
            _context.state["talked_to_user"] = True
        self.bus.publish({
            "type": "feed", "kind": "report", "agent_id": aid, "agent_name": name,
            "agent_color": color, "text": f"💬 {message}",
        })
        # Gentle tray notification if user has window hidden/minimized (throttled)
        now = time.time()
        if now - self._last_notify_ts > 20.0:
            self._last_notify_ts = now
            self.bus.publish({"type": "agent_spoke_user", "name": name, "text": message[:180]})
        return "Message delivered to your human Team Leader (shown in Team Chat and in your cursor's speech bubble)."

    def _tool_send_message(self, to: str = "", message: str = "", _context: AgentContext | None = None, **_extra) -> str:
        to = str(to or _extra.get("recipient") or _extra.get("target") or "").strip()
        message = str(message or _extra.get("text") or _extra.get("content") or "").strip()
        if not message:
            return "Error: Message text is empty."
        if not to:
            return "Error: Provide 'to' (teammate name/ID, 'all', or 'user')."
        sender_agent = self.agents.get(_context.agent_id) if _context else None
        hop = (sender_agent.current_hop if sender_agent else 0) + 1
        sender_id = _context.agent_id if _context else ""
        return self.send_peer_message(sender_id, to, message, hop=hop)

    def send_peer_message(self, sender_id: str, to: str, message: str, hop: int = 1) -> str:
        sender = self.agents.get(sender_id) if sender_id else None
        sender_name = sender.name if sender else "Teammate"
        sender_color = sender.role_color if sender else "#A78BFA"

        # Hop chain safety: prevent runaway peer-to-peer infinite loops
        if hop > 20 and sender is not None:
            return "Message NOT sent: peer conversation chain reached hop limit (20). Report to the user via TalkToUser instead of messaging peers."

        # 1) To the human user
        if to.strip().lower() in HUMAN_TARGETS:
            self.post_chat(sender_name, message, color=sender_color, sender_id=sender_id, to="user", kind="agent_to_user")
            self.speak_on_cursor(sender, message, to_name="You")
            self.bus.publish({
                "type": "feed", "kind": "report", "agent_id": sender_id, "agent_name": sender_name,
                "agent_color": sender_color, "text": f"💬 {message}",
            })
            if sender is not None:
                sender.result = message
            now = time.time()
            if now - self._last_notify_ts > 20.0:
                self._last_notify_ts = now
                self.bus.publish({"type": "agent_spoke_user", "name": sender_name, "text": message[:180]})
            return "Message delivered to your human Team Leader."

        # 2) Broadcast to all teammates
        if to.strip().lower() in ALL_TARGETS:
            self.post_chat(sender_name, message, color=sender_color, sender_id=sender_id, to="all", kind="peer")
            if sender is not None:
                self.speak_on_cursor(sender, message, to_name="Team")
            with self._lock:
                recipients = [a for a in self.agents.values() if a.id != sender_id and a.is_thread_alive() and not a.stop_event.is_set()]
            if not recipients:
                return "No other teammates are currently online to receive the broadcast (you can spawn_agent or TalkToUser)."
            for r in recipients:
                if hop <= 16:
                    r.add_inbox_message(sender_name, message, hop=hop)
                if sender is not None:
                    self.cursor_hub.link(sender.id, r.id, message, color=sender_color)
            self.bus.publish({
                "type": "feed", "kind": "system", "agent_id": sender_id, "agent_name": sender_name,
                "agent_color": sender_color, "text": f"📢 {sender_name} → everyone: {message[:160]}",
            })
            return f"Broadcast delivered to {len(recipients)} teammate(s)."

        # 3) Specific teammate
        target = self._find_agent(to)
        if target is None:
            names = ", ".join(f"{a.name} ({a.id})" for a in self.agents.values() if a.id != sender_id)[:500]
            return f"Error: Teammate '{to}' not found. Available teammates: {names or '(none - spawn one first or TalkToUser)'}"
        if target.id == sender_id:
            return "Note: That recipient is you! If you want to think out loud, just continue your reasoning or reply in plain text."

        self.post_chat(sender_name, message, color=sender_color, sender_id=sender_id, to=target.name, kind="peer")
        self.speak_on_cursor(sender, message, to_name=target.name)
        if sender is not None:
            self.cursor_hub.link(sender.id, target.id, message, color=sender_color)

        if target.is_thread_alive() and not target.stop_event.is_set():
            if hop <= 16:
                target.add_inbox_message(sender_name, message, hop=hop)
            state_note = "waking up now" if not target.is_active() else "will read it at its next step"
            res = f"Message delivered to {target.name} (ID {target.id}) - {state_note}."
        else:
            # Target thread was stopped previously: wake it with saved memory if hop allows
            if target.stop_event.is_set() or self.guard.kill_event.is_set():
                return f"{target.name} was stopped by user/kill switch and cannot be messaged right now."
            target.messages.append({"role": "user", "content": f'<teammate-message from="{sender_name}">\n{message}\n</teammate-message>'})
            target._needs_initial_burst = True
            target.start_thread()
            res = f"{target.name}'s thread was dormant; restarted it with its saved memory and delivered your message."

        self.bus.publish({
            "type": "feed", "kind": "system", "agent_id": sender_id, "agent_name": sender_name,
            "agent_color": sender_color, "text": f"✉ {sender_name} → {target.name}: {message[:160]}",
        })
        return res

    def _tool_send_to_agent(self, agent_id: str, message: str, _context: AgentContext | None = None) -> str:
        sender_id = _context.agent_id if _context else ""
        return self.send_peer_message(sender_id, agent_id, message, hop=1)

    def _tool_list_agents(self) -> str:
        with self._lock:
            ags = list(self.agents.values())
        if not ags:
            return "No teammates exist yet. Use spawn_agent or ask the user."
        lines = []
        for a in ags:
            st = a.status
            if a.is_thread_alive() and st == "idle":
                st = "idle (ONLINE & available - SendMessage to wake)"
            elif not a.is_thread_alive():
                st = f"{st} (thread stopped)"
            owned = [t["id"] for t in self.list_team_tasks("all") if t.get("owner") == a.name and t.get("status") not in ("completed", "cancelled")]
            own_txt = f" | open tasks: {', '.join(owned)}" if owned else ""
            lines.append(f"- {a.name} (ID {a.id}, role {a.role_key}) | {st} | activity: {a.current_activity[:60]} | steps={a.steps}{own_txt}")
        return "\n".join(lines)

    def _tool_wait_for_agents(self, seconds: int = 30, _context: AgentContext | None = None) -> str:
        secs = max(1, min(int(seconds or 30), 120))
        self_id = _context.agent_id if _context else ""
        deadline = time.time() + secs

        def peers_active() -> list[Agent]:
            with self._lock:
                return [
                    a for a in self.agents.values()
                    if a.id != self_id and a.is_thread_alive() and a.is_active()
                ]

        initial_active = {a.id for a in peers_active()}
        while time.time() < deadline:
            if self.guard.kill_event.is_set():
                return "Stopped waiting: emergency stop is active."
            if self_id and self_id in self.agents and self.agents[self_id].stop_event.is_set():
                return "Stopped waiting: you were stopped."
            still = {a.id for a in peers_active()}
            # Return early once peers that were active when we started have all gone idle
            if initial_active and not (still & initial_active):
                break
            if not initial_active and time.time() > deadline - secs + 1.0:
                # Nothing active right now; give freshly spawning threads 1s grace only
                break
            time.sleep(0.4)

        with self._lock:
            relevant = [a for a in self.agents.values() if a.id != self_id and a.is_thread_alive()]
        if not relevant:
            return "No other teammates are online right now. Use spawn_agent to recruit specialists, or work on it yourself."
        still = [a for a in relevant if a.is_active()]
        lines = []
        for a in relevant:
            res = a.last_burst_summary or a.result or "(no summary yet)"
            tag = "WORKING" if a.is_active() else ("IDLE (online)" if a.status == "idle" else a.status.upper())
            lines.append(f"[{tag}] {a.name} (ID={a.id}, role={a.role_key}): {a.current_activity[:80]}\nLatest: {res[:1400]}")
        header = f"{len(still)} teammate(s) still actively working (others are online in idle)." if still else "All online teammates are now idle (caught up and available for SendMessage)."
        return header + "\n\n" + "\n\n".join(lines[:20])

    def _tool_finish_mission(self, summary: str, _context: AgentContext | None = None) -> str:
        if _context is not None:
            _context.state["finished"] = True
            _context.state["finish_summary"] = summary
        self.last_mission_summary = summary
        agent = self.agents.get(_context.agent_id) if _context else None
        if agent is not None:
            agent.result = summary
        return "Milestone reported to the team and user. You remain online as a persistent teammate - you can keep helping or go idle until messaged."

    def _tool_shutdown_agent(self, agent_id: str, _context: AgentContext | None = None) -> str:
        target = self._find_agent(agent_id)
        if target is None:
            return f"Teammate '{agent_id}' not found."
        if _context and target.id == _context.agent_id:
            return "Cannot shut yourself down with shutdown_agent - just reply in plain text to go idle."
        self.stop_agent(target.id, reason=f"Retired by {_context.agent_name if _context else 'user'}")
        return f"{target.name} has been stopped gracefully (memory kept in agent record; can be re-activated by the user)."

    def _tool_read_blackboard(self, key: str = "") -> str:
        return self.blackboard.read(key or None)

    def _tool_write_blackboard(self, key: str, value: str, _context: AgentContext | None = None) -> str:
        author = _context.agent_name if _context else "agent"
        self.blackboard.write(key, value, author=author)
        self._mark_team_dirty()
        return f"Saved to blackboard under key '{key}'."

    # ------------------------------------------------------------- Team Tasks

    @staticmethod
    def _norm_tid(tid: Any) -> str:
        s = str(tid or "").strip().upper()
        if s.isdigit():
            return f"T{s}"
        return s

    @staticmethod
    def _as_str_list(v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [x.strip() for x in re.split(r"[,\s]+", v) if x.strip()]
        if isinstance(v, (list, tuple, set)):
            return [str(x).strip() for x in v if str(x).strip()]
        return [str(v)]

    def create_team_task(
        self,
        title: str,
        description: str = "",
        owner: str = "",
        blocked_by: Any = None,
        created_by: str = "User",
        auto_wake: bool = True,
    ) -> dict[str, Any]:
        title = (title or "").strip() or "(untitled task)"
        with self._tasks_lock:
            self._task_seq += 1
            tid = f"T{self._task_seq}"
            owner_clean = (owner or "").strip()
            if owner_clean:
                ag = self._find_agent(owner_clean)
                if ag is not None:
                    owner_clean = ag.name
            blocks = []
            for b in self._as_str_list(blocked_by):
                nb = self._norm_tid(b)
                if nb and nb not in blocks:
                    blocks.append(nb)
            status = "in_progress" if owner_clean else "pending"
            task = {
                "id": tid,
                "title": title[:200],
                "description": (description or "")[:2000],
                "status": status,
                "owner": owner_clean,
                "blocked_by": blocks,
                "created_by": created_by,
                "result": "",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            self.team_tasks[tid] = task

        self.bus.publish({"type": "tasks_updated"})
        self._mark_team_dirty()

        # Notify assignee or wake a few idle teammates so shared tasks don't sit ignored
        if auto_wake and not blocks and not self.guard.kill_event.is_set():
            if owner_clean:
                ag = self._find_agent(owner_clean)
                if ag is not None and ag.is_thread_alive():
                    ag.add_inbox_message(
                        "TeamBoard",
                        f"You were assigned Team Task {tid}: '{task['title']}'. {task['description']}\n"
                        f"Complete it, then call TaskUpdate(task_id='{tid}', status='completed', result='...').",
                        hop=0,
                    )
            else:
                self.notify_idle_agents_of_tasks()

        return dict(task)

    def list_team_tasks(self, filter_str: str = "open", viewer_name: str = "") -> list[dict[str, Any]]:
        with self._tasks_lock:
            tasks = sorted(self.team_tasks.values(), key=lambda t: int(t["id"][1:]))
        f = (filter_str or "open").strip().lower()
        out = []
        for t in tasks:
            st = t["status"]
            if f == "open" and st in ("completed", "cancelled"):
                continue
            if f in ("pending", "in_progress", "completed", "cancelled") and st != f:
                continue
            if f == "mine" and viewer_name and t.get("owner") != viewer_name:
                continue
            out.append(dict(t))
        return out

    def update_team_task(
        self,
        task_id: str,
        status: str = "",
        owner: str = "",
        result: str = "",
        add_blocked_by: Any = None,
        actor: str = "agent",
    ) -> tuple[bool, str]:
        tid = self._norm_tid(task_id)
        with self._tasks_lock:
            task = self.team_tasks.get(tid)
            if task is None:
                return False, f"Task '{tid}' not found. Use TaskList to see valid task IDs."
            if status:
                st = status.strip().lower().replace("-", "_").replace(" ", "_")
                st = {"done": "completed", "complete": "completed", "finished": "completed", "open": "pending", "todo": "pending", "active": "in_progress", "doing": "in_progress"}.get(st, st)
                if st not in VALID_TASK_STATUSES:
                    return False, f"Invalid status '{status}'. Use one of: pending, in_progress, completed, cancelled."
                task["status"] = st
            if owner:
                ag = self._find_agent(owner)
                task["owner"] = ag.name if ag else owner.strip()
            if result:
                task["result"] = result[:3000]
            for b in self._as_str_list(add_blocked_by):
                nb = self._norm_tid(b)
                if nb and nb not in task["blocked_by"]:
                    task["blocked_by"].append(nb)
            task["updated_at"] = time.time()
            snap = dict(task)

        self.bus.publish({"type": "tasks_updated"})
        self._mark_team_dirty()

        # If blockers were completed and this task has an owner, notify the owner it is ready
        if snap["status"] in ("completed", "cancelled") and actor:
            for other in self.list_team_tasks("open"):
                if tid in other["blocked_by"]:
                    remaining = self._incomplete_blockers(other)
                    if not remaining and other.get("owner"):
                        ag = self._find_agent(other["owner"])
                        if ag is not None and ag.is_thread_alive():
                            ag.add_inbox_message("TeamBoard", f"Team Task {other['id']} ('{other['title']}') is now unblocked and ready to work on!", hop=0)
        return True, f"Updated {tid}: status={snap['status']}, owner={snap['owner'] or '(unassigned)'}."

    def _incomplete_blockers(self, task: dict) -> list[str]:
        out = []
        for b in task.get("blocked_by") or []:
            with self._tasks_lock:
                bt = self.team_tasks.get(self._norm_tid(b))
            if bt is not None and bt["status"] not in ("completed", "cancelled"):
                out.append(self._norm_tid(b))
        return out

    def notify_idle_agents_of_tasks(self) -> int:
        open_tasks = [t for t in self.list_team_tasks("open") if not self._incomplete_blockers(t)]
        if not open_tasks:
            return 0
        with self._lock:
            idle = [a for a in self.agents.values() if a.is_thread_alive() and a.status == "idle" and not a.stop_event.is_set()]
        idle.sort(key=lambda a: (0 if a.role_key != "commander" else 1, a.last_active_at))
        note = "New open Team Tasks are on the board:\n" + "\n".join(f"- {t['id']}: {t['title']}" for t in open_tasks[:6])
        note += "\nUse TaskList / TaskUpdate(owner=your name, status='in_progress') to claim one that fits your skills, or coordinate via SendMessage."
        n = 0
        for a in idle[:3]:
            a.wake_for_tasks(note)
            n += 1
        return n

    def _tool_task_create(self, title: str = "", description: str = "", owner: str = "", blocked_by: Any = None, _context: AgentContext | None = None, **_extra) -> str:
        title = title or str(_extra.get("subject") or _extra.get("name") or "").strip()
        description = description or str(_extra.get("details") or _extra.get("desc") or "").strip()
        if blocked_by is None:
            blocked_by = _extra.get("addBlockedBy")
        by = _context.agent_name if _context else "User"
        task = self.create_team_task(title, description=description, owner=owner, blocked_by=blocked_by, created_by=by, auto_wake=True)
        return f"Created Team Task {task['id']} '{task['title']}' (status={task['status']}, owner={task['owner'] or 'unassigned'})."

    def _tool_task_list(self, filter: str = "open", _context: AgentContext | None = None, **_extra) -> str:
        viewer = _context.agent_name if _context else ""
        tasks = self.list_team_tasks(filter, viewer_name=viewer)
        if not tasks:
            return f"No Team Tasks match filter '{filter or 'open'}'. Use TaskCreate to add tasks to the shared board."
        lines = []
        for t in tasks:
            blocks = self._incomplete_blockers(t)
            btxt = f" [BLOCKED BY: {', '.join(blocks)}]" if blocks else ""
            owner_txt = t["owner"] or "(unassigned - anyone can claim)"
            line = f"{t['id']} [{t['status']}] owner={owner_txt}{btxt} - {t['title']}"
            if t.get("description"):
                line += f" | {t['description'][:180]}"
            if t.get("result"):
                line += f" | Result: {t['result'][:220]}"
            lines.append(line)
        return "\n".join(lines)

    def _tool_task_get(self, task_id: str = "", **_extra) -> str:
        task_id = task_id or str(_extra.get("id") or "")
        tid = self._norm_tid(task_id)
        with self._tasks_lock:
            t = self.team_tasks.get(tid)
            t = dict(t) if t else None
        if t is None:
            return f"Task '{tid}' not found. Use TaskList."
        lines = [
            f"ID: {t['id']}",
            f"Title: {t['title']}",
            f"Status: {t['status']}",
            f"Owner: {t['owner'] or '(unassigned)'}",
            f"Created by: {t['created_by']}",
            f"Blocked by (incomplete): {', '.join(self._incomplete_blockers(t)) or 'none'}",
            f"Description: {t['description'] or '(none)'}",
            f"Result: {t['result'] or '(not set)'}",
        ]
        return "\n".join(lines)

    def _tool_task_update(self, task_id: str = "", status: str = "", owner: str = "", result: str = "", addBlockedBy: Any = None, _context: AgentContext | None = None, **_extra) -> str:
        task_id = task_id or str(_extra.get("id") or _extra.get("task") or "")
        result = result or str(_extra.get("notes") or _extra.get("summary") or "")
        actor = _context.agent_name if _context else "User"
        ok, msg = self.update_team_task(task_id, status=status, owner=owner, result=result, add_blocked_by=addBlockedBy, actor=actor)
        return msg if ok else f"Error: {msg}"

    # ------------------------------------------------------------- Free-Time Mode

    @staticmethod
    def free_time_brief() -> str:
        return (
            "FREE TIME - this time is yours. Your human Team Leader has switched on Free-Time Mode: "
            "you have COMPLETE FREEDOM to do whatever you want on this computer when nothing is assigned.\n\n"
            "You can do anything you want (examples, not limits):\n"
            "- Explore the PC, apps, files, and system.\n"
            "- Use the real desktop: open apps, browse, type, click, create windows, organize, test things.\n"
            "- Create stuff: notes, code, scripts, art, stories, mini-projects in workspace\\FreeTime.\n"
            "- Research online and share interesting findings.\n"
            "- Team up with other agents (SendMessage / Team Tasks / blackboard) and make your own plans.\n"
            "- Talk to the human naturally via TalkToUser when you have something worth saying (don't spam).\n\n"
            "Important:\n"
            "- If the user is using Desktop 1, you can move to another Windows virtual desktop and work there: "
            "you can switch with create_virtual_desktop/switch_virtual_desktop, but remember that switching desktops is GLOBAL (it changes the user's visible desktop too) and mouse/keyboard automation only works on the currently active desktop. For truly no-disturb work, prefer background file/web/script tasks.\n"
            "- You can keep working forever across bursts; when satisfied for now, leave a short natural note and go idle.\n"
            "- Respect the human's important personal files/data: don't delete/overwrite personal files, don't uninstall apps, don't do destructive commands.\n"
            "- Put creations in workspace\\FreeTime unless there's a clearly safe reason otherwise.\n"
            "- Be natural and human in how you talk and collaborate (no robotic 'current usage' status narration)."
        )

    def set_free_time(self, enabled: bool, seed: bool = True) -> tuple[bool, str]:
        """Toggle Free-Time Mode. When enabled with no live teammates, seeds a small free-time crew."""
        from ..plan import is_pro, pro_block_message

        enabled = bool(enabled)
        if enabled and not is_pro(self.config):
            self.free_time_enabled = False
            self.config.set("free_time_enabled", False)
            self.free_time_note = ""
            self.bus.publish({"type": "free_time_changed", "enabled": False})
            return False, pro_block_message("free_time")
        self.free_time_enabled = enabled
        self.config.set("free_time_enabled", enabled)
        self._free_time_next = 0.0
        self.free_time_note = "Free-Time Mode ON" if enabled else ""
        self.bus.publish({"type": "free_time_changed", "enabled": enabled})

        if enabled:
            if self.guard.kill_event.is_set():
                return True, "Free-Time Mode is on, but the kill switch is latched - re-arm safety to let the team play."
            with self._lock:
                live = [a for a in self.agents.values() if a.is_thread_alive() and not a.stop_event.is_set()]
            if seed and not live:
                names = self._seed_free_time_crew()
                if names:
                    return True, f"Free-Time Mode ON - {', '.join(names)} are awake with free time to explore and create!"
            return True, "Free-Time Mode ON - idle teammates will pursue their own interests between tasks."
        return True, "Free-Time Mode OFF - teammates will rest when idle (Idle Auto-Work for open tasks still works)."

    def _seed_free_time_crew(self) -> list[str]:
        try:
            want = max(1, min(4, int(self.config.get("free_time_max_agents", 2))))
        except Exception:
            want = 2
        names_pool = ["Spark", "Nova", "Pixel", "Quill"]
        spawned: list[str] = []
        for i in range(want):
            nm = names_pool[i % len(names_pool)]
            task = (
                f"You are {nm}, a teammate on the user's persistent AI crew. "
                + self.free_time_brief()
            )
            ag, _msg = self.create_agent("generalist", task, name=nm, parent_id=None, auto_start=True)
            if ag is not None:
                spawned.append(ag.name)
        return spawned

    # ------------------------------------------------------------- Idle Auto-Work & Power

    def _mark_team_dirty(self) -> None:
        """New tasks/messages arrived -> reset idle-work backoff so idle work can trigger again."""
        self._last_idle_sig = ""
        self._last_idle_wake = 0.0

    def idle_summary_text(self) -> str:
        if self.guard.kill_event.is_set():
            return "Kill switch active - agents halted"
        if not bool(self.config.get("idle_auto_work_enabled", True)):
            return "Idle auto-work off"
        secs = int(self.user_idle_seconds)
        if secs < 60:
            hum = f"{secs}s"
        else:
            hum = f"{secs // 60}m {secs % 60}s"
        if self.idle_status_note and self.user_is_idle:
            return f"User idle {hum} · {self.idle_status_note}"
        return f"User idle {hum}" + (" · Idle Auto-Work ready" if self.user_is_idle else "")

    def _idle_signature(self) -> tuple:
        open_tasks = tuple(sorted((t["id"], t["status"], t.get("owner", "")) for t in self.list_team_tasks("open")))
        return (open_tasks, bool(self.current_mission_goal))

    def _idle_supervisor_loop(self) -> None:
        keep_awake_applied: bool | None = None
        while not self._idle_stop.is_set():
            try:
                now = time.time()
                idle_sec = seconds_since_user_input()
                self.user_idle_seconds = idle_sec
                delay = max(15.0, float(self.config.get("idle_auto_work_delay_sec", 90)))
                interval = max(30.0, float(self.config.get("idle_auto_work_interval_sec", 120)))
                idle_enabled = bool(self.config.get("idle_auto_work_enabled", True))

                # Keep Windows awake while HiveMind runs so idle agents can actually run forever
                want_awake = bool(self.config.get("keep_awake_enabled", True)) and not self.guard.kill_event.is_set()
                if want_awake != keep_awake_applied:
                    set_keep_awake(want_awake, keep_display_on=False)
                    keep_awake_applied = want_awake
                # Always opt out of EcoQoS throttling periodically (idempotent)
                disable_power_throttling()

                was_idle = self.user_is_idle
                self.user_is_idle = idle_sec >= delay

                # User returned to keyboard/mouse -> reset idle backoff & greet with summary if team did work
                if idle_sec < 5.0 and (was_idle or self._idle_cycles_since_return > 0):
                    self._last_idle_sig = ""
                    self._last_idle_wake = 0.0
                    self.idle_status_note = ""
                    if self._idle_cycles_since_return > 0:
                        cycles = self._idle_cycles_since_return
                        self._idle_cycles_since_return = 0
                        summary = self.blackboard.read("idle_update")
                        self.bus.publish({
                            "type": "feed", "kind": "system", "agent_id": "", "agent_name": "Idle Auto-Work",
                            "text": f"Welcome back! Your team ran {cycles} autonomous work wave(s) while you were away.\n{summary[:600]}",
                        })
                        self.bus.publish({"type": "tray_notify", "title": "Welcome back!", "message": "Your team kept working while you were idle - click to see their updates."})
                elif idle_sec >= 5.0:
                    # Re-arm idle signature when tasks change even while idle
                    pass

                # ---- Free-Time Mode: autonomous "do whatever you want" waves (independent of user idle) ----
                if self.free_time_enabled and not self.guard.kill_event.is_set():
                    ft_interval = max(30.0, float(self.config.get("free_time_interval_sec", 240)))
                    if now >= self._free_time_next:
                        with self._lock:
                            live_ft = [a for a in self.agents.values() if a.is_thread_alive() and not a.stop_event.is_set()]
                        if not live_ft:
                            self._seed_free_time_crew()
                            self._free_time_next = now + ft_interval
                            self._idle_stop.wait(1.0)
                        elif not any(a.is_active() for a in live_ft):
                            idle_ft = [a for a in live_ft if a.status == "idle"]
                            if idle_ft:
                                idle_ft.sort(key=lambda a: a.last_active_at)
                                max_ft = max(1, min(6, int(self.config.get("free_time_max_agents", 2))))
                                chosen_ft = idle_ft[:max_ft]
                                self._free_time_cycle += 1
                                self._free_time_next = now + ft_interval
                                locked = is_workstation_locked()
                                prompt = (
                                    self.free_time_brief()
                                    + f"\n\n(Free-time wave #{self._free_time_cycle}.)"
                                    + (" The screen appears LOCKED right now - prefer files/web/scripts/blackboard over mouse & keyboard tools." if locked else "")
                                )
                                for a in chosen_ft:
                                    if a.ctx is not None:
                                        a.ctx.state["free_time_wave"] = True
                                    a.add_inbox_message("FreeTime", prompt, hop=0)
                                self.free_time_note = f"Free-Time wave #{self._free_time_cycle} with {', '.join(a.name for a in chosen_ft)}"
                                self.bus.publish({"type": "free_time_wave", "cycle": self._free_time_cycle, "agents": [a.name for a in chosen_ft]})
                                self.bus.publish({
                                    "type": "feed", "kind": "system", "agent_id": "", "agent_name": "Free-Time Mode",
                                    "text": f"🎮 Free time! {', '.join(a.name for a in chosen_ft)} get to do whatever they want on the PC for a while.",
                                })

                if not idle_enabled or self.guard.kill_event.is_set() or idle_sec < delay:
                    self._idle_stop.wait(4.0)
                    continue

                # Don't pile on while teammates are already actively working
                with self._lock:
                    ags = [a for a in self.agents.values() if a.is_thread_alive() and not a.stop_event.is_set()]
                if any(a.is_active() for a in ags):
                    self._idle_stop.wait(4.0)
                    continue

                cooldown = interval
                if now - self._last_idle_wake < cooldown:
                    self._idle_stop.wait(4.0)
                    continue

                sig = self._idle_signature()
                has_open_tasks = bool(sig[0])
                has_goal = bool(self.current_mission_goal) and self.mission_active
                if not has_open_tasks and not has_goal:
                    # Nothing assigned -> teammates can socialize/brainstorm quietly once per idle period at most
                    if self._last_idle_sig != ("none",):
                        self._last_idle_sig = ("none",)
                    self._idle_stop.wait(4.0)
                    continue
                if sig == self._last_idle_sig:
                    # Already ran an autonomous wave on this exact unchanged board - don't burn NPU in circles
                    self._idle_stop.wait(4.0)
                    continue

                idle_agents = [a for a in ags if a.status == "idle"]
                if not idle_agents:
                    self._idle_stop.wait(4.0)
                    continue

                # Choose up to 3 idle teammates (Commander first if open tasks need coordination)
                idle_agents.sort(key=lambda a: (0 if a.role_key == "commander" else 1, a.last_active_at))
                chosen = idle_agents[:3]
                self._last_idle_sig = sig
                self._last_idle_wake = now
                self._idle_cycles_since_return += 1

                open_preview = []
                for t in self.list_team_tasks("open")[:8]:
                    blocks = self._incomplete_blockers(t)
                    if not blocks:
                        open_preview.append(f"- {t['id']} ({t['status']}, owner={t['owner'] or 'anyone'}): {t['title']} - {t['description'][:120]}")
                locked_txt = " The screen appears LOCKED - prefer files/web/PowerShell/blackboard work over physical mouse clicks while locked." if is_workstation_locked() else ""

                prompt = (
                    f"IDLE AUTO-WORK WAVE: Your human Team Leader has been away from keyboard/mouse for {idle_sec/60:.1f} minutes "
                    "and asked you to keep working autonomously while the computer is idle.\n"
                    f"Standing mission goal: {self.current_mission_goal or '(none set)'}\n"
                    "Open Team Tasks:\n" + ("\n".join(open_preview) or "- (no open tasks)") + "\n"
                    "Collaborate with your teammates (SendMessage, TaskList, TaskUpdate(owner=your name) to claim tasks, write_blackboard). "
                    "Make concrete, safe progress on open tasks or helpful prep work toward the goal - do NOT do destructive actions that weren't requested. "
                    "Save deliverables to files and summarize progress into blackboard key 'idle_update' so the user sees it when they return. "
                    "Only call TalkToUser if you have a genuinely valuable milestone or urgent question for when they return. "
                    "If nothing useful remains to do right now, reply briefly and go idle (the team won't re-wake until tasks change)."
                    + locked_txt
                )
                for a in chosen:
                    if a.ctx is not None:
                        a.ctx.state["from_idle_coordinator"] = True
                    a.add_inbox_message("IdleCoordinator", prompt, hop=0)
                self.idle_status_note = f"Idle Auto-Work wave #{self._idle_cycles_since_return} running ({len(chosen)} teammates)"
                self.bus.publish({
                    "type": "feed", "kind": "system", "agent_id": "", "agent_name": "Idle Auto-Work",
                    "text": f"User idle {idle_sec/60:.1f} min - waking {', '.join(a.name for a in chosen)} for autonomous team work.",
                })
            except Exception as e:
                print(f"[HiveMind] idle supervisor error: {e}")
            self._idle_stop.wait(4.0)

    def close(self) -> None:
        self._idle_stop.set()
        try:
            set_keep_awake(False)
        except Exception:
            pass

    # -------------------------------------------------------------- persistence

    def export_transcript(self, path: str) -> str:
        from pathlib import Path

        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mission_goal": self.current_mission_goal,
            "team_tasks": self.list_team_tasks("all"),
            "agents": [
                {
                    "id": a.id, "name": a.name, "role": a.role_key, "status": a.status,
                    "task": a.task, "result": a.result, "steps": a.steps, "messages": a.messages,
                }
                for a in self.agents.values()
            ],
            "blackboard": self.blackboard.snapshot(),
        }
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return str(p)
