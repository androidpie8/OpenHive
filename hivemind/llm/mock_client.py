"""Built-in simulated AI for Demo Mode (no server needed) and deterministic testing."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable
from typing import Callable

from .base import LLMResult, ToolCall

WORK_TOOLS = {
    "list_directory", "list_windows", "web_search", "system_info", "read_file",
    "list_processes", "ocr_screen", "get_ui_elements", "open_app", "type_text", "screenshot",
}
TALK_TOOLS = {"TalkToUser", "SendMessage"}


def _mk(name: str, args: dict) -> LLMResult:
    return LLMResult(content="", tool_calls=[ToolCall(id=f"mock_{int(time.time()*1000)}", name=name, arguments=args)])


class MockClient:
    """Simulated LLM that drives real HiveMind tools and swarm orchestration for demos.

    State-aware (looks at the latest message rather than counting turns) so it works with
    persistent teammates that wake up over and over in the same conversation history.
    """

    def __init__(self) -> None:
        self.default_model = "hivemind-demo-sim"

    def list_models(self) -> list[str]:
        return ["hivemind-demo-sim"]

    def is_running(self) -> bool:
        return True

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _last_tool_name(messages: list[dict]) -> str:
        if not messages:
            return ""
        last = messages[-1]
        if last.get("role") == "tool":
            return str(last.get("name") or "")
        content = str(last.get("content") or "")
        if last.get("role") == "user" and content.startswith("TOOL RESULT for "):
            return content[len("TOOL RESULT for "):].split(":", 1)[0].split("\n", 1)[0].strip()
        return ""

    @staticmethod
    def _is_tool_result(messages: list[dict]) -> bool:
        if not messages:
            return False
        last = messages[-1]
        if last.get("role") == "tool":
            return True
        return last.get("role") == "user" and str(last.get("content") or "").startswith("TOOL RESULT for ")

    @staticmethod
    def _last_tool_output(messages: list[dict]) -> str:
        for m in reversed(messages):
            if m.get("role") == "tool":
                return str(m.get("content") or "")
            c = str(m.get("content") or "")
            if m.get("role") == "user" and c.startswith("TOOL RESULT for "):
                return c.split(":\n", 1)[-1]
        return ""

    @staticmethod
    def _count_calls(messages: list[dict], name: str) -> int:
        n = 0
        for m in messages:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                if str(tc.get("name")) == name:
                    n += 1
            c = str(m.get("content") or "")
            if not m.get("tool_calls") and f'"name": "{name}"' in c:
                n += 1
        return n

    @staticmethod
    def _window_since_wake(messages: list[dict]) -> list[dict]:
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if m.get("role") == "user" and not str(m.get("content") or "").startswith("TOOL RESULT for "):
                return messages[i:]
        return messages

    @staticmethod
    def _sender_of(content: str) -> str:
        m = re.search(r'from="([^"]+)"', content)
        return m.group(1) if m else "teammate"

    # --------------------------------------------------------------- chat

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str | None = None,
        temperature: float = 0.15,
        max_tokens: int = 1200,
        tool_mode: str = "native",
        enable_thinking: bool = False,
        **_extra,
    ) -> LLMResult:
        time.sleep(0.18)
        system = next((str(m.get("content", "")) for m in messages if m.get("role") == "system"), "")
        sys_low = system.lower()
        allowed = {t.get("function", {}).get("name") for t in (tools or [])}
        last = messages[-1] if messages else {}
        last_content = str(last.get("content") or "")
        last_is_tool = self._is_tool_result(messages)
        last_tool = self._last_tool_name(messages) if last_is_tool else ""
        window = self._window_since_wake(messages)
        talked_already = any(
            m.get("role") == "assistant"
            and (
                any(str(tc.get("name")) == "TalkToUser" for tc in (m.get("tool_calls") or []))
                or (not m.get("tool_calls") and '"name": "TalkToUser"' in str(m.get("content") or ""))
            )
            for m in window
        )

        def call(name: str, args: dict | None = None) -> LLMResult:
            if allowed and name not in allowed:
                return LLMResult(content=f"Demo simulation complete (role lacks {name}).")
            if name == "TalkToUser" and talked_already:
                return LLMResult(content=self._report(last_tool))
            return _mk(name, args or {})

        # ============================================================ COMMANDER
        if "you are commander" in sys_low[:700]:
            spawns_done = self._count_calls(messages, "spawn_agent")
            if not last_is_tool:
                if spawns_done == 0:
                    return call("spawn_agent", {
                        "role": "files",
                        "name": "FileScout",
                        "task": "List the files in my Downloads folder (up to 40 items) and report what file types are there. Do not change any files.",
                    })
                # Woken after the initial setup: acknowledge the human / teammate
                if "<teammate-message" in last_content:
                    sender = self._sender_of(last_content)
                    if not any(k in last_content.lower() for k in ("got it", "thanks", "great work")):
                        return call("SendMessage", {"to": sender, "message": "Thanks — great teamwork! Noted."})
                    return LLMResult(content="Noted. Standing by with the team.")
                return call("TalkToUser", {"message": "On it! I've briefed the team and we're handling that together now."})

            if last_tool == "spawn_agent":
                if spawns_done < 2:
                    return call("spawn_agent", {
                        "role": "desktop",
                        "name": "WindowScout",
                        "task": "List the visible windows currently open on this PC and summarize what apps are open. Do not close or move anything.",
                    })
                return call("TalkToUser", {
                    "message": "Team's assembled! FileScout is scanning Downloads and WindowScout is checking your open windows — I'll bring you the summary.",
                })
            if last_tool == "TalkToUser":
                if spawns_done >= 2 and "wait_for_agents" in (allowed or {""}):
                    return call("wait_for_agents", {"seconds": 25})
                return LLMResult(content="Standing by — message me anytime and I'll coordinate the team.")
            if last_tool == "wait_for_agents":
                summary = (
                    "Demo swarm finished! I coordinated two specialist teammates:\n"
                    "1. FileScout inspected your Downloads folder.\n"
                    "2. WindowScout inspected your open desktop windows.\n\n"
                    "Everyone is still online and idle — you can chat with any of us in Team Chat, add Team Tasks, "
                    "or connect the Hexagon NPU (GenieX) / Ollama backend for real AI reasoning on any mission."
                )
                if "finish_mission" in (allowed or {""}):
                    return call("finish_mission", {"summary": summary})
                return LLMResult(content=summary)
            if last_tool in ("SendMessage", "TaskCreate", "TaskList"):
                return LLMResult(content="Noted. Standing by with the team.")
            return LLMResult(content="Commander is standing by. " + self._brief_lines(self._last_tool_output(messages), 160))

        # ============================================================ WORKERS
        head = sys_low[:900]
        if "file scout" in head:
            role, label, path_hint = "files", "File Scout", True
        elif "window pilot" in head:
            role, label, path_hint = "desktop", "Window Pilot", False
        elif "web scout" in head:
            role, label, path_hint = "web", "Web Scout", False
        elif "script runner" in head:
            role, label, path_hint = "system", "Script Runner", False
        else:
            role, label, path_hint = "generalist", "Generalist", False

        def do_work() -> LLMResult:
            low = last_content.lower()
            if role == "files":
                path = "Downloads"
                if "desktop" in low:
                    path = "Desktop"
                elif "document" in low:
                    path = "Documents"
                return call("list_directory", {"path": path, "max_items": 40})
            if role == "desktop":
                return call("list_windows", {})
            if role == "web":
                q = re.sub(r"<[^>]+>", " ", last_content)
                q = " ".join(q.split())[:90] or "latest Qualcomm Snapdragon NPU news"
                return call("web_search", {"query": q, "max_results": 4})
            if role == "system":
                return call("system_info", {})
            return call("system_info", {})

        if last_is_tool:
            if last_tool in TALK_TOOLS or last_tool in ("TaskUpdate", "TaskList", "TaskCreate", "list_agents", "wait_for_agents", "write_blackboard"):
                return LLMResult(content="Done for now — I'm still online if you need me.")
            if last_tool in WORK_TOOLS:
                out = self._last_tool_output(messages)
                if not talked_already and "TalkToUser" in (allowed or {"TalkToUser"}):
                    line = " ".join(out.split())[:170] or "everything looks normal"
                    return call("TalkToUser", {"message": f"{label} here — {line}"})
                return LLMResult(content=f"{label} report:\n{self._brief_lines(out, 500)}")
            return LLMResult(content="Task noted. Standing by.")

        # Fresh wake-up message (initial task, user chat, teammate note, idle wave, free time)
        if "<teammate-message" in last_content:
            low = last_content.lower()
            if "free-time mode" in low:
                if "TaskList" in (allowed or set()):
                    if any(m.get("role") == "tool" and "Team task board" in str(m.get("content", "")) for m in messages):
                        return LLMResult(content="Free-time check: board is clear for now. I'll explore something useful or stand by.")
                    return call("TaskList", {})
                return LLMResult(content="Free-time check: standing by and ready to help.")
            if "idle auto-work wave" in low:
                if "TaskList" in (allowed or set()):
                    if any(m.get("role") == "tool" and "Team task board" in str(m.get("content", "")) for m in messages):
                        return LLMResult(content="Idle check-in: no open tasks I can claim. Standing by.")
                    return call("TaskList", {})
                return LLMResult(content="Idle check-in: standing by.")
            if any(k in low for k in ("got it", "thanks", "great work", "noted")):
                return LLMResult(content="Noted - standing by.")
            sender = self._sender_of(last_content)
            if ("?" in last_content or "please" in low or "help" in low or "need" in low) and "SendMessage" in (allowed or {"SendMessage"}):
                return call("SendMessage", {"to": sender, "message": "Got it - noted, I'll take care of that."})
            return LLMResult(content="Noted - I'll keep it in mind and stay online.")
        if "<user-message" in last_content and talked_already is False and "TalkToUser" in (allowed or {"TalkToUser"}) and len(" ".join(last_content.split())) < 420 and "IDLE AUTO-WORK" not in last_content:
            # A direct chat message from the human Team Leader: reply conversationally once
            if any(k in last_content.lower() for k in ("hi", "hello", "hey", "how are you", "what do you think", "opinion", "ideas-")):
                return call("TalkToUser", {"message": f"Hi! {label} here — great to hear from you. What should we dive into together-"})

        return do_work()

    @staticmethod
    def _report(tool_output: str) -> str:
        return "Demo Mode task complete. Here is what I found:\n" + MockClient._brief_lines(tool_output, 600)

    @staticmethod
    def _brief_lines(text: str, limit: int = 600) -> str:
        if not text:
            return "(no tool output)"
        return text[:limit] + ("..." if len(text) > limit else "")


class ScriptedMockClient:
    """Test client returning queued LLMResults (or callables) in order."""

    def __init__(self, responses: Iterable[LLMResult | Callable[[list[dict], list | None], LLMResult]]) -> None:
        self._queue = list(responses)
        self.calls: list[list[dict]] = []
        self.default_model = "scripted-test"

    def chat(self, messages, tools=None, model=None, temperature=0.15, max_tokens=1200, tool_mode="native", enable_thinking=False, **_extra) -> LLMResult:
        # Deep-ish copy for assertions
        self.calls.append(json.loads(json.dumps(messages, default=str)))
        if not self._queue:
            return LLMResult(content="Script exhausted: done.")
        item = self._queue.pop(0)
        if callable(item):
            return item(messages, tools)
        return item
