"""Persistent agent execution loop: bursts of reasoning + tools, then zero-CPU idle listening.

Teammates NEVER exit their thread on plain-text replies, finish_mission, max_steps, or model
errors. They keep their conversation memory, publish an idle state, and sleep on a Condition
variable until a user message, peer message, task notification, or stop signal wakes them.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from typing import Any

from ..llm.base import ContextLengthError, ToolCall, ToolsUnsupportedError
from ..llm.json_tools import build_json_tools_prompt, extract_tool_calls_from_text

ACTIVE_STATUSES = {"thinking", "acting", "working", "waiting_approval", "running"}

HUMAN_SENDERS = {"user", "you", "team leader", "team-leader", "human", "leader", "me"}


class _Interrupted(Exception):
    pass


def _make_tool_call_id() -> str:
    import uuid

    return f"call_{uuid.uuid4().hex[:10]}"


class Agent:
    def __init__(
        self,
        agent_id: str,
        name: str,
        role_key: str,
        role_label: str,
        role_color: str,
        system_prompt: str,
        task: str,
        tool_names: list[str],
        model: str = "",
        parent_id: str | None = None,
        swarm=None,
        client=None,
        config=None,
    ) -> None:
        self.id = agent_id
        self.name = name
        self.role_key = role_key
        self.role_label = role_label
        self.role_color = role_color
        self.base_system_prompt = system_prompt
        self.task = task
        self.tool_names = list(tool_names)
        self.model = model
        self.parent_id = parent_id
        self.swarm = swarm
        self.client = client
        self.config = config

        self.status = "running"
        self.result = ""
        self.error = ""
        self.steps = 0  # total LLM steps across lifetime
        self.tool_calls_count = 0
        self.created_at = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.last_active_at = time.time()
        self.current_activity = "Starting..."

        # Persistent teammate lifecycle state
        self.burst_count = 0
        self.last_burst_reason = ""
        self.last_burst_summary = ""
        self.current_hop = 0
        self._burst_peer_sends = 0
        self._needs_initial_burst = True
        self._consecutive_errors = 0

        self._status_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.inbox: list[tuple[str, str]] = []
        self._inbox_hops: list[int] = []
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None

        tool_mode = str(config.get("tool_mode", "auto")) if config else "auto"
        self.use_json_tools = tool_mode == "json"

        self.messages: list[dict[str, Any]] = []
        self.ctx = None  # set by SwarmManager on creation

    # ------------------------------------------------------------- status

    def set_status(self, status: str, activity: str | None = None) -> None:
        with self._status_lock:
            self.status = status
            if activity is not None:
                self.current_activity = activity
        if self.swarm is not None and getattr(self.swarm, "cursor_hub", None) is not None:
            try:
                self.swarm.cursor_hub.set_status(self.id, status, self.current_activity if status in ACTIVE_STATUSES else "")
            except Exception:
                pass
        if self.swarm and self.swarm.bus:
            self.swarm.bus.publish({
                "type": "agent_status",
                "agent_id": self.id,
                "status": status,
                "activity": self.current_activity,
            })

    def is_active(self) -> bool:
        with self._status_lock:
            return self.status in ACTIVE_STATUSES

    def is_thread_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------- inbox & wake

    def add_inbox_message(self, sender: str, text: str, hop: int = 0) -> None:
        with self._cond:
            self.inbox.append((str(sender), str(text)))
            self._inbox_hops.append(int(hop))
            self._cond.notify_all()
        if self.swarm and self.swarm.bus:
            self.swarm.bus.publish({
                "type": "inbox_message",
                "agent_id": self.id,
                "agent_name": self.name,
                "sender": sender,
                "text": text,
            })

    def wake_for_tasks(self, note: str = "") -> None:
        """Wake an idle teammate because Team Tasks are available (coalesced hint)."""
        with self._cond:
            already = any(s == "TeamBoard" for s, _ in self.inbox)
        if not already:
            self.add_inbox_message("TeamBoard", note or "Open Team Tasks are available on the board. Use TaskList to inspect and claim one if it fits you.", hop=0)

    def _drain_inbox(self) -> None:
        with self._cond:
            if not self.inbox:
                return
            pending = list(zip(self.inbox, self._inbox_hops))
            self.inbox.clear()
            self._inbox_hops.clear()

        blocks: list[str] = []
        max_hop = 0
        for (sender, text), hop in pending:
            max_hop = max(max_hop, hop)
            s_low = sender.strip().lower()
            if s_low in HUMAN_SENDERS:
                blocks.append(f'<user-message from="Team Leader (human)">\n{text}\n</user-message>')
            elif s_low in ("teamboard", "idlecoordinator", "freetime", "system", "swarm"):
                blocks.append(f'<system-note source="{sender}">\n{text}\n</system-note>')
            else:
                blocks.append(f'<teammate-message from="{sender}">\n{text}\n</teammate-message>')

        if max_hop >= 16:
            blocks.append(
                "[Coordination notice: this peer-conversation chain is getting long. Please wrap up: "
                "reply to the human via TalkToUser or plain text, or update Team Tasks — do NOT send more "
                "peer messages on this chain.]"
            )

        self.current_hop = max(self.current_hop if self.is_active() else 0, max_hop)
        combined = "\n\n".join(blocks)
        self.messages.append({"role": "user", "content": combined})

    def _should_stop(self) -> bool:
        if self.stop_event.is_set():
            return True
        if self.swarm is not None and self.swarm.guard.kill_event.is_set():
            return True
        return False

    def _wait_while_idle(self) -> None:
        with self._cond:
            while not self.inbox and not self.stop_event.is_set():
                if self.swarm and self.swarm.guard.kill_event.is_set():
                    break
                self._cond.wait(timeout=2.0)

    def _sleep_interruptible(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end and not self._should_stop():
            time.sleep(min(0.15, max(0.01, end - time.time())))

    # ------------------------------------------------------------- prompts / history

    def _system_content(self, tool_schemas: list[dict] | None) -> str:
        sys_txt = self.base_system_prompt
        # Live team roster so agents know who their teammates are and how to address them
        if self.swarm is not None and hasattr(self.swarm, "roster_prompt_line"):
            try:
                roster = self.swarm.roster_prompt_line(exclude_id=self.id)
                if roster:
                    sys_txt += f"\n\nYour current teammates (use exact name or ID with SendMessage / TaskUpdate owner):\n{roster}"
            except Exception:
                pass
        if self.use_json_tools and tool_schemas:
            sys_txt += build_json_tools_prompt(tool_schemas)
        return sys_txt

    def _init_messages(self) -> None:
        self.messages = [
            {"role": "system", "content": self.base_system_prompt},
            {"role": "user", "content": f"<initial-task>\n{self.task}\n</initial-task>\n\nBegin your first burst of work on this. You are a persistent teammate: when done, report or reply, then you'll go idle (still online)."},
        ]

    def _compact_messages(self, char_budget: int) -> None:
        """Keep message history within character budget without breaking tool-call pairing."""
        total = sum(len(str(m.get("content", ""))) for m in self.messages)
        if total <= char_budget and len(self.messages) <= 40:
            tool_idxs = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]
            keep_from = tool_idxs[-6] if len(tool_idxs) > 6 else 0
            for idx in tool_idxs:
                if idx < keep_from and len(str(self.messages[idx]["content"])) > 450:
                    self.messages[idx]["content"] = str(self.messages[idx]["content"])[:320] + " ...[old output compacted]"
            return

        for i in range(0, max(0, len(self.messages) - 10)):
            if self.messages[i].get("role") == "tool" or (
                self.messages[i].get("role") == "user" and str(self.messages[i].get("content", "")).startswith("TOOL RESULT")
            ):
                c = str(self.messages[i]["content"])
                if len(c) > 380:
                    self.messages[i]["content"] = c[:280] + " ...[compacted]..."

        while len(self.messages) > 8 and sum(len(str(m.get("content", ""))) for m in self.messages) > char_budget:
            cut_start = None
            for i in range(2, len(self.messages)):
                if self.messages[i].get("role") == "assistant":
                    cut_start = i
                    break
            if cut_start is None or cut_start >= len(self.messages) - 2:
                if len(self.messages) > 2:
                    longest = max(self.messages[2:], key=lambda m: len(str(m.get("content", ""))))
                    longest["content"] = str(longest["content"])[:300]
                break
            cut_end = cut_start + 1
            if self.messages[cut_start].get("tool_calls"):
                while cut_end < len(self.messages) and self.messages[cut_end].get("role") == "tool":
                    cut_end += 1
            else:
                while cut_end < len(self.messages) and self.messages[cut_end].get("role") != "assistant":
                    cut_end += 1
            del self.messages[cut_start:cut_end]

    # ------------------------------------------------------------- lifecycle

    def request_stop(self) -> None:
        self.stop_event.set()
        with self._cond:
            self._cond.notify_all()

    def start_thread(self) -> None:
        t = threading.Thread(target=self.run, name=f"Agent-{self.name}-{self.id}", daemon=True)
        self._thread = t
        t.start()

    # ------------------------------------------------------------- main loop

    def run(self) -> None:
        self.started_at = self.started_at or time.time()
        self.finished_at = None
        bus = self.swarm.bus if self.swarm else None
        if not self.messages:
            self._init_messages()

        if bus:
            bus.publish({"type": "agent_started", "agent_id": self.id, "name": self.name})
        if self.swarm is not None and getattr(self.swarm, "cursor_hub", None) is not None:
            self.swarm.cursor_hub.ensure(self.id, self.name, self.role_color)

        try:
            while not self._should_stop():
                # ---------- IDLE PHASE (zero CPU while blocked on Condition) ----------
                if not self._needs_initial_burst:
                    self.set_status("idle", "Online · standing by for team (memory kept)")
                    self._wait_while_idle()
                    if self._should_stop():
                        break
                self._needs_initial_burst = False
                self._drain_inbox()

                # ---------- BURST PREP ----------
                self.finished_at = None
                self.error = ""
                self._burst_peer_sends = 0
                self._compact_messages(self._base_char_budget())
                if self.ctx is not None:
                    self.ctx.state["finished"] = False
                    self.ctx.state["finish_summary"] = ""

                finish_kind, burst_summary, interrupted = self._run_burst(bus)
                if interrupted or self._should_stop():
                    break

                # ---------- BURST COMPLETE (stay alive, keep memory!) ----------
                self.burst_count += 1
                self.last_burst_reason = finish_kind
                self.last_burst_summary = burst_summary
                self.finished_at = time.time()
                self.last_active_at = time.time()
                if finish_kind != "error":
                    self.result = burst_summary or self.result or "Done."

                if self.swarm is not None and hasattr(self.swarm, "on_agent_burst_end"):
                    try:
                        self.swarm.on_agent_burst_end(self, finish_kind, burst_summary)
                    except Exception as e:
                        print(f"[HiveMind] burst-end hook error: {e}")

                if bus:
                    bus.publish({
                        "type": "agent_idle",
                        "agent_id": self.id,
                        "status": "idle",
                        "result": burst_summary,
                        "reason": finish_kind,
                        "burst_count": self.burst_count,
                    })
        except Exception as e:
            self.error = f"Unexpected agent loop error: {e}"
            self.set_status("error", self.error)
            if bus:
                bus.publish({
                    "type": "feed", "kind": "error", "agent_id": self.id,
                    "agent_name": self.name, "agent_color": self.role_color, "text": f"{self.name}: {self.error}",
                })
        finally:
            self.finished_at = time.time()
            self.set_status("stopped", "Stopped")
            if not self.result:
                self.result = "Stopped by user."
            if bus:
                bus.publish({"type": "agent_finished", "agent_id": self.id, "status": "stopped", "result": self.result})

    def _base_char_budget(self) -> int:
        num_ctx = int(self.config.get("num_ctx", 6144)) if self.config else 6144
        return max(3600, int(num_ctx * 2.0))

    def _run_burst(self, bus) -> tuple[str, str, bool]:
        """Run tool-call turns until plain reply / finish_mission / step limit / error / stop.

        Returns (finish_kind, summary, interrupted_by_stop).
        """
        num_ctx = int(self.config.get("num_ctx", 6144)) if self.config else 6144
        temperature = float(self.config.get("temperature", 0.2)) if self.config else 0.2
        max_tokens = int(self.config.get("max_tokens", 0)) if self.config else 0
        if max_tokens <= 0:
            max_tokens = 0  # 0 = no explicit cap; provider/model decides

        def compute_char_budget(ctx_tokens: int, schemas: list[dict]) -> int:
            schema_chars = sum(len(json.dumps(s, ensure_ascii=False)) for s in schemas)
            sys_chars = len(str(self.messages[0].get("content", "")))
            assumed_out = max_tokens if int(max_tokens) > 0 else 1024
            out_reserve = int(assumed_out * 3.6)
            avail = int(ctx_tokens * 3.4) - schema_chars - sys_chars - out_reserve
            return max(2600, min(int(ctx_tokens * 2.2), avail))

        burst_steps = 0
        char_budget = self._base_char_budget()

        while not self._should_stop():
            max_steps = int(self.config.get("max_steps_per_agent", 0)) if self.config else 0
            if max_steps > 0 and burst_steps >= max_steps:
                summary = f"Paused after {max_steps} steps in this burst (still online — send me a message to continue). {self.result[:400] if self.result else ''}".strip()
                return "max_steps", summary, False

            self._drain_inbox()
            schemas = self.swarm.registry.schemas_for(self.tool_names, compact=True) if self.swarm else []
            self.messages[0]["content"] = self._system_content(schemas)
            char_budget = compute_char_budget(num_ctx, schemas)
            self._compact_messages(char_budget)
            send_tools = None if self.use_json_tools else (schemas or None)

            self.set_status("thinking", "Thinking (calling model)...")
            t_start = time.time()
            if bus:
                bus.publish({"type": "agent_activity", "agent_id": self.id, "activity": "Thinking..."})

            result = None
            last_err: Exception | None = None
            gate = nullcontext()
            if self.swarm is not None and hasattr(self.swarm, "llm_gate"):
                gate = self.swarm.llm_gate(self)

            try:
                with gate as gate_ok:
                    if gate_ok is False:
                        return "stopped", "", True
                    for attempt in range(3):
                        if self._should_stop():
                            return "stopped", "", True
                        try:
                            result = self.client.chat(
                                self.messages,
                                tools=send_tools,
                                model=self.model or None,
                                temperature=temperature,
                                max_tokens=max_tokens,
                                tool_mode="json" if self.use_json_tools else "native",
                                enable_thinking=bool(self.config.get("geniex_think", False)) if self.config else False,
                            )
                            break
                        except ToolsUnsupportedError:
                            self.use_json_tools = True
                            send_tools = None
                            if bus:
                                bus.publish({
                                    "type": "feed", "kind": "system", "agent_id": self.id,
                                    "agent_name": self.name, "agent_color": self.role_color,
                                    "text": f"{self.name}: Switched to JSON tool-calling mode for server compatibility.",
                                })
                            self.messages[0]["content"] = self._system_content(schemas)
                            result = None
                            continue
                        except ContextLengthError:
                            char_budget = max(2200, int(char_budget * 0.6))
                            self._compact_messages(char_budget)
                            if bus:
                                bus.publish({
                                    "type": "feed", "kind": "system", "agent_id": self.id,
                                    "agent_name": self.name, "agent_color": self.role_color,
                                    "text": f"{self.name}: Context window full — compacted memory and retrying.",
                                })
                            continue
                        except Exception as e:
                            last_err = e
                            self._sleep_interruptible(2.0 * (attempt + 1))
            except _Interrupted:
                return "stopped", "", True

            if result is None:
                if self._should_stop():
                    return "stopped", "", True
                if last_err is None:
                    # Loop after ToolsUnsupported switch without result
                    continue
                self._consecutive_errors += 1
                self.error = str(last_err)
                if bus:
                    bus.publish({
                        "type": "feed", "kind": "error", "agent_id": self.id,
                        "agent_name": self.name, "agent_color": self.role_color,
                        "text": f"{self.name} model error (staying online): {last_err}",
                    })
                # Persistent: go back to idle instead of dying! Back off longer after repeated errors.
                if self._consecutive_errors > 3:
                    self._sleep_interruptible(min(30.0, 5.0 * self._consecutive_errors))
                return "error", f"Model error (I am still online — message me to retry): {last_err}", False

            self._consecutive_errors = 0
            burst_steps += 1
            self.steps += 1
            self.last_active_at = time.time()
            latency = result.latency or (time.time() - t_start)
            if bus:
                bus.publish({"type": "agent_latency", "agent_id": self.id, "latency": round(latency, 2)})

            content = result.content or ""
            tool_calls = list(result.tool_calls or [])
            allowed_names = set(self.tool_names) | {n for n in ("TalkToUser", "SendMessage", "TaskList") if self.swarm and self.swarm.registry.get(n)}

            if not tool_calls and content:
                clean, extracted = extract_tool_calls_from_text(content, allowed_names)
                if extracted:
                    tool_calls = extracted
                    content = clean

            if tool_calls:
                names = ", ".join(tc.name for tc in tool_calls[:3])
                self.set_status("working", f"Calling {names}")
                if self.use_json_tools:
                    payload = (
                        {"name": tool_calls[0].name, "arguments": tool_calls[0].arguments}
                        if len(tool_calls) == 1
                        else {"tool_calls": [{"name": tc.name, "arguments": tc.arguments} for tc in tool_calls]}
                    )
                    self.messages.append({"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)})
                else:
                    for tc in tool_calls:
                        if not tc.id:
                            tc.id = _make_tool_call_id()
                    self.messages.append({
                        "role": "assistant",
                        "content": content,
                        "tool_calls": [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in tool_calls],
                    })
                if content.strip():
                    # Mid-work thought: bubble it briefly so user sees their thinking on the cursor
                    if self.swarm is not None and getattr(self.swarm, "cursor_hub", None) is not None:
                        self.swarm.cursor_hub.speak(self.id, content.strip(), to_name="(thinking)", duration=5.0)
                    if bus:
                        bus.publish({
                            "type": "feed", "kind": "thought", "agent_id": self.id, "agent_name": self.name,
                            "agent_color": self.role_color, "text": content.strip(),
                        })
            else:
                self.messages.append({"role": "assistant", "content": content})
                final_text = content.strip() or "Done."
                # Plain text reply = burst complete, teammate stays online
                return "reply", final_text, False

            # Execute tool calls
            for tc in tool_calls:
                self.tool_calls_count += 1
                if self._should_stop():
                    out = "Action not executed: agent stopped by user or kill switch."
                else:
                    self.set_status("working", f"Running {tc.name}")
                    out = self.swarm.execute_tool_call(self, tc.name, tc.arguments)

                if self.use_json_tools:
                    self.messages.append({"role": "user", "content": f"TOOL RESULT for {tc.name}:\n{out}"})
                else:
                    self.messages.append({
                        "role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": str(out),
                    })

                if self.ctx is not None and self.ctx.state.get("finished"):
                    summary = str(self.ctx.state.get("finish_summary") or self.result or "Mission milestone complete.")
                    return "finished", summary, False

        return "stopped", "", True
