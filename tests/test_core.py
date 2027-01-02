"""Unit tests for HiveMind core: JSON tool parsing, approvals, kill switch, swarm, tools, config."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

# Ensure project root on sys.path and SSLKEYLOGFILE cleared before ssl/requests
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hivemind  # noqa: F401
from hivemind.config import Config
from hivemind.llm.base import LLMResult, ToolCall, ToolsUnsupportedError
from hivemind.llm.json_tools import (
    build_json_tools_prompt,
    extract_tool_calls_from_text,
    normalize_arguments,
    parse_json_loose,
    to_openai_history_messages,
)
from hivemind.llm.mock_client import MockClient, ScriptedMockClient
from hivemind.npu import NpuMonitor
from hivemind.safety.approvals import ApprovalManager
from hivemind.safety.guard import SafetyGuard, analyze_warnings, summarize_action
from hivemind.swarm.orchestrator import SwarmManager
from hivemind.tools.files import build_files_tools
from hivemind.tools.registry import AgentContext, Tool


def wait_until(predicate, timeout: float = 8.0, interval: float = 0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def make_cfg(tmpdir: Path, **overrides) -> Config:
    cfg = Config(path=tmpdir / "config.json")
    cfg.update({
        "approval_mode": "everything",
        "approve_internal": False,
        "max_steps_per_agent": 10,
        "alert_sound": False,
        "hotkey_enabled": False,
        "idle_auto_work_enabled": False,
        "free_time_enabled": False,
        "plan_tier": "pro",
        "keep_awake_enabled": False,
        "launch_at_startup": False,
    }, save=False)
    cfg.update(overrides, save=False)
    return cfg


class TestJsonTools(unittest.TestCase):
    def test_parse_loose_trailing_commas_and_python_dicts(self):
        self.assertEqual(parse_json_loose('{"a": 1,}'), {"a": 1})
        self.assertEqual(parse_json_loose("{'path': 'Downloads',}"), {"path": "Downloads"})

    def test_normalize_arguments_invalid_string(self):
        res = normalize_arguments("{not valid json!!")
        self.assertIn("__invalid_arguments__", res)
        self.assertEqual(normalize_arguments('{"x": 2}'), {"x": 2})

    def test_extract_tool_call_tags(self):
        text = 'Let me check that folder.\n<tool_call>\n{"name": "list_directory", "arguments": {"path": "Downloads"}}\n</tool_call>'
        clean, calls = extract_tool_calls_from_text(text, {"list_directory"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].name, "list_directory")
        self.assertEqual(calls[0].arguments, {"path": "Downloads"})
        self.assertNotIn("tool_call", clean)
        self.assertIn("Let me check", clean)

    def test_extract_fenced_json_and_openai_nested(self):
        text = '```json\n{"type": "function", "function": {"name": "read_file", "arguments": "{\\"path\\": \\"a.txt\\"}"}}\n```'
        clean, calls = extract_tool_calls_from_text(text, {"read_file"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].arguments, {"path": "a.txt"})
        self.assertEqual(clean, "")

    def test_extract_bare_json_and_disallow_unknown_tools(self):
        text = 'I will list now. {"name": "list_windows", "arguments": {}}'
        clean, calls = extract_tool_calls_from_text(text, {"list_windows"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].name, "list_windows")

        _, calls2 = extract_tool_calls_from_text('{"name": "delete_everything", "arguments": {}}', {"list_windows"})
        self.assertEqual(calls2, [])

    def test_openai_history_conversion(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "x"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "contents"},
        ]
        out = to_openai_history_messages(msgs)
        tc = out[2]["tool_calls"][0]
        self.assertEqual(tc["type"], "function")
        self.assertEqual(tc["function"]["name"], "read_file")
        self.assertIsInstance(tc["function"]["arguments"], str)
        self.assertEqual(json.loads(tc["function"]["arguments"]), {"path": "x"})
        self.assertEqual(out[3]["tool_call_id"], "c1")

    def test_json_tools_prompt_mentions_tools(self):
        schemas = [Tool("t_demo", "demo", {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}, "read", "files", lambda x: x).openai_schema()]
        prompt = build_json_tools_prompt(schemas)
        self.assertIn("t_demo", prompt)
        self.assertIn("TOOL RESULT", prompt)


class TestApprovalsAndSafety(unittest.TestCase):
    def test_approve_everything_blocks_and_accepts_modified_args(self):
        am = ApprovalManager(mode="everything")
        outcome = {}

        def worker():
            outcome["res"] = am.request("A1", "Scout", "write_file", {"path": "a.txt", "content": "orig"}, "write", "Write a.txt")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: len(am.get_pending()) == 1, timeout=3))
        # Still blocked before decision
        time.sleep(0.2)
        self.assertTrue(t.is_alive())
        pend = am.get_pending()[0]
        am.approve(pend.id, {"path": "b.txt", "content": "edited"})
        t.join(timeout=3)
        ok, final_args, msg = outcome["res"]
        self.assertTrue(ok)
        self.assertEqual(final_args["path"], "b.txt")
        self.assertEqual(final_args["content"], "edited")
        self.assertEqual(len(am.get_pending()), 0)

    def test_deny_with_feedback(self):
        am = ApprovalManager(mode="everything")
        outcome = {}
        t = threading.Thread(target=lambda: outcome.setdefault("r", am.request("A1", "W", "run_powershell", {"command": "dir"}, "exec", "dir")), daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: len(am.get_pending()) == 1, timeout=3))
        am.deny(am.get_pending()[0].id, "Do not run shell commands right now")
        t.join(timeout=3)
        ok, _, msg = outcome["r"]
        self.assertFalse(ok)
        self.assertIn("Do not run shell commands right now", msg)

    def test_balanced_mode_and_internal_policy(self):
        am = ApprovalManager(mode="balanced", approve_internal=False)
        ok, _, _ = am.request("A", "a", "read_file", {"path": "x"}, "read", "read")
        self.assertTrue(ok)
        self.assertEqual(am.get_pending(), [])

        ok_int, _, _ = am.request("A", "a", "spawn_agent", {"role": "files", "task": "t"}, "internal", "spawn")
        self.assertTrue(ok_int, "internal coordination should auto-approve by default")

        am.approve_internal = True
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("r", am.request("A", "a", "spawn_agent", {}, "internal", "spawn")), daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: len(am.get_pending()) == 1, timeout=2))
        am.deny_all("no")
        t.join(timeout=2)
        self.assertFalse(res["r"][0])

    def test_guard_kills_registered_child_process(self):
        guard = SafetyGuard()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        guard.register_child(proc)
        guard.emergency_stop("test kill")
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(guard.kill_event.is_set())
        guard.reset()
        self.assertFalse(guard.kill_event.is_set())

    def test_warnings_and_summary(self):
        w = analyze_warnings("run_powershell", {"command": r"Remove-Item -Recurse -Force C:\Windows\System32"})
        self.assertTrue(any("system directory" in x.lower() for x in w))
        w2 = analyze_warnings("press_keys", {"keys": "win+l"})
        self.assertTrue(any("lock" in x.lower() for x in w2))
        self.assertIn("Write", summarize_action("write_file", {"path": "a.txt", "content": "abc"}))


class TestFilesTools(unittest.TestCase):
    def test_file_lifecycle_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "notes"
            fpath = folder / "hello.txt"
            tools = {t.name: t for t in build_files_tools()}
            # Use SwarmManager.execute_tool_call so _context injection & signature filtering are exercised
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="autopilot"))
            agent, _ = swarm.create_agent("files", "file ops", auto_start=False)

            swarm.execute_tool_call(agent, "create_folder", {"path": str(folder)})
            self.assertTrue(folder.exists())

            swarm.execute_tool_call(agent, "write_file", {"path": str(fpath), "content": "Hello HiveMind"})
            self.assertTrue(fpath.exists())

            # Refuse overwrite unless overwrite=True
            swarm.execute_tool_call(agent, "write_file", {"path": str(fpath), "content": "Changed", "overwrite": False})
            self.assertEqual(fpath.read_text(encoding="utf-8"), "Hello HiveMind")

            swarm.execute_tool_call(agent, "append_file", {"path": str(fpath), "content": " + more"})
            r_rd = swarm.execute_tool_call(agent, "read_file", {"path": str(fpath)})
            self.assertIn("Hello HiveMind + more", r_rd)

            ls = swarm.execute_tool_call(agent, "list_directory", {"path": str(folder)})
            self.assertIn("hello.txt", ls)

            # Delete goes to recycle bin (file disappears from original location)
            r_del = swarm.execute_tool_call(agent, "delete_to_recycle", {"path": str(fpath)})
            self.assertFalse(fpath.exists(), f"Expected deleted file gone: {r_del}")


class TestSwarmOrchestration(unittest.TestCase):
    def test_approve_before_execution_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = tmp / "approved.txt"
            cfg = make_cfg(tmp, approval_mode="everything")
            swarm = SwarmManager(cfg)
            client = ScriptedMockClient([
                LLMResult(tool_calls=[ToolCall(id="t1", name="write_file", arguments={"path": str(target), "content": "SAFE"})]),
                LLMResult(content="File written successfully after approval."),
            ])
            swarm.set_custom_client(client)

            agent, msg = swarm.create_agent("files", "Write approved.txt")
            self.assertIsNotNone(agent, msg)
            self.assertTrue(wait_until(lambda: len(swarm.approvals.get_pending()) == 1, timeout=5))
            # Critical invariant: tool must NOT run before approval
            time.sleep(0.3)
            self.assertFalse(target.exists(), "File was created before user approval!")
            self.assertEqual(agent.status, "waiting_approval")

            swarm.approvals.approve(swarm.approvals.get_pending()[0].id)
            self.assertTrue(wait_until(lambda: agent.status == "idle" and target.exists(), timeout=10))
            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "SAFE")
            # Persistent teammate stays alive & idle after finishing its burst
            self.assertTrue(agent.is_thread_alive())
            swarm.stop_all_agents()
            agent._thread.join(timeout=5)

    def test_denial_prevents_execution(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = tmp / "never.txt"
            swarm = SwarmManager(make_cfg(tmp, approval_mode="everything"))
            swarm.set_custom_client(ScriptedMockClient([
                LLMResult(tool_calls=[ToolCall(id="t1", name="write_file", arguments={"path": str(target), "content": "BAD"})]),
                LLMResult(content="Understood, I will not write the file."),
            ]))
            agent, _ = swarm.create_agent("files", "Write file")
            self.assertTrue(wait_until(lambda: len(swarm.approvals.get_pending()) == 1, timeout=5))
            swarm.approvals.deny(swarm.approvals.get_pending()[0].id, "User said no")
            self.assertTrue(wait_until(lambda: agent.status == "idle" and agent.steps >= 2, timeout=10))
            self.assertFalse(target.exists())
            tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
            self.assertTrue(tool_msgs and "Denied" in tool_msgs[0]["content"] or "not executed" in tool_msgs[0]["content"])
            self.assertTrue(agent.is_thread_alive(), "Teammate stays online after a denied action")
            swarm.stop_all_agents()
            agent._thread.join(timeout=5)

    def test_role_boundary_blocks_unauthorized_tools(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="autopilot"))
            agent, _ = swarm.create_agent("files", "test", auto_start=False)
            # files agent trying to run powershell must be rejected by role boundary
            out = swarm.execute_tool_call(agent, "run_powershell", {"command": "Get-Date"})
            self.assertIn("not available for your role", out)
            out2 = swarm.execute_tool_call(agent, "nonexistent_tool_xyz", {})
            self.assertIn("Unknown tool", out2)

    def test_kill_switch_halts_agents_and_rearm_restores(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="everything"))
            swarm.set_custom_client(ScriptedMockClient([
                LLMResult(tool_calls=[ToolCall(id="t1", name="write_file", arguments={"path": str(Path(td) / "x.txt"), "content": "x"})]),
            ]))
            agent, _ = swarm.create_agent("files", "write x")
            self.assertTrue(wait_until(lambda: len(swarm.approvals.get_pending()) == 1, timeout=5))
            swarm.emergency_stop("unit test emergency")
            agent._thread.join(timeout=5)
            self.assertEqual(agent.status, "stopped")
            self.assertTrue(swarm.guard.kill_event.is_set())
            # Cannot start new mission while kill switch active
            ok, _ = swarm.start_mission("new mission")
            self.assertFalse(ok)
            swarm.rearm_safety()
            self.assertFalse(swarm.guard.kill_event.is_set())

    def test_tools_unsupported_falls_back_to_json_mode(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "marker_file.txt").write_text("hi", encoding="utf-8")

            class FlakyToolClient:
                def __init__(self):
                    self.default_model = "flaky"
                    self.n = 0

                def chat(self, messages, tools=None, **kwargs):
                    self.n += 1
                    if tools and self.n == 1:
                        raise ToolsUnsupportedError("server says tools not supported")
                    if self.n <= 2:
                        # JSON-mode reply with tool call JSON in content (in fence)
                        return LLMResult(content='```json\n{"name": "list_directory", "arguments": {"path": "' + str(tmp).replace("\\", "\\\\") + '"}}\n```')
                    return LLMResult(content="Found marker_file.txt in the folder.")

            swarm = SwarmManager(make_cfg(tmp, approval_mode="autopilot", tool_mode="auto"))
            client = FlakyToolClient()
            swarm.set_custom_client(client)
            agent, _ = swarm.create_agent("files", "list files")
            self.assertTrue(wait_until(lambda: agent.status == "idle" and "marker_file.txt" in (agent.result or ""), timeout=15))
            self.assertTrue(agent.use_json_tools, "Agent should have switched to JSON tool mode")
            self.assertIn("marker_file.txt", agent.result)
            self.assertTrue(agent.is_thread_alive())
            swarm.stop_all_agents()
            agent._thread.join(timeout=5)

    def test_pyautogui_failsafe_triggers_emergency_stop(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="autopilot"))
            import pyautogui

            def boom():
                raise pyautogui.FailSafeException("corner")

            swarm.registry.register(Tool("test_failsafe_boom", "test", {"type": "object", "properties": {}}, "read", "generalist", boom))
            agent, _ = swarm.create_agent("generalist", "test", auto_start=False)
            agent.tool_names.append("test_failsafe_boom")
            out = swarm.execute_tool_call(agent, "test_failsafe_boom", {})
            self.assertIn("EMERGENCY STOP", out)
            self.assertTrue(swarm.guard.kill_event.is_set())

    def test_commander_mock_spawns_workers_and_completes(self):
        with tempfile.TemporaryDirectory() as td:
            # Balanced mode auto-approves list_directory / list_windows reads so demo runs hands-free
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="balanced", max_steps_per_agent=12))
            client = MockClient()
            swarm.set_custom_client(client)
            ok, msg = swarm.start_mission("Inspect Downloads and open windows", mode="commander")
            self.assertTrue(ok, msg)
            deadline = time.time() + 30
            while time.time() < deadline:
                if (not swarm.mission_active and swarm.agents
                        and all(not a.is_active() for a in swarm.agents.values())
                        and any(a.burst_count > 0 for a in swarm.agents.values())):
                    break
                time.sleep(0.15)
            roles = {a.role_key for a in swarm.agents.values()}
            self.assertIn("commander", roles)
            self.assertIn("files", roles)
            self.assertIn("desktop", roles)
            # Persistent teammates: still ALIVE and idle (zero-CPU standby), not dead
            self.assertTrue(all(a.is_thread_alive() for a in swarm.agents.values()), "Teammates should stay online")
            self.assertTrue(all(a.status == "idle" for a in swarm.agents.values()), {a.name: a.status for a in swarm.agents.values()})
            self.assertEqual(swarm.list_team_tasks("all"), [])

            # Blackboard write/read and export transcript
            swarm.blackboard.write("summary", "test value", author="unit")
            self.assertIn("test value", swarm.blackboard.read("summary"))
            exp = Path(td) / "export.json"
            swarm.export_transcript(str(exp))
            self.assertTrue(exp.exists())
            swarm.stop_all_agents()
            for a in list(swarm.agents.values()):
                a._thread.join(timeout=5)
            self.assertTrue(all(not a.is_thread_alive() for a in swarm.agents.values()))
            swarm.close()


class TestNpuMonitorAndConfig(unittest.TestCase):
    def test_npu_monitor_sample_safe(self):
        mon = NpuMonitor()
        try:
            s = mon.sample()
            self.assertIn("util", s)
            self.assertGreaterEqual(s["util"], 0.0)
            self.assertLessEqual(s["util"], 100.0)
        finally:
            mon.close()

    def test_config_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            c1 = Config(path=p)
            c1.set("geniex_model", "unsloth/Qwen3-1.7B-GGUF:Q4_0")
            c2 = Config(path=p)
            self.assertEqual(c2.get("geniex_model"), "unsloth/Qwen3-1.7B-GGUF:Q4_0")




    def test_talk_to_user_posts_team_chat_and_bubble_event(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            swarm = SwarmManager(make_cfg(tmp))
            events = []
            orig = swarm.bus.publish
            def capture(ev):
                events.append(dict(ev))
                return orig(ev)
            swarm.bus.publish = capture  # type: ignore[assignment]
            swarm.set_custom_client(ScriptedMockClient([
                LLMResult(tool_calls=[ToolCall(id="t1", name="TalkToUser", arguments={"message": "Hey team leader, what should we build?"})]),
                LLMResult(content="Standing by after asking."),
            ]))
            agent, _ = swarm.create_agent("files", "Ask the user something", name="Asker")
            self.assertTrue(wait_until(lambda: agent.status == "idle", timeout=10))
            chats = [m for m in events if m.get("type") == "chat_message" and m.get("to") == "user"]
            self.assertTrue(any("what should we build" in (m.get("text") or "").lower() for m in chats))
            bubbles = [m for m in events if m.get("type") == "cursor_event" and m.get("action") == "bubble"]
            self.assertTrue(any(m.get("agent_id") == agent.id and "build" in (m.get("text") or "").lower() for m in bubbles))
            swarm.stop_all_agents()
            swarm.close()

    def test_task_tools_visible_to_files_role(self):
        from hivemind.swarm.roles import get_role_tool_names

        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td)))
            names = set(get_role_tool_names("files", swarm.registry))
            for tool in ("TaskCreate", "TaskList", "TaskGet", "TaskUpdate", "SendMessage", "TalkToUser"):
                self.assertIn(tool, names)
            swarm.stop_all_agents()
            swarm.close()


class TestIdleAutoWork(unittest.TestCase):
    def test_idle_auto_work_wakes_idle_agent_when_user_idle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            swarm = SwarmManager(make_cfg(tmp, idle_auto_work_enabled=True, idle_auto_work_delay_sec=0, idle_auto_work_interval_sec=0))
            swarm.set_custom_client(ScriptedMockClient([
                LLMResult(content="Ready."),
                LLMResult(content="I checked in during idle time."),
            ]))
            agent, _ = swarm.create_agent("files", "Stand by", name="IdleWorker")
            self.assertTrue(wait_until(lambda: agent.status == "idle" and agent.result == "Ready.", timeout=10))
            swarm._last_idle_wake = 0.0
            swarm.user_is_idle = True
            with swarm._lock:
                idle_agents = [a for a in swarm.agents.values() if a.status == "idle" and a.is_thread_alive() and not a.stop_event.is_set()]
            self.assertTrue(idle_agents)
            swarm._idle_cycles_since_return = 1
            swarm._last_idle_sig = ""
            agent.add_inbox_message("System (idle auto-work)", "IDLE AUTO-WORK WAVE: test wake", hop=0)
            self.assertTrue(wait_until(lambda: "checked in during idle time" in (agent.result or "").lower(), timeout=10))
            swarm.stop_all_agents()
            swarm.close()

    def test_free_time_mode_toggle(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td)))
            self.assertFalse(swarm.free_time_enabled)
            swarm.set_free_time(True, seed=False)
            self.assertTrue(swarm.free_time_enabled)
            self.assertTrue(swarm.config.get("free_time_enabled"))
            swarm.set_free_time(False)
            self.assertFalse(swarm.free_time_enabled)
            swarm.stop_all_agents()
            swarm.close()


class TestCollaborationAndCursors(unittest.TestCase):
    def test_persistent_peer_messaging_and_team_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td)))
            swarm.set_custom_client(ScriptedMockClient([
                LLMResult(content="Alice ready."),
                LLMResult(content="Bob ready."),
                LLMResult(content="Bob received Alice's note."),
            ]))
            a1, _ = swarm.create_agent("files", "Start Alice", name="Alice")
            a2, _ = swarm.create_agent("files", "Start Bob", name="Bob")
            self.assertTrue(wait_until(lambda: a1.status == "idle" and a2.status == "idle", timeout=10))

            res = swarm.send_peer_message(a1.id, "Bob", "Please check the workspace note", hop=1)
            self.assertIn("delivered", res.lower())
            self.assertTrue(wait_until(lambda: "received alice" in (a2.result or "").lower(), timeout=10))

            # Missing sender should not crash on cursor_hub.link
            res2 = swarm.send_peer_message("", "Bob", "System check", hop=1)
            self.assertIn("delivered", res2.lower())

            t = swarm.create_team_task("Organize notes", description="Sort workspace", owner="Alice", auto_wake=False)
            ok, _ = swarm.update_team_task(t["id"], status="completed", result="Sorted.")
            self.assertTrue(ok)
            self.assertEqual(swarm.list_team_tasks("completed")[0]["id"], t["id"])
            swarm.stop_all_agents()
            swarm.close()

    def test_cursor_hub_speech_bubbles_and_idle_drift(self):
        from hivemind.cursor_hub import CursorHub

        hub = CursorHub()
        hub.ensure("A1", "Spark", "#22D3EE", "idle")
        snap0 = hub.snapshot()
        hx, hy = snap0["cursors"][0]["x"], snap0["cursors"][0]["y"]
        hub.move_to("A1", 900, 500, action="click", real=True)
        hub.speak("A1", "Hello Team Leader!", to_name="You", duration=5.0)
        snap1 = hub.snapshot()
        c = snap1["cursors"][0]
        self.assertEqual(c["bubble"], "Hello Team Leader!")
        self.assertEqual(c["bubble_to"], "You")
        hub._cursors["A1"]["last_real_ts"] = time.time() - 10.0
        hub.snapshot()
        self.assertAlmostEqual(hub._cursors["A1"]["tx"], hx, delta=1.0)
        self.assertAlmostEqual(hub._cursors["A1"]["ty"], hy, delta=1.0)

    def test_input_arbiter_fifo(self):
        from hivemind.tools.input_arbiter import InputArbiter

        arb = InputArbiter()
        order = []
        started = threading.Event()

        def first():
            with arb.hold("A1", "One", "click"):
                order.append("A1")
                started.set()
                time.sleep(0.15)

        def second():
            started.wait(timeout=2.0)
            with arb.hold("A2", "Two", "type"):
                order.append("A2")

        t1 = threading.Thread(target=first)
        t2 = threading.Thread(target=second)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertEqual(order, ["A1", "A2"])

    def test_no_disturb_blocks_desktop_control(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), approval_mode="autopilot", no_disturb_background_mode=True))
            agent, _ = swarm.create_agent("desktop", "Test", auto_start=False)
            out = swarm.execute_tool_call(agent, "click_at", {"x": 200, "y": 200})
            self.assertIn("No-disturb", out)
            swarm.stop_all_agents()
            swarm.close()


class TestProPlan(unittest.TestCase):
    def test_price_and_five_includes_and_labels(self):
        from hivemind.plan import (
            PRO_INCLUDES, PRO_LABEL, PRO_PRICE, TEST_LABEL,
            label_for_tier, tier_from_label,
        )

        self.assertEqual(PRO_PRICE, "$15/month")
        for expected in (
            "Free-Time Mode", "Website access", "Coding-Abilities",
            "Gaming-Abilities", "Building abilities",
        ):
            self.assertIn(expected, PRO_INCLUDES)
        self.assertEqual(tier_from_label(PRO_LABEL), "pro")
        self.assertEqual(tier_from_label(TEST_LABEL), "test")
        self.assertEqual(label_for_tier("pro"), PRO_LABEL)
        self.assertEqual(label_for_tier("test"), TEST_LABEL)

    def test_blocked_ability_mapping_and_unlock(self):
        from hivemind.plan import blocked_ability, is_pro

        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td), plan_tier="test")
            self.assertFalse(is_pro(cfg))
            self.assertIn("Website access", blocked_ability("web_search", cfg))
            self.assertIn("Website access", blocked_ability("fetch_page", cfg))
            self.assertIn("Website access", blocked_ability("open_url", cfg))
            self.assertIn("Coding", blocked_ability("run_python", cfg))
            self.assertIn("Coding", blocked_ability("run_powershell", cfg))
            self.assertIn("Gaming", blocked_ability("click_at", cfg))
            self.assertIn("Gaming", blocked_ability("press_keys", cfg))
            self.assertIn("Building", blocked_ability("write_file", cfg))
            self.assertIn("Building", blocked_ability("create_folder", cfg))
            self.assertIsNone(blocked_ability("read_file", cfg))
            self.assertIsNone(blocked_ability("list_directory", cfg))
            self.assertIsNone(blocked_ability("TalkToUser", cfg))

            cfg.set("plan_tier", "pro", save=False)
            self.assertTrue(is_pro(cfg))
            self.assertIsNone(blocked_ability("web_search", cfg))
            self.assertIsNone(blocked_ability("run_powershell", cfg))
            self.assertIsNone(blocked_ability("click_at", cfg))
            self.assertIsNone(blocked_ability("write_file", cfg))

    def test_free_time_requires_pro_plan(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), plan_tier="test"))
            try:
                ok, msg = swarm.set_free_time(True, seed=False)
                self.assertFalse(ok)
                self.assertIn("Free-Time", msg)
                self.assertFalse(swarm.free_time_enabled)
                self.assertFalse(swarm.config.get("free_time_enabled"))

                swarm.config.set("plan_tier", "pro", save=False)
                ok, _ = swarm.set_free_time(True, seed=False)
                self.assertTrue(ok)
                self.assertTrue(swarm.free_time_enabled)

                # Downgrading to Test turns Free-Time back off
                swarm.config.set("plan_tier", "test", save=False)
                ok_off, _ = swarm.set_free_time(False, seed=False)
                self.assertTrue(ok_off)
                self.assertFalse(swarm.free_time_enabled)
            finally:
                swarm.stop_all_agents()
                swarm.close()

    def test_execute_tool_call_enforces_plan(self):
        with tempfile.TemporaryDirectory() as td:
            swarm = SwarmManager(make_cfg(Path(td), plan_tier="test", approval_mode="autopilot"))
            try:
                agent, _ = swarm.create_agent("generalist", "Test plan gate", auto_start=False)
                out_web = swarm.execute_tool_call(agent, "web_search", {"query": "open source"})
                self.assertIn("Pro Mode", out_web)
                self.assertIn("Website access", out_web)

                out_code = swarm.execute_tool_call(agent, "run_python", {"code": "print(1)"})
                self.assertIn("Coding", out_code)

                out_game = swarm.execute_tool_call(agent, "click_at", {"x": 400, "y": 400})
                self.assertIn("Gaming", out_game)

                out_build = swarm.execute_tool_call(agent, "write_file", {"path": "x.txt", "content": "hi"})
                self.assertIn("Building", out_build)

                # Non-Pro tools are not blocked by the plan gate
                out_read = swarm.execute_tool_call(agent, "system_info", {})
                self.assertNotIn("Pro Mode", out_read)
            finally:
                swarm.stop_all_agents()
                swarm.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
