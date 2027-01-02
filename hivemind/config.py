"""Persistent user settings for OpenHive (legacy ~/.hivemind path kept for compatibility)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

APP_DIR = Path.home() / ".hivemind"
CONFIG_PATH = APP_DIR / "config.json"
LOGS_DIR = APP_DIR / "logs"
SCREENSHOTS_DIR = APP_DIR / "screenshots"

DEFAULTS: dict[str, Any] = {
    # Inference provider: geniex (Hexagon NPU via GenieX server), ollama (CPU), openai_compat, mock
    "provider": "geniex",

    # Qualcomm GenieX (Hexagon NPU)
    "geniex_url": "http://127.0.0.1:18181/v1",
    "geniex_host": "127.0.0.1:18181",
    "geniex_model": "unsloth/Qwen3-1.7B-GGUF:Q4_0",
    "geniex_compute": "npu",  # npu, gpu, cpu
    "geniex_power_mode": "sustained_high_performance",
    "geniex_nctx": 6144,
    "geniex_think": False,
    "geniex_load_mode": "mmap",  # llama_cpp GGUF only: file-backed mmap keeps RAM usage low on 8 GB laptops
    "geniex_extra_prompt_args": "",

    # Ollama (runs on CPU on Snapdragon Windows)
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "qwen2.5:3b",

    # Generic OpenAI-compatible endpoint (Foundry Local, LM Studio, OpenRouter, etc.)
    "openai_base_url": "http://127.0.0.1:5273/v1",
    "openai_api_key": "local",
    "openai_model": "",

    # Tool calling strategy: "auto" (native first, JSON prompt fallback), "native", "json"
    "tool_mode": "auto",

    # Approval policy: "everything" (approve every action), "balanced" (reads auto), "autopilot"
    "approval_mode": "autopilot",
    "approve_internal": False,  # also approve swarm-internal coordination calls

    # Swarm limits & persistent teammates
    "max_agents": 24,  # max concurrent teammates on the team (supports dozens, up to 64)
    "max_steps_per_agent": 0,  # 0 = unlimited tool steps per activation burst (agents persist & go idle between bursts)
    "llm_concurrency": 4,  # max simultaneous LLM requests into the single NPU model slot (mock/custom bypass)
    "model_output_char_limit": 2200,  # model-facing tool result truncation to keep NPU context fast
    "num_ctx": 6144,
    "max_tokens": 0,  # 0 = no explicit token cap (let provider/model decide)
    "temperature": 0.2,
    "approval_timeout_sec": 0,  # 0 = wait indefinitely (until approved, denied, or kill switch)

    # Persistent background life, idle auto-work & power
    "run_in_background": True,  # X button hides to system tray while agents keep running
    "launch_at_startup": True,  # start automatically at Windows sign-in (in tray)
    "keep_awake_enabled": True,  # prevent Windows sleep while OpenHive runs (screen may still turn off)
    "idle_auto_work_enabled": True,  # teammates autonomously continue open tasks when user is away
    "idle_auto_work_delay_sec": 90,  # seconds of no keyboard/mouse input before idle work starts
    "idle_auto_work_interval_sec": 120,  # min seconds between idle auto-work waves

    # Background / tray / startup
    "run_in_background_when_closed": True,  # X hides to tray; agents keep running
    "start_with_windows": False,
    "start_minimized_to_tray": True,

    # Desktop cursor overlay + speech bubbles
    "show_desktop_cursors": True,
    "cursor_speech_bubbles": True,
    "cursor_bubble_seconds": 6.0,
    "no_disturb_background_mode": False,  # when true, agents avoid desktop mouse/keyboard control and do background-only work

    # Plan tier: Pro ($15/month) unlocks Free-Time Mode, Website access, Coding, Gaming & Building abilities.
    # This is the Pro-tier build, so Pro is active by default; switch to "test" for the free tier.
    "plan_tier": "pro",  # pro | test

    # Free-Time Mode: when there is nothing assigned, teammates may pursue their own interests on the PC
    "free_time_enabled": False,  # opt-in toggle (Team Chat tab / Settings; Pro plan only)
    "free_time_interval_sec": 240,  # cooldown between autonomous free-time waves
    "free_time_max_agents": 2,  # how many idle teammates join each free-time wave / auto-seeded crew size

    # Swarm of visible cursors + talking speech bubbles
    "swarm_cursors_enabled": True,  # draw colored virtual cursors for every agent on the desktop
    "speech_bubbles_enabled": True,  # show talking text bubbles above cursors when agents speak
    "bubble_duration_sec": 9.0,
    "max_visible_cursors": 80,  # 0-80 desktop agent cursors shown at once
    "team_chat_show_peer_messages": True,  # show agent-to-agent messages in Team Chat group chat

    # UX / safety
    "alert_sound": True,
    "hotkey_enabled": True,
    "emergency_hotkey": "<ctrl>+<alt>+s",
    "hotkey_display": "Ctrl+Alt+S",
    "npu_luid": "",  # learned/cached NPU adapter LUID for performance counter tracking
}


class Config:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or CONFIG_PATH
        self._lock = threading.RLock()
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        with self._lock:
            try:
                if self.path.exists():
                    loaded = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        self._data.update(loaded)
            except Exception:
                # Keep defaults if config is corrupt
                pass

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            APP_DIR.mkdir(parents=True, exist_ok=True)
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, DEFAULTS.get(key, default))

    def set(self, key: str, value: Any, save: bool = True) -> None:
        with self._lock:
            self._data[key] = value
            if save:
                self.save()

    def update(self, values: dict[str, Any], save: bool = True) -> None:
        with self._lock:
            self._data.update(values)
            if save:
                self.save()

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)
