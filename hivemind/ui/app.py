"""HiveMind Mission Control — native CustomTkinter main window.

Thread-safety contract:
  * Only this class's main-thread callbacks touch Tk widgets.
  * Worker agents and monitors publish to SwarmManager.bus (EventBus) or the thread-safe
    ``_ui_queue`` / ``_telemetry_queue``; ``root.after`` polls them on the main thread.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
import tkinter.messagebox as messagebox
import winsound
from pathlib import Path
from typing import Any

import customtkinter as ctk

from ..config import APP_DIR, LOGS_DIR, Config
from ..npu import GenieXServer, NpuMonitor, detect_npu_hardware
from ..power import disable_power_throttling, set_keep_awake
from ..single_instance import SingleInstanceServer
from ..startup import is_startup_enabled, set_startup_enabled
from ..swarm.orchestrator import SwarmManager
from ..swarm.roles import ROLES
from ..tools.files import WORKSPACE_DIR
from .approval_card import ApprovalCard
from .cursor_overlay import CursorOverlay
from .dialogs import ProPlanDialog, ServerSettingsDialog
from .swarm_canvas import SwarmCanvas
from .tray import TrayController
from .theme import (
    ACCENT, ACCENT_HOVER, AMBER, BG_CARD, BG_DARK, BG_INPUT, BG_PANEL, BORDER,
    CYAN, FONT_FAMILY, GREEN, PURPLE, RED, RED_DARK, RED_HOVER, STATUS_COLORS,
    TEXT, TEXT_DIM, TEXT_MUTED,
)
from .widgets import NpuMeter, StatusBadge, Tooltip
PROVIDERS = {
    "Hexagon NPU (GenieX)": "geniex",
    "Ollama (CPU)": "ollama",
    "OpenAI Compatible": "openai_compat",
    "Demo Mode (Simulated)": "mock",
}
PROVIDER_LABELS = {v: k for k, v in PROVIDERS.items()}

APPROVAL_MODES = {
    "Approve Everything": "everything",
    "Balanced (reads auto)": "balanced",
    "Autopilot (all auto)": "autopilot",
}
APPROVAL_LABELS = {v: k for k, v in APPROVAL_MODES.items()}

DIRECT_ROLES = {
    "File Scout (files)": "files",
    "Window Pilot (desktop)": "desktop",
    "Web Scout (web)": "web",
    "Script Runner (system)": "system",
    "Generalist (all tools)": "generalist",
}
DIRECT_ROLE_LABELS = {v: k for k, v in DIRECT_ROLES.items()}

SPAWN_ROLES = {
    "File Scout": "files",
    "Window Pilot": "desktop",
    "Web Scout": "web",
    "Script Runner": "system",
    "Generalist": "generalist",
}

PRESET_MISSIONS = [
    ("🧪 Try Demo Swarm", "demo", None),
    ("📁 Summarize Downloads", "commander",
     "Inspect my Downloads folder (read-only), count file types and sizes, and report any large or duplicate-looking files. Do not move or delete anything."),
    ("🖥 Notepad GUI Test", "desktop",
     "Open Notepad, type 'Hello from OpenHive on Snapdragon NPU!', then report what you typed. Leave Notepad open so I can see it."),
    ("🌐 Web Research Note", "web",
     "Search the web for the latest Qualcomm Snapdragon X Hexagon NPU developer updates, summarize the top 3 findings, and save a short report.md in my workspace."),
    ("📊 PC Health Report", "system",
     "Gather CPU, RAM, disk, top processes by memory, and GPU/NPU status on this PC, then write a concise health report to health_report.md in my workspace."),
]


def _font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


class OpenHiveApp(ctk.CTk):
    def __init__(self, start_background: bool = False, start_minimized: bool = False) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self.title("HiveMind — AI Agent Swarm Command Center (Hexagon NPU)")
        self.configure(fg_color=BG_DARK)
        # Fit the window on smaller laptop screens instead of overflowing off-screen
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1640, max(1000, sw - 40)), min(980, max(650, sh - 80))
        x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2 - 20)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(1240, sw - 40), min(760, sh - 80))

        self.config = Config()
        self.swarm = SwarmManager(self.config)
        self.geniex_server = GenieXServer(LOGS_DIR)
        self.npu_monitor = NpuMonitor(saved_luid=str(self.config.get("npu_luid", "")))

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._telemetry_queue: queue.Queue[dict] = queue.Queue(maxsize=4)
        self._stop_bg = threading.Event()
        self._quitting = False
        self._tray_hint_shown = False
        self._start_background = bool(start_background)
        self._start_minimized = bool(start_minimized)
        self.cursor_overlay: CursorOverlay | None = None
        self.tray: TrayController | None = None
        self._instance_server: SingleInstanceServer | None = None
        self._last_tasks_sig: str = ""
        self._chat_started = False
        self._npu_hw_cache: dict = {
            "present": True, "name": "Qualcomm Hexagon NPU", "status": "detecting...", "driver_version": ""
        }
        self._npu_evidence: dict = {"htp_loaded": False, "evidence": []}
        self._geniex_reachable = False
        self._ollama_reachable = False
        self._last_tps = 0.0

        self._agent_ui: dict[str, dict] = {}
        self._selected_agent_id: str | None = None
        self._followup_target: str | None = None
        self._approval_cards: dict[str, ApprovalCard] = {}
        self._preview_img_ref = None
        self._preview_busy = False
        self._preview_live = False
        self._last_preview_ts = 0.0
        self._last_bb_refresh = 0.0
        self._settings_win = None

        self._transcript_path = LOGS_DIR / f"transcript_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_topbar()
        self._build_body()
        self._build_statusbar()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Start global emergency hotkey (pynput runs its own listener thread; no Tk calls inside).
        # Ctrl+Alt+S = kill switch; Ctrl+Alt+H = show/hide window (toggle).
        if self.config.get("hotkey_enabled", True):
            self.swarm.guard.start_hotkey(
                str(self.config.get("emergency_hotkey", "<ctrl>+<alt>+s")),
                on_toggle_window=lambda: self.swarm.bus.publish({"type": "hotkey_toggle_window"}),
            )

        self._start_background_threads()
        self.refresh_backend_bar()

        # Desktop overlay with visible cursors + speech bubbles (click-through, always on top)
        try:
            self.cursor_overlay = CursorOverlay(self)
        except Exception as e:
            print(f"[OpenHive UI] overlay init failed: {e}")

        # System tray so agents keep running in background forever
        self.tray = TrayController(self)
        self.tray.start()

        # Apply cursor visibility limit from config
        try:
            self.swarm.cursor_hub.set_enabled(bool(self.config.get("swarm_cursors_enabled", True)))
            self.swarm.cursor_hub.set_max_visible(int(self.config.get("max_visible_cursors", 80)))
        except Exception:
            pass

        # Single-instance IPC: a second launch (e.g. desktop shortcut) sends SHOW to us
        self._instance_server = SingleInstanceServer(self._ui_queue)
        self._instance_server.start()

        # Keep timers accurate while in background; avoid Windows EcoQoS throttling
        try:
            disable_power_throttling()
        except Exception:
            pass

        self._append_chat_system(
            "👑 You are the Team Leader. Your teammates are real collaborators — talk with them here, "
            "add Team Tasks, or let them work during computer idle time. Speech bubbles appear above their cursors on the desktop."
        )
        if bool(self.config.get("free_time_enabled", False)) and not self.swarm.guard.kill_event.is_set():
            ok_ft, _ft_msg = self.swarm.set_free_time(True)
            if hasattr(self, "sw_free_time"):
                self.sw_free_time.select() if ok_ft else self.sw_free_time.deselect()
        if bool(self.config.get("no_disturb_background_mode", False)) and hasattr(self, "sw_no_disturb"):
            try:
                self.sw_no_disturb.select()
            except Exception:
                pass

        self._toast_status(
            "Ready. X hides to the system tray (agents keep running). Ctrl+Alt+H toggles window · Ctrl+Alt+S stops everything."
        )

        self.after(80, self._poll_bus)
        self.after(250, self._poll_ui_queue)
        self.after(600, self._poll_telemetry)
        self.after(1200, self._periodic_ui_tick)
        if self._start_background:
            self.after(120, self._enter_background_mode)
        elif self._start_minimized:
            self.after(300, self._minimize_to_taskbar)

    # ================================================================== TOP BAR

    def _build_topbar(self) -> None:
        bar = ctk.CTkFrame(self, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        bar.grid_columnconfigure(7, weight=1)

        # --- Row 0: Brand + backend controls
        brand = ctk.CTkFrame(bar, fg_color="transparent")
        brand.grid(row=0, column=0, padx=(12, 14), pady=(10, 4), sticky="w")
        ctk.CTkLabel(brand, text="⬢ OpenHive", font=_font(20, "bold"), text_color=CYAN).pack(anchor="w")
        self.lbl_plan = ctk.CTkLabel(brand, text="Swarm Mission Control", font=_font(10), text_color=TEXT_MUTED)
        self.lbl_plan.pack(anchor="w")
        self.refresh_plan_badge()

        ctk.CTkLabel(bar, text="AI Backend", font=_font(11), text_color=TEXT_MUTED).grid(row=0, column=1, padx=(4, 4))
        prov = str(self.config.get("provider", "geniex"))
        self.om_provider = ctk.CTkOptionMenu(
            bar, values=list(PROVIDERS.keys()), width=175,
            fg_color=BG_INPUT, button_color=ACCENT, button_hover_color=ACCENT_HOVER,
            command=self._on_provider_change,
        )
        self.om_provider.set(PROVIDER_LABELS.get(prov, "Hexagon NPU (GenieX)"))
        self.om_provider.grid(row=0, column=2, padx=4, pady=(10, 4))

        self.cb_model = ctk.CTkComboBox(
            bar, values=[self.swarm.default_model_for_provider(prov) or "model"],
            width=255, fg_color=BG_INPUT, button_color=ACCENT, button_hover_color=ACCENT_HOVER,
            dropdown_fg_color=BG_CARD, command=self._on_model_change,
        )
        self.cb_model.set(self.swarm.default_model_for_provider(prov))
        self.cb_model.grid(row=0, column=3, padx=4, pady=(10, 4))
        Tooltip(self.cb_model, "Model name sent to the inference server. Click ↻ to list available models.")

        self.btn_refresh_models = ctk.CTkButton(
            bar, text="↻", width=32, fg_color=BG_CARD, hover_color=BORDER, command=self.refresh_models
        )
        self.btn_refresh_models.grid(row=0, column=4, padx=(0, 6), pady=(10, 4))
        Tooltip(self.btn_refresh_models, "Refresh model list from backend / cached models")

        self.btn_server = ctk.CTkButton(
            bar, text="▶ Start NPU Server", width=150, fg_color="#15803D", hover_color="#166534",
            font=_font(12, "bold"), command=self._on_server_button,
        )
        self.btn_server.grid(row=0, column=5, padx=4, pady=(10, 4))

        self.badge_server = StatusBadge(bar, "● Checking...", "#64748B")
        self.badge_server.grid(row=0, column=6, padx=6, pady=(10, 4))

        self.npu_meter = NpuMeter(bar, width=175)
        self.npu_meter.grid(row=0, column=7, padx=10, pady=(8, 4), sticky="e")
        Tooltip(self.npu_meter, "Qualcomm Hexagon NPU (HTP0) live inference throughput.\nHTP runs via FastRPC (outside Windows GPU-Engine % counters), so activity and tok/s come directly from the GenieX NPU server.")

        self.btn_settings = ctk.CTkButton(
            bar, text="⚙ Settings", width=96, fg_color=BG_CARD, hover_color=BORDER,
            border_width=1, border_color=BORDER, command=self.open_settings,
        )
        self.btn_settings.grid(row=0, column=8, padx=(4, 12), pady=(10, 4))

        # --- Row 1: Safety strip (approval policy + STOP SWARM)
        safety = ctk.CTkFrame(bar, fg_color=BG_INPUT, corner_radius=8)
        safety.grid(row=1, column=0, columnspan=9, sticky="ew", padx=10, pady=(2, 10))
        safety.grid_columnconfigure(6, weight=1)

        self.lbl_policy_icon = ctk.CTkLabel(safety, text="🛡 Safety Policy:", font=_font(12, "bold"), text_color=AMBER)
        self.lbl_policy_icon.grid(row=0, column=0, padx=(12, 6), pady=7)

        self.om_approval = ctk.CTkOptionMenu(
            safety, values=list(APPROVAL_MODES.keys()), width=185,
            fg_color=BG_CARD, button_color=AMBER, button_hover_color="#D97706", text_color=TEXT,
            command=self._on_approval_mode_change,
        )
        mode = str(self.config.get("approval_mode", "autopilot"))
        self.om_approval.set(APPROVAL_LABELS.get(mode, "Approve Everything"))
        self.om_approval.grid(row=0, column=1, padx=4, pady=5)
        Tooltip(self.om_approval, "Everything: every desktop/file/web/command action requires your click.\nBalanced: read-only actions auto-approved.\nAutopilot: all actions run without asking (still stoppable).")

        self.lbl_mode_desc = ctk.CTkLabel(
            safety, text="", font=_font(11), text_color=TEXT_MUTED, anchor="w",
        )
        self.lbl_mode_desc.grid(row=0, column=2, padx=10, pady=5)
        self._update_mode_desc(mode)

        self.btn_rearm = ctk.CTkButton(
            safety, text="✔ Re-arm Safety", width=135, fg_color="#15803D", hover_color="#166534",
            font=_font(12, "bold"), command=self._rearm_safety,
        )
        # (only gridded while kill switch is latched)

        hk_txt = str(self.config.get("hotkey_display", "Ctrl+Alt+S"))
        self.lbl_hotkey = ctk.CTkLabel(
            safety, text=f"Kill switch: {hk_txt} · Ctrl+Alt+H show/hide · Mouse slam top-left",
            font=_font(11), text_color=TEXT_MUTED,
        )
        self.lbl_hotkey.grid(row=0, column=7, padx=(8, 12))

        self.btn_stop = ctk.CTkButton(
            safety, text="■  STOP SWARM", width=195, height=34,
            fg_color=RED_DARK, hover_color=RED_HOVER, font=_font(13, "bold"),
            command=self._on_stop_button,
        )
        self.btn_stop.grid(row=0, column=8, padx=(4, 10), pady=4)
        Tooltip(self.btn_stop, "Emergency kill switch: stops all agents, denies pending approvals, and terminates spawned script processes.")

    # ================================================================== BODY

    def _build_body(self) -> None:
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        body.grid_columnconfigure(0, minsize=305, weight=0)
        body.grid_columnconfigure(1, weight=1, minsize=470)
        body.grid_columnconfigure(2, minsize=405, weight=0)
        body.grid_rowconfigure(0, weight=1)

        self._build_left_panel(body)
        self._build_center_panel(body)
        self._build_right_panel(body)

    # ---------------------------------------------------------------- LEFT

    def _build_left_panel(self, parent) -> None:
        left = ctk.CTkFrame(parent, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        left.grid_rowconfigure(2, weight=1)
        left.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(left, text="SWARM TOPOLOGY", font=_font(11, "bold"), text_color=TEXT_MUTED).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 0)
        )
        self.canvas = SwarmCanvas(left, height=205, on_select_agent=self._on_canvas_select)
        self.canvas.grid(row=1, column=0, sticky="ew", padx=8, pady=(0, 4))
        left.grid_rowconfigure(2, weight=0)

        agents_hdr = ctk.CTkFrame(left, fg_color="transparent")
        agents_hdr.grid(row=2, column=0, sticky="ew", padx=10, pady=(2, 2))
        agents_hdr.grid_columnconfigure(0, weight=1)
        self.lbl_agents_count = ctk.CTkLabel(agents_hdr, text="Agents (0)", font=_font(12, "bold"), text_color=TEXT)
        self.lbl_agents_count.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            agents_hdr, text="Clear", width=54, height=24, fg_color=BG_CARD, hover_color=BORDER,
            font=_font(11), command=self._clear_agents_clicked,
        ).grid(row=0, column=1, sticky="e")

        self.agents_scroll = ctk.CTkScrollableFrame(left, fg_color="transparent", corner_radius=0)
        self.agents_scroll.grid(row=3, column=0, sticky="nsew", padx=4, pady=(0, 4))
        left.grid_rowconfigure(3, weight=1)

        # Manual spawn bar
        sp = ctk.CTkFrame(left, fg_color=BG_INPUT, corner_radius=8)
        sp.grid(row=4, column=0, sticky="ew", padx=8, pady=(2, 8))
        sp.grid_columnconfigure(0, weight=1)
        self.om_spawn_role = ctk.CTkOptionMenu(
            sp, values=list(SPAWN_ROLES.keys()), width=130, height=28,
            fg_color=BG_CARD, button_color=ACCENT, font=_font(11),
        )
        self.om_spawn_role.grid(row=0, column=0, padx=(6, 4), pady=6, sticky="w")
        ctk.CTkButton(
            sp, text="+ Spawn Agent", height=28, width=115, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=_font(11, "bold"), command=self._spawn_manual_dialog,
        ).grid(row=0, column=1, padx=(0, 6), pady=6)

    # ---------------------------------------------------------------- CENTER

    def _build_center_panel(self, parent) -> None:
        center = ctk.CTkFrame(parent, fg_color="transparent")
        center.grid(row=0, column=1, sticky="nsew", padx=5)
        center.grid_columnconfigure(0, weight=1)
        center.grid_rowconfigure(1, weight=1)

        mc = ctk.CTkFrame(center, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        mc.grid(row=0, column=0, sticky="ew")
        mc.grid_columnconfigure(0, weight=1)

        r0 = ctk.CTkFrame(mc, fg_color="transparent")
        r0.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        ctk.CTkLabel(r0, text="MISSION CONTROL", font=_font(13, "bold"), text_color=CYAN).pack(side="left")

        self.om_direct_role = ctk.CTkOptionMenu(
            r0, values=list(DIRECT_ROLES.keys()), width=180, height=28,
            fg_color=BG_INPUT, button_color=ACCENT, font=_font(11),
        )
        self.om_direct_role.set(DIRECT_ROLE_LABELS["generalist"])

        self.seg_mode = ctk.CTkSegmentedButton(
            r0, values=["Commander Swarm", "Direct Agent"], height=28,
            selected_color=ACCENT, unselected_color=BG_INPUT, font=_font(11, "bold"),
            command=self._on_mission_mode_change,
        )
        self.seg_mode.set("Commander Swarm")
        self.seg_mode.pack(side="right", padx=(6, 0))

        # Presets
        pr = ctk.CTkFrame(mc, fg_color="transparent")
        pr.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 4))
        for label, _mode, _goal in PRESET_MISSIONS:
            is_demo = _goal is None
            b = ctk.CTkButton(
                pr, text=label, height=25, fg_color=("#27355A" if is_demo else BG_CARD),
                hover_color=("#334780" if is_demo else BORDER),
                text_color=(CYAN if is_demo else TEXT), font=_font(10, "bold" if is_demo else "normal"),
                command=lambda m=_mode, g=_goal: self._run_preset(m, g),
            )
            b.pack(side="left", padx=(0, 5), pady=2)

        # Target bar
        tgt = ctk.CTkFrame(mc, fg_color=BG_INPUT, corner_radius=6)
        tgt.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 6))
        tgt.grid_columnconfigure(0, weight=1)
        self.lbl_target = ctk.CTkLabel(tgt, text="Target: New Mission (via Commander Swarm)", font=_font(11), text_color=TEXT_MUTED, anchor="w")
        self.lbl_target.pack(side="left", padx=8, pady=3)
        self.btn_clear_target = ctk.CTkButton(
            tgt, text="× New Mission", width=88, height=22, fg_color=BG_CARD, hover_color=BORDER,
            font=_font(10), command=self._clear_followup_target,
        )

        # Input row
        ir = ctk.CTkFrame(mc, fg_color="transparent")
        ir.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 10))
        ir.grid_columnconfigure(0, weight=1)

        self.mission_input = ctk.CTkTextbox(
            ir, height=76, fg_color=BG_INPUT, border_width=1, border_color=BORDER,
            font=_font(12), text_color=TEXT, wrap="word",
        )
        self.mission_input.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.mission_input.insert("1.0", "Research the top 3 benefits of running AI agents locally on a Hexagon NPU, and save a summary note in my workspace.")
        self.mission_input.bind("<Control-Return>", self._on_ctrl_enter)

        btns = ctk.CTkFrame(ir, fg_color="transparent")
        btns.grid(row=0, column=1, sticky="ns")
        self.btn_launch = ctk.CTkButton(
            btns, text="▶ Launch Mission", width=156, height=44, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=_font(13, "bold"), command=self._send_mission,
        )
        self.btn_launch.pack(pady=(0, 5))
        row_b = ctk.CTkFrame(btns, fg_color="transparent")
        row_b.pack()
        ctk.CTkButton(
            row_b, text="Export Log", width=75, height=25, fg_color=BG_CARD, hover_color=BORDER,
            font=_font(10), command=self._export_transcript,
        ).pack(side="left", padx=(0, 4))
        ctk.CTkButton(
            row_b, text="Workspace", width=77, height=25, fg_color=BG_CARD, hover_color=BORDER,
            font=_font(10), command=self._open_workspace_folder,
        ).pack(side="left")
        Tooltip(self.mission_input, "Describe your goal. Ctrl+Enter to launch/send.\nSelect an agent card and choose Follow-up to steer that specific agent.")

        # Tabs: Live Feed / Blackboard / Inspector
        self.tabs = ctk.CTkTabview(
            center, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER,
            segmented_button_selected_color=ACCENT, segmented_button_unselected_color=BG_INPUT,
            segmented_button_selected_hover_color=ACCENT_HOVER, text_color=TEXT,
        )
        self.tabs.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        t_chat = self.tabs.add("Team Chat")
        t_feed = self.tabs.add("Live Feed")
        t_tasks = self.tabs.add("Team Tasks")
        t_bb = self.tabs.add("Blackboard")
        t_insp = self.tabs.add("Inspector")
        self._build_team_chat_tab(t_chat)
        self._build_team_tasks_tab(t_tasks)

        t_feed.grid_rowconfigure(0, weight=1)
        t_feed.grid_columnconfigure(0, weight=1)
        self.feed_box = ctk.CTkTextbox(
            t_feed, fg_color=BG_INPUT, font=_font(11), text_color=TEXT, wrap="word",
        )
        self.feed_box.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.feed_box.configure(state="disabled")
        self._configure_feed_tags()

        t_bb.grid_rowconfigure(1, weight=1)
        t_bb.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            t_bb, text="Shared inter-agent memory (read_blackboard / write_blackboard). Agents share findings here.",
            font=_font(11), text_color=TEXT_MUTED, anchor="w",
        ).grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 0))
        self.bb_box = ctk.CTkTextbox(t_bb, fg_color=BG_INPUT, font=_font(11), text_color=TEXT, wrap="word")
        self.bb_box.grid(row=1, column=0, sticky="nsew", padx=6, pady=6)
        self.bb_box.configure(state="disabled")

        # Inspector tab
        insp_top = ctk.CTkFrame(t_insp, fg_color="transparent")
        insp_top.pack(fill="x", padx=8, pady=(6, 4))
        self.lbl_insp_title = ctk.CTkLabel(insp_top, text="No agent selected (click an agent card or node)", font=_font(13, "bold"), text_color=CYAN)
        self.lbl_insp_title.pack(side="left")
        self.btn_insp_follow = ctk.CTkButton(
            insp_top, text="✎ Follow-up to Agent", width=150, height=26, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            command=self._followup_selected,
        )
        self.btn_insp_follow.pack(side="right")

        self.insp_box = ctk.CTkTextbox(t_insp, fg_color=BG_INPUT, font=_font(11), text_color=TEXT, wrap="word")
        self.insp_box.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.insp_box.configure(state="disabled")

    def _build_team_chat_tab(self, tab) -> None:
        tab.grid_rowconfigure(1, weight=1)
        tab.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=(6, 2))
        ctk.CTkLabel(top, text="👑 Team Leader chat", font=_font(11, "bold"), text_color=CYAN).pack(side="left")
        self.lbl_team_status = ctk.CTkLabel(top, text="", font=_font(10), text_color=TEXT_MUTED)
        self.lbl_team_status.pack(side="left", padx=(8, 0))
        toggles = ctk.CTkFrame(top, fg_color="transparent")
        toggles.pack(side="right")
        self.sw_no_disturb = ctk.CTkSwitch(
            toggles, text="No-disturb (background only)", width=170, font=_font(10, "bold"), progress_color="#60A5FA",
            command=self._on_no_disturb_toggle,
        )
        self.sw_no_disturb.pack(side="right", padx=(8, 0))
        Tooltip(
            self.sw_no_disturb,
            "No-disturb mode: agents will NOT control your mouse/keyboard or switch virtual desktops. "
            "They keep working in background (files/web/scripts/chat) so they don't interrupt you.",
        )
        self.sw_free_time = ctk.CTkSwitch(
            toggles, text="Free-Time Mode", width=120, font=_font(10, "bold"), progress_color="#F472B6",
            command=self._on_free_time_toggle,
        )
        self.sw_free_time.pack(side="right")
        Tooltip(
            self.sw_free_time,
            "Free-Time Mode (Pro $15/month): when nothing is assigned, your teammates may do whatever they want on the computer "
            "(explore, create art/notes/code, research, tinker, team up on fun projects). Kill switch always works.",
        )
        self.btn_plan = ctk.CTkButton(
            toggles, text="Upgrade · Pro $15/mo", width=150, height=26, font=_font(10, "bold"),
            fg_color="#7C3AED", hover_color="#6D28D9", command=self.open_plan_dialog,
        )
        self.btn_plan.pack(side="right", padx=(0, 10))
        Tooltip(self.btn_plan, "Choose your plan tier: Pro ($15/month) or Test (Free).")
        self._refresh_plan_button()
        self.chat_box = ctk.CTkTextbox(tab, fg_color=BG_INPUT, font=_font(11), text_color=TEXT, wrap="word")
        self.chat_box.grid(row=1, column=0, sticky="nsew", padx=6, pady=4)
        self.chat_box.configure(state="disabled")
        tb = self.chat_box._textbox
        tb.tag_configure("chat_ts", foreground=TEXT_DIM)
        tb.tag_configure("chat_to", foreground=TEXT_MUTED)
        tb.tag_configure("chat_name", font=(FONT_FAMILY, 11, "bold"))

        bottom = ctk.CTkFrame(tab, fg_color="transparent")
        bottom.grid(row=2, column=0, sticky="ew", padx=6, pady=(0, 6))
        self.om_chat_target = ctk.CTkOptionMenu(
            bottom, values=["Everyone (team)", "All (broadcast)"], width=150, height=30,
            fg_color=BG_INPUT, button_color=ACCENT, button_hover_color=ACCENT_HOVER, font=_font(10),
        )
        self.om_chat_target.set("Everyone (team)")
        self.om_chat_target.pack(side="left", padx=(0, 4))
        self.chat_entry = ctk.CTkEntry(
            bottom, placeholder_text="Talk to your team… (they reply in chat + cursor speech bubbles)",
            fg_color=BG_INPUT, border_color=BORDER, font=_font(11),
        )
        self.chat_entry.pack(side="left", fill="x", expand=True)
        self.chat_entry.bind("<Return>", self._on_chat_enter)
        self.btn_chat_send = ctk.CTkButton(
            bottom, text="Send ➤", width=74, height=30, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=_font(11, "bold"), command=self._send_chat,
        )
        self.btn_chat_send.pack(side="left", padx=(4, 0))

    def _build_team_tasks_tab(self, tab) -> None:
        tab.grid_rowconfigure(1, weight=1)
        tab.grid_columnconfigure(0, weight=1)
        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=(6, 2))
        self.task_entry = ctk.CTkEntry(
            top, placeholder_text="Add a team task (everyone can see & claim it)…",
            fg_color=BG_INPUT, border_color=BORDER, font=_font(11),
        )
        self.task_entry.pack(side="left", fill="x", expand=True)
        self.task_entry.bind("<Return>", lambda _e: self._add_task_clicked())
        ctk.CTkButton(
            top, text="+ Add Task", width=84, height=28, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=_font(11, "bold"), command=self._add_task_clicked,
        ).pack(side="left", padx=(4, 0))
        self.tasks_scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        self.tasks_scroll.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)
        self.lbl_tasks_empty = ctk.CTkLabel(
            self.tasks_scroll,
            text="No Team Tasks yet.\n\nAdd one above — or just tell your team what you need in Team Chat.\n"
                 "Teammates create and claim tasks here too, and will pick up open ones while you're away.",
            font=_font(11), text_color=TEXT_MUTED, justify="center",
        )
        self.lbl_tasks_empty.pack(pady=30, padx=10)

    # ---------------------------------------------------------------- RIGHT

    def _build_right_panel(self, parent) -> None:
        right = ctk.CTkFrame(parent, fg_color="transparent")
        right.grid(row=0, column=2, sticky="nsew", padx=(5, 0))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=3)
        right.grid_rowconfigure(1, weight=2)

        # Approval Inbox
        ap = ctk.CTkFrame(right, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        ap.grid(row=0, column=0, sticky="nsew", pady=(0, 5))
        ap.grid_columnconfigure(0, weight=1)
        ap.grid_rowconfigure(2, weight=1)

        ah = ctk.CTkFrame(ap, fg_color="transparent")
        ah.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 2))
        self.lbl_ap_title = ctk.CTkLabel(ah, text="Approval Inbox", font=_font(14, "bold"), text_color=AMBER)
        self.lbl_ap_title.pack(side="left")
        self.badge_ap = StatusBadge(ah, "0 pending", "#475569")
        self.badge_ap.pack(side="left", padx=8)

        ab = ctk.CTkFrame(ap, fg_color="transparent")
        ab.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 4))
        ctk.CTkButton(
            ab, text="✔ Approve All", height=28, width=115, fg_color="#15803D", hover_color="#166534",
            font=_font(11, "bold"), command=self._approve_all,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            ab, text="✖ Deny All", height=28, width=95, fg_color=RED_DARK, hover_color=RED_HOVER,
            font=_font(11, "bold"), command=self._deny_all,
        ).pack(side="left", padx=(0, 6))
        Tooltip(ab, "Approve/Deny every currently pending request.")

        self.ap_scroll = ctk.CTkScrollableFrame(ap, fg_color="transparent")
        self.ap_scroll.grid(row=2, column=0, sticky="nsew", padx=4, pady=(0, 8))
        self.lbl_no_ap = ctk.CTkLabel(
            self.ap_scroll,
            text="No pending approvals.\n\nWhen agents want to read files, click, type, search the web, or run scripts, their action cards appear here for your review.",
            font=_font(11), text_color=TEXT_MUTED, wraplength=350, justify="center",
        )
        self.lbl_no_ap.pack(pady=24, padx=12)

        # Screen Preview
        sp = ctk.CTkFrame(right, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        sp.grid(row=1, column=0, sticky="nsew", pady=(5, 0))
        sp.grid_columnconfigure(0, weight=1)
        sp.grid_rowconfigure(1, weight=1)

        sh = ctk.CTkFrame(sp, fg_color="transparent")
        sh.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        ctk.CTkLabel(sh, text="Desktop Preview", font=_font(12, "bold"), text_color=CYAN).pack(side="left")
        self.btn_snap = ctk.CTkButton(
            sh, text="Snap", width=48, height=24, fg_color=BG_CARD, hover_color=BORDER,
            font=_font(10), command=self._request_preview_once,
        )
        self.btn_snap.pack(side="right", padx=(4, 0))
        self.sw_live = ctk.CTkSwitch(
            sh, text="Live", width=44, font=_font(10), progress_color=CYAN,
            command=self._on_live_switch,
        )
        self.sw_live.pack(side="right", padx=4)

        self.lbl_preview = ctk.CTkLabel(
            sp, text="Click 'Snap' or toggle 'Live' to view\nyour desktop here.", font=_font(11),
            text_color=TEXT_MUTED, fg_color=BG_INPUT, corner_radius=8, justify="center",
        )
        self.lbl_preview.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))

    # ---------------------------------------------------------------- STATUS BAR

    def _build_statusbar(self) -> None:
        sb = ctk.CTkFrame(self, fg_color=BG_PANEL, corner_radius=8, height=28)
        sb.grid(row=2, column=0, sticky="ew", padx=10, pady=(2, 8))
        sb.grid_columnconfigure(0, weight=1)

        self.lbl_toast = ctk.CTkLabel(sb, text="", font=_font(11), text_color=CYAN, anchor="w")
        self.lbl_toast.grid(row=0, column=0, sticky="ew", padx=10, pady=2)

        self.lbl_sys = ctk.CTkLabel(sb, text="CPU --% · RAM --", font=_font(11), text_color=TEXT_MUTED, anchor="e")
        self.lbl_sys.grid(row=0, column=1, sticky="e", padx=10, pady=2)

    # ================================================================== HELPERS / CONFIG

    def get_npu_hw_info(self) -> dict:
        return dict(self._npu_hw_cache)

    def _update_mode_desc(self, mode: str) -> None:
        desc = {
            "everything": "Every file, window, web & command action asks you first.",
            "balanced": "Reads auto-approved; writes, clicks & scripts still ask you.",
            "autopilot": "Actions run automatically. STOP SWARM / Ctrl+Alt+S still halts everything.",
        }.get(mode, "")
        color = AMBER if mode == "everything" else ("#38BDF8" if mode == "balanced" else RED)
        self.lbl_policy_icon.configure(text_color=color)
        self.lbl_mode_desc.configure(text=desc)

    def _on_provider_change(self, label: str) -> None:
        prov = PROVIDERS.get(label, "geniex")
        self.config.set("provider", prov)
        self.swarm._client_cache.clear()
        self._clear_followup_target()
        self.refresh_backend_bar()
        if prov == "mock":
            self._toast_status("Demo Mode active: simulated AI drives REAL tools on your PC (still gated by approvals).")

    def _on_model_change(self, value: str) -> None:
        prov = str(self.config.get("provider", "geniex"))
        val = (value or "").strip()
        if not val:
            return
        if prov == "geniex":
            # If user selected a cached name without precision from the dropdown, keep as-is
            self.config.set("geniex_model", val)
        elif prov == "ollama":
            self.config.set("ollama_model", val)
        elif prov == "openai_compat":
            self.config.set("openai_model", val)
        self.swarm._client_cache.clear()

    def _on_approval_mode_change(self, label: str) -> None:
        mode = APPROVAL_MODES.get(label, "everything")
        self.swarm.set_approval_mode(mode)
        self._update_mode_desc(mode)
        self._toast_status(f"Approval policy changed to: {label}")

    def refresh_backend_bar(self) -> None:
        prov = str(self.config.get("provider", "geniex"))
        self.om_provider.set(PROVIDER_LABELS.get(prov, "Hexagon NPU (GenieX)"))
        mdl = self.swarm.default_model_for_provider(prov)
        self.cb_model.set(mdl or "")
        if prov == "geniex":
            comp = str(self.config.get("geniex_compute", "npu")).upper()
            self.btn_server.configure(text=f"▶ Start {comp} Server", state="normal")
        elif prov == "ollama":
            self.btn_server.configure(text="▶ Start Ollama", state="normal")
        elif prov == "mock":
            self.btn_server.configure(text="Demo Ready", state="disabled")
        else:
            self.btn_server.configure(text="External API", state="disabled")
        self.refresh_backend_status_async()
        self.refresh_models()

    def refresh_models(self) -> None:
        prov = str(self.config.get("provider", "geniex"))

        def run():
            values: list[str] = []
            if prov == "geniex":
                import requests
                url = str(self.config.get("geniex_url", "http://127.0.0.1:18181/v1")).rstrip("/")
                try:
                    r = requests.get(url + "/models", timeout=2.5)
                    if r.status_code == 200:
                        for m in r.json().get("data", []):
                            if m.get("id"):
                                values.append(str(m["id"]))
                except Exception:
                    pass
                try:
                    for m in self.geniex_server.list_cached_models():
                        nm = m["name"]
                        prec = str(m.get("precisions", ""))
                        first_prec = prec.split(",")[0].split(" ")[0].strip()
                        label = f"{nm}:{first_prec}" if first_prec and first_prec not in nm else nm
                        if nm not in values and label not in values:
                            values.append(label)
                except Exception:
                    pass
                if not values:
                    values = [str(self.config.get("geniex_model", ""))]
            elif prov == "ollama":
                import requests
                url = str(self.config.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/")
                try:
                    r = requests.get(url + "/api/tags", timeout=2.5)
                    if r.status_code == 200:
                        values = [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]
                except Exception:
                    pass
                if not values:
                    values = [str(self.config.get("ollama_model", "qwen2.5:3b"))]
            elif prov == "mock":
                values = ["openhive-demo-sim"]
            else:
                values = [str(self.config.get("openai_model", ""))]
            values = [v for v in values if v] or ["(no models found)"]
            self._ui_queue.put(("model_values", values))

        threading.Thread(target=run, daemon=True).start()

    def refresh_backend_status_async(self) -> None:
        def run():
            prov = str(self.config.get("provider", "geniex"))
            gx_ok = self.geniex_server.is_reachable(str(self.config.get("geniex_url", "http://127.0.0.1:18181/v1")), timeout=1.5)
            self._geniex_reachable = gx_ok
            ol_ok = False
            if prov == "ollama":
                try:
                    import requests
                    r = requests.get(str(self.config.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/") + "/api/tags", timeout=1.5)
                    ol_ok = r.status_code == 200
                except Exception:
                    pass
            self._ollama_reachable = ol_ok
            self._npu_evidence = self.geniex_server.npu_evidence() if gx_ok else {"htp_loaded": False, "evidence": []}
            self._ui_queue.put(("backend_status", (prov, gx_ok, ol_ok)))

        threading.Thread(target=run, daemon=True).start()

    def _apply_backend_status(self, prov: str, gx_ok: bool, ol_ok: bool) -> None:
        if prov == "geniex":
            if gx_ok:
                self.badge_server.set_status("● NPU Online" if str(self.config.get("geniex_compute", "npu")) == "npu" else "● Online", GREEN)
                self.btn_server.configure(text="■ Stop Server", fg_color=RED_DARK, hover_color=RED_HOVER, state="normal")
            else:
                self.badge_server.set_status("● Offline", "#64748B")
                comp = str(self.config.get("geniex_compute", "npu")).upper()
                self.btn_server.configure(text=f"▶ Start {comp} Server", fg_color="#15803D", hover_color="#166534", state="normal")
        elif prov == "ollama":
            if ol_ok:
                self.badge_server.set_status("● Ollama Online", GREEN)
                self.btn_server.configure(text="● Ollama Running", fg_color=BG_CARD, hover_color=BG_CARD, state="disabled")
            else:
                self.badge_server.set_status("● Ollama Off", "#64748B")
                self.btn_server.configure(text="▶ Start Ollama", fg_color="#15803D", hover_color="#166534", state="normal")
        elif prov == "mock":
            self.badge_server.set_status("● Sim Ready", PURPLE)
        else:
            self.badge_server.set_status("● Custom API", CYAN if self.config.get("openai_base_url") else "#64748B")

    def _on_server_button(self) -> None:
        prov = str(self.config.get("provider", "geniex"))
        if prov == "ollama":
            self.btn_server.configure(state="disabled", text="Starting Ollama...")

            def run():
                from ..llm.ollama_client import OllamaClient
                oc = OllamaClient(str(self.config.get("ollama_url")), str(self.config.get("ollama_model")))
                ok = oc.ensure_server()
                self._ui_queue.put(("toast", "Ollama server is running (CPU)." if ok else "Could not start Ollama."))
                self._ui_queue.put(("refresh_bar", None))

            threading.Thread(target=run, daemon=True).start()
            return

        if self._geniex_reachable or (self.geniex_server.process and self.geniex_server.process.poll() is None):
            self.btn_server.configure(state="disabled", text="Stopping...")

            def stopper():
                owned = self.geniex_server.process is not None
                self.geniex_server.stop()
                self._geniex_reachable = False
                if owned:
                    self._ui_queue.put(("toast", "GenieX NPU server stopped (RAM released)."))
                else:
                    self._ui_queue.put(("toast", "GenieX was started outside OpenHive — left running. Use Settings to manage it."))
                self._ui_queue.put(("refresh_bar", None))

            threading.Thread(target=stopper, daemon=True).start()
            return

        self.btn_server.configure(state="disabled", text="Loading NPU model...", fg_color=AMBER)
        self.badge_server.set_status("● Loading...", AMBER)
        self._toast_status("Starting GenieX server on Hexagon NPU — loading model shards & graphs (15–60s)...")

        def starter():
            ok, msg = self.geniex_server.start(
                host=str(self.config.get("geniex_host", "127.0.0.1:18181")),
                model=str(self.config.get("geniex_model", "")),
                compute=str(self.config.get("geniex_compute", "npu")),
                nctx=int(self.config.get("geniex_nctx", 6144)),
                power_mode=str(self.config.get("geniex_power_mode", "sustained_high_performance")),
                think=bool(self.config.get("geniex_think", False)),
                extra_args=str(self.config.get("geniex_extra_prompt_args", "")),
                load_mode=str(self.config.get("geniex_load_mode", "mmap")),
            )
            short = msg.splitlines()[0][:220] if msg else ("Started" if ok else "Failed")
            self._ui_queue.put(("toast", ("✔ " if ok else "✖ ") + short))
            self._ui_queue.put(("refresh_bar", None))

        threading.Thread(target=starter, daemon=True).start()

    # ================================================================== SAFETY & MISSIONS

    def _on_stop_button(self) -> None:
        self.swarm.emergency_stop("STOP SWARM button pressed")

    def _rearm_safety(self) -> None:
        self.swarm.rearm_safety()
        self.btn_rearm.grid_forget()
        self._refresh_kill_ui(False)
        self._toast_status("Safety re-armed. New missions can be launched.")

    def _refresh_kill_ui(self, killed: bool) -> None:
        if killed:
            self.btn_stop.configure(text="⚠ KILL ACTIVE", fg_color="#7F1D1D")
            self.btn_rearm.grid(row=0, column=5, padx=8, pady=4)
            self.lbl_hotkey.grid_configure(column=7)
        else:
            self.btn_stop.configure(text="■  STOP SWARM", fg_color=RED_DARK)
            self.btn_rearm.grid_forget()

    def _on_mission_mode_change(self, value: str) -> None:
        if value == "Direct Agent":
            self.om_direct_role.pack(side="right", padx=(4, 0))
            if not self._followup_target:
                self.lbl_target.configure(text=f"Target: New Direct Task ({self.om_direct_role.get()})", text_color=CYAN)
        else:
            self.om_direct_role.pack_forget()
            if not self._followup_target:
                self.lbl_target.configure(text="Target: New Mission (via Commander Swarm)", text_color=TEXT_MUTED)

    def _on_ctrl_enter(self, _event=None) -> str:
        self._send_mission()
        return "break"

    def _run_preset(self, mode: str, goal: str | None) -> None:
        if goal is None:
            # Demo swarm preset -> switch to Demo Mode so simulated AI works without a server
            self.config.set("provider", "mock")
            self.swarm._client_cache.clear()
            self.refresh_backend_bar()
            self.swarm.set_approval_mode(str(self.config.get("approval_mode", "autopilot")))
            self.mission_input.delete("1.0", "end")
            self.mission_input.insert(
                "1.0",
                "Inspect my Downloads folder and list the apps currently open on my desktop, then summarize.",
            )
            self.seg_mode.set("Commander Swarm")
            self._on_mission_mode_change("Commander Swarm")
            self._clear_followup_target()
            self._toast_status("Demo Mode selected: launch the mission and approve cards in the Inbox to see agents work!")
            self._send_mission()
            return
        self.mission_input.delete("1.0", "end")
        self.mission_input.insert("1.0", goal)
        self._followup_target = None
        self.btn_clear_target.pack_forget()
        self.seg_mode.set("Direct Agent" if mode != "commander" else "Commander Swarm")
        if mode in DIRECT_ROLE_LABELS:
            self.om_direct_role.set(DIRECT_ROLE_LABELS[mode])
        self._on_mission_mode_change(self.seg_mode.get())
        self._send_mission()

    def _send_mission(self) -> None:
        text = self.mission_input.get("1.0", "end").strip()
        if not text:
            self._toast_status("Please type a mission or follow-up instruction first.")
            return

        if self.swarm.guard.kill_event.is_set():
            self._toast_status("Kill switch is latched! Click 'Re-arm Safety' first.")
            return

        prov = str(self.config.get("provider", "geniex"))
        if prov == "geniex" and not self._geniex_reachable and not self.geniex_server.is_reachable(str(self.config.get("geniex_url"))):
            ok = messagebox.askyesno(
                "GenieX server not running",
                "The GenieX NPU server at " + str(self.config.get("geniex_url")) + " is not responding.\n\n"
                "Click 'Yes' to start missions anyway (they will fail until server is up), or click 'No' and press 'Start NPU Server' first.\n\n"
                "Tip: Try '🧪 Try Demo Swarm' to see OpenHive in action without a model server.",
            )
            if not ok:
                return

        if self._followup_target:
            ok, msg = self.swarm.route_user_message(self._followup_target, text)
        else:
            mode = "commander" if self.seg_mode.get() == "Commander Swarm" else "direct"
            d_role = DIRECT_ROLES.get(self.om_direct_role.get(), "generalist")
            ok, msg = self.swarm.start_mission(text, mode=mode, direct_role=d_role)

        self._toast_status(msg)
        self._append_feed("system" if ok else "error", "OpenHive", msg)
        if ok and not self._followup_target:
            self.mission_input.delete("1.0", "end")

    def _spawn_manual_dialog(self) -> None:
        role_label = self.om_spawn_role.get()
        role_key = SPAWN_ROLES.get(role_label, "generalist")
        task_text = self.mission_input.get("1.0", "end").strip()
        from customtkinter import CTkInputDialog

        dlg = CTkInputDialog(
            title=f"Spawn {role_label}",
            text=f"Task for new {role_label} agent:\n(Default: current text in mission box)",
        )
        val = dlg.get_input()
        task = (val or "").strip() or task_text
        if not task:
            self._toast_status("Manual spawn cancelled (empty task).")
            return
        ok, msg = self.swarm.spawn_manual(role_key, task)
        self._toast_status(msg)
        if ok:
            self.swarm.mission_active = True

    def _clear_agents_clicked(self) -> None:
        if self.swarm.clear_agents():
            self._agent_ui.clear()
            self.canvas.remove_all()
            self._render_agent_cards()
            self.lbl_agents_count.configure(text="Agents (0)")
            self._selected_agent_id = None
            self._clear_followup_target()
            self._set_text(self.insp_box, "Cleared agent list.")
        else:
            self._toast_status("Some agents are still running. Stop them before clearing the list.")

    def _export_transcript(self) -> None:
        path = LOGS_DIR / f"transcript_export_{time.strftime('%Y%m%d_%H%M%S')}.json"
        try:
            msg = self.swarm.export_transcript(str(path))
            self._toast_status(f"Transcript exported: {path}")
        except Exception as e:
            self._toast_status(f"Export failed: {e}")

    def _open_workspace_folder(self) -> None:
        try:
            WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(WORKSPACE_DIR))
        except Exception as e:
            self._toast_status(f"Could not open workspace: {e}")

    def open_settings(self) -> None:
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            self._settings_win.focus()
            return
        self._settings_win = ServerSettingsDialog(self, self)
        self._settings_win.protocol("WM_DELETE_WINDOW", self._close_settings)

    def _close_settings(self) -> None:
        if self._settings_win is not None:
            try:
                self._settings_win.destroy()
            except Exception:
                pass
        self._settings_win = None
        self.refresh_backend_bar()

    # ================================================================== AGENT CARDS / SELECTION

    def _on_canvas_select(self, agent_id: str | None) -> None:
        if agent_id:
            self._select_agent(agent_id, switch_tab=True)

    def _select_agent(self, agent_id: str, switch_tab: bool = False) -> None:
        self._selected_agent_id = agent_id
        self.canvas.select(agent_id)
        for aid, ui in self._agent_ui.items():
            try:
                ui["card"].configure(border_color=(CYAN if aid == agent_id else BORDER))
            except Exception:
                pass
        self._update_inspector(agent_id)
        if switch_tab:
            self.tabs.set("Inspector")

    def _followup_selected(self) -> None:
        aid = self._selected_agent_id
        if not aid or aid not in self._agent_ui:
            self._toast_status("Select an agent card or node first.")
            return
        self._set_followup_target(aid)

    def _set_followup_target(self, agent_id: str) -> None:
        ui = self._agent_ui.get(agent_id)
        if not ui:
            return
        self._followup_target = agent_id
        name = ui["name"]
        self.lbl_target.configure(text=f"Follow-up / steer → {name} ({agent_id}) — message goes straight to this agent", text_color=CYAN)
        self.btn_clear_target.pack(side="right", padx=6, pady=2)
        self.mission_input.focus_set()
        self._toast_status(f"Target set to {name}. Type your instruction and click Send / Launch.")

    def _clear_followup_target(self) -> None:
        self._followup_target = None
        try:
            self.btn_clear_target.pack_forget()
        except Exception:
            pass
        mode_txt = "New Mission (via Commander Swarm)" if self.seg_mode.get() == "Commander Swarm" else f"New Direct Task ({self.om_direct_role.get()})"
        self.lbl_target.configure(text=f"Target: {mode_txt}", text_color=TEXT_MUTED)

    def _ensure_agent_ui(self, agent_id: str, info: dict) -> dict:
        if agent_id in self._agent_ui:
            self._agent_ui[agent_id].update({k: v for k, v in info.items() if v is not None})
            return self._agent_ui[agent_id]

        card = ctk.CTkFrame(self.agents_scroll, fg_color=BG_CARD, corner_radius=9, border_width=2, border_color=BORDER)
        col = info.get("role_color") or info.get("color") or "#6366F1"
        badge = info.get("badge") or (info.get("role_label", "AG")[:4].upper())

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=8, pady=(7, 2))
        b_lbl = ctk.CTkLabel(top, text=badge, fg_color=col, text_color="#0B0E14", corner_radius=5, font=_font(9, "bold"), width=38, padx=3, pady=1)
        b_lbl.pack(side="left", padx=(0, 6))
        n_lbl = ctk.CTkLabel(top, text=info.get("name", agent_id), font=_font(12, "bold"), text_color=TEXT)
        n_lbl.pack(side="left")
        s_lbl = ctk.CTkLabel(top, text=str(info.get("status", "idle")).upper(), font=_font(10, "bold"), text_color=STATUS_COLORS.get(info.get("status", "idle"), TEXT_MUTED))
        s_lbl.pack(side="right")

        t_lbl = ctk.CTkLabel(card, text=str(info.get("task", ""))[:130], font=_font(10), text_color=TEXT_MUTED, wraplength=255, justify="left", anchor="w")
        t_lbl.pack(fill="x", padx=8, pady=(0, 2))

        a_lbl = ctk.CTkLabel(card, text=info.get("activity", "Idle"), font=_font(10), text_color=CYAN, wraplength=255, justify="left", anchor="w")
        a_lbl.pack(fill="x", padx=8, pady=(0, 2))

        bot = ctk.CTkFrame(card, fg_color="transparent")
        bot.pack(fill="x", padx=8, pady=(0, 7))
        st_lbl = ctk.CTkLabel(bot, text="0 steps · 0 tools", font=_font(10), text_color=TEXT_DIM)
        st_lbl.pack(side="left")

        b_stop = ctk.CTkButton(
            bot, text="■ Stop", width=56, height=23, fg_color=RED_DARK, hover_color=RED_HOVER, font=_font(10, "bold"),
            command=lambda aid=agent_id: self.swarm.stop_agent(aid),
        )
        b_stop.pack(side="right", padx=(4, 0))

        b_fu = ctk.CTkButton(
            bot, text="✎ Follow-up", width=74, height=23, fg_color="#26334D", hover_color="#334155", font=_font(10),
            command=lambda aid=agent_id: self._set_followup_target(aid),
        )
        b_fu.pack(side="right")

        entry = {
            "card": card, "agent_id": agent_id, "name": info.get("name", agent_id), "role_key": info.get("role_key", "generalist"),
            "role_label": info.get("role_label", "Agent"), "role_color": col, "badge": badge,
            "task": info.get("task", ""), "status": info.get("status", "idle"),
            "activity": info.get("activity", "Idle"), "steps": info.get("steps", 0),
            "tools": info.get("tools", 0), "latency": info.get("latency", 0.0),
            "result": info.get("result", ""), "model": info.get("model", ""),
            "lbl_status": s_lbl, "lbl_act": a_lbl, "lbl_stats": st_lbl, "btn_stop": b_stop, "lbl_task": t_lbl,
        }
        self._agent_ui[agent_id] = entry

        def bind_select(widget):
            widget.bind("<Button-1>", lambda _e, aid=agent_id: self._select_agent(aid, switch_tab=True))

        for w in (card, top, b_lbl, n_lbl, t_lbl, a_lbl, bot, st_lbl):
            bind_select(w)

        self._refresh_agent_card(entry)
        self._sort_agent_cards()
        self.lbl_agents_count.configure(text=f"Agents ({len(self._agent_ui)})")
        return entry

    def _sort_agent_cards(self) -> None:
        items = sorted(
            self._agent_ui.items(),
            key=lambda kv: (0 if kv[1]["role_key"] == "commander" else 1, kv[0]),
        )
        for _aid, ui in items:
            ui["card"].pack_forget()
            ui["card"].pack(fill="x", padx=4, pady=4)

    def _render_agent_cards(self) -> None:
        self.lbl_agents_count.configure(text=f"Agents ({len(self._agent_ui)})")

    def _refresh_agent_card(self, ui: dict) -> None:
        st = ui.get("status", "idle")
        ag = self.swarm.agents.get(ui.get("agent_id", ""))
        alive = bool(ag is not None and ag.is_thread_alive())
        if st == "idle":
            ui["lbl_status"].configure(text="IDLE · ONLINE", text_color="#38BDF8")
            ui["lbl_act"].configure(
                text=str(ui.get("activity") or "On standby — chat or follow-up to wake")[:90], text_color=TEXT_MUTED
            )
        elif st == "running":
            ui["lbl_status"].configure(text="STARTING", text_color="#38BDF8")
            ui["lbl_act"].configure(text=str(ui.get("activity", ""))[:90], text_color=CYAN)
        else:
            ui["lbl_status"].configure(text=str(st).upper(), text_color=STATUS_COLORS.get(st, TEXT_MUTED))
            ui["lbl_act"].configure(
                text=str(ui.get("activity", ""))[:90],
                text_color=(CYAN if st in ("thinking", "acting", "working") else TEXT_MUTED),
            )
        lat = f" · {ui['latency']:.1f}s" if ui.get("latency") else ""
        ui["lbl_stats"].configure(text=f"{ui.get('steps', 0)} steps · {ui.get('tools', 0)} tools{lat}")
        if alive:
            ui["btn_stop"].configure(state="normal", fg_color=RED_DARK, hover_color=RED_HOVER, text="■ Stop")
        else:
            ui["btn_stop"].configure(state="disabled", fg_color="#334155", text="Stopped")

    def _update_inspector(self, agent_id: str) -> None:
        ui = self._agent_ui.get(agent_id)
        ag = self.swarm.agents.get(agent_id)
        if not ui:
            return
        self.lbl_insp_title.configure(text=f"{ui['name']} ({agent_id}) — {ui['role_label']} [{str(ui['status']).upper()}]")
        lines = [
            f"Model: {ui.get('model') or '(default)'}",
            f"Role: {ui['role_label']}   Status: {ui['status']}   Steps: {ui.get('steps', 0)}   Tool calls: {ui.get('tools', 0)}",
            f"Current activity: {ui.get('activity', '')}",
            "",
            "TASK:",
            str(ui.get("task", "")),
        ]
        if ag is not None and ag.result:
            lines += ["", "LATEST RESULT / SUMMARY:", str(ag.result)]
        elif ui.get("result"):
            lines += ["", "LATEST RESULT:", str(ui["result"])]
        if ag is not None:
            recent = [m for m in ag.messages if m.get("role") in ("assistant", "user", "tool")][-6:]
            if recent:
                lines += ["", "RECENT CONVERSATION:"]
                for m in recent:
                    role = m.get("role", "?").upper()
                    content = str(m.get("content") or "")
                    if m.get("tool_calls"):
                        content += " " + json.dumps(m["tool_calls"], default=str)
                    lines.append(f"[{role}] {content[:700]}")
        self._set_text(self.insp_box, "\n".join(lines))

    # ================================================================== TEAM CHAT, TASKS & FREE TIME

    def _ensure_chat_tags(self, color: str) -> None:
        try:
            tb = self.chat_box._textbox
            c = (color or "#22D3EE").strip()
            key = c.lstrip("#").lower()
            body_tag = f"cb_{key}"
            name_tag = f"cn_{key}"
            if not tb.tag_names(body_tag):
                tb.tag_configure(body_tag, foreground=c)
                tb.tag_configure(name_tag, foreground=c, font=(FONT_FAMILY, 11, "bold"))
        except Exception:
            pass

    def _chat_scroll_end(self) -> None:
        try:
            self.chat_box.configure(state="disabled")
            self.chat_box.see("end")
            tb = self.chat_box._textbox
            lines = int(tb.index("end-1c").split(".")[0])
            if lines > 1800:
                tb.configure(state="normal")
                tb.delete("1.0", f"{lines - 1500}.0")
                tb.configure(state="disabled")
        except Exception:
            pass

    def _append_chat_system(self, text: str) -> None:
        try:
            tb = self.chat_box._textbox
            if "chat_sys" not in tb.tag_names():
                tb.tag_configure("chat_sys", foreground=TEXT_MUTED)
            self.chat_box.configure(state="normal")
            tb.insert("end", f"[{time.strftime('%H:%M:%S')}] ", "chat_ts")
            tb.insert("end", f"{text}\n\n", "chat_sys")
        except Exception:
            pass
        self._chat_scroll_end()

    def _append_chat_message(self, sender: str, color: str, text: str, to: str = "") -> None:
        try:
            self._ensure_chat_tags(color)
            key = (color or "#22D3EE").strip().lstrip("#").lower()
            tb = self.chat_box._textbox
            ts = time.strftime("%H:%M:%S")
            self.chat_box.configure(state="normal")
            tb.insert("end", f"[{ts}] ", "chat_ts")
            tb.insert("end", str(sender), f"cn_{key}")
            if to:
                tb.insert("end", f"  →  {to}", "chat_to")
            tb.insert("end", "\n")
            body = str(text)
            if len(body) > 3000:
                body = body[:3000] + "\n…[trimmed in view]"
            tb.insert("end", body + "\n\n", f"cb_{key}")
        except Exception:
            pass
        self._chat_scroll_end()

    def _refresh_chat_targets(self) -> None:
        try:
            vals = ["Everyone (team)", "All (broadcast)"]
            with self.swarm._lock:
                ags = [a for a in self.swarm.agents.values() if a.is_thread_alive()]
            ags.sort(key=lambda a: (0 if a.role_key == "commander" else 1, a.id))
            names = []
            for a in ags:
                if a.name not in names:
                    names.append(a.name)
            vals.extend(names[:30])
            cur = self.om_chat_target.get()
            self.om_chat_target.configure(values=vals)
            if cur not in vals:
                self.om_chat_target.set("Everyone (team)")
        except Exception:
            pass

    def _target_from_chat_label(self, label: str) -> str:
        if label.startswith("Everyone"):
            return "team"
        if label.startswith("All ("):
            return "all"
        return label

    def _send_chat(self) -> None:
        text = self.chat_entry.get().strip()
        if not text:
            return
        if self.swarm.guard.kill_event.is_set():
            self._toast_status("Kill switch is latched! Click 'Re-arm Safety' first.")
            return
        target = self._target_from_chat_label(self.om_chat_target.get())
        ok, msg = self.swarm.send_user_message(text, target=target)
        if ok:
            try:
                self.chat_entry.delete(0, "end")
            except Exception:
                pass
        self._toast_status(msg)
        if not ok:
            self._append_chat_system(f"⚠ {msg}")

    def _on_chat_enter(self, _event=None):
        self._send_chat()
        return "break"

    def _on_no_disturb_toggle(self) -> None:
        enabled = bool(self.sw_no_disturb.get())
        self.config.set("no_disturb_background_mode", enabled)
        msg = (
            "No-disturb mode ON — teammates will stick to background work (files/web/scripts/chat) and avoid mouse/keyboard."
            if enabled
            else "No-disturb mode OFF — teammates may use desktop mouse/keyboard controls again."
        )
        self._toast_status(msg)
        self._append_chat_system(msg)

    def refresh_plan_badge(self) -> None:
        from ..plan import PRO_PRICE, is_pro

        if not hasattr(self, "lbl_plan"):
            return
        if is_pro(self.config):
            self.lbl_plan.configure(text=f"★ Pro {PRO_PRICE} · All Pro abilities unlocked", text_color=AMBER)
        else:
            self.lbl_plan.configure(text=f"Test (Free) · Upgrade to Pro {PRO_PRICE}", text_color=TEXT_MUTED)

    def _refresh_plan_button(self) -> None:
        from ..plan import is_pro

        if not hasattr(self, "btn_plan"):
            return
        try:
            if is_pro(self.config):
                self.btn_plan.configure(text="★ Pro Mode ACTIVE ($15/mo)", fg_color="#15803D", hover_color="#166534")
            else:
                self.btn_plan.configure(text="Upgrade · Pro $15/mo", fg_color="#7C3AED", hover_color="#6D28D9")
        except Exception:
            pass

    def set_plan_tier(self, tier: str) -> None:
        from ..plan import PRO_PRICE, is_pro, label_for_tier

        tier = "pro" if str(tier).strip().lower() == "pro" else "test"
        self.config.set("plan_tier", tier)
        if tier != "pro":
            self.swarm.set_free_time(False)
            if hasattr(self, "sw_free_time"):
                try:
                    self.sw_free_time.deselect()
                except Exception:
                    pass
        self.refresh_plan_badge()
        self._refresh_plan_button()
        try:
            win = getattr(self, "_settings_win", None)
            if win is not None and win.winfo_exists() and hasattr(win, "om_plan"):
                win.om_plan.set(label_for_tier(tier))
                win._on_plan_dropdown_change(win.om_plan.get())
        except Exception:
            pass
        msg = (
            f"Pro Mode active ({PRO_PRICE}) — Free-Time, Website, Coding, Gaming, and Building abilities unlocked."
            if is_pro(self.config)
            else "Switched to Test (Free) — Pro abilities locked. Switch back to Pro anytime via the Plan button."
        )
        self._toast_status(msg)
        self._append_chat_system(("⭐ " if is_pro(self.config) else "ℹ ") + msg)

    def open_plan_dialog(self) -> None:
        win = getattr(self, "_plan_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.lift()
                    win.focus()
                    return
            except Exception:
                pass
        self._plan_win = ProPlanDialog(self, self)

    def _on_free_time_toggle(self) -> None:
        from ..plan import is_pro

        enabled = bool(self.sw_free_time.get())
        if enabled and not is_pro(self.config):
            ok, msg = self.swarm.set_free_time(True)
            if not ok:
                self.sw_free_time.deselect()
            self._toast_status(msg)
            self._append_chat_system("🛑 " + msg)
            return
        if enabled and not self.swarm.guard.kill_event.is_set() and self.state() != "withdrawn":
            mode = str(self.config.get("approval_mode", "autopilot"))
            if mode != "autopilot":
                ask = messagebox.askyesno(
                    "Free-Time Mode",
                    "Let your teammates do whatever they want on the computer during their free time?\n\n"
                    "They'll explore, create things, research, and team up on their own projects. "
                    "They respect your files, but under the current approval policy they'd need your click for every action.\n\n"
                    "Switch to Autopilot approval while they play? (STOP SWARM / Ctrl+Alt+S always work instantly.)",
                )
                if ask:
                    self.swarm.set_approval_mode("autopilot")
                    self.om_approval.set("Autopilot (all auto)")
                    self._update_mode_desc("autopilot")
        ok, msg = self.swarm.set_free_time(enabled)
        if not ok:
            try:
                self.sw_free_time.deselect()
            except Exception:
                pass
        self._toast_status(msg)
        self._append_chat_system(("🎮 " if ok and enabled else "🛑 ") + msg)

    def _add_task_clicked(self) -> None:
        title = self.task_entry.get().strip()
        if not title:
            return
        try:
            t = self.swarm.create_team_task(title, created_by="You")
            self.task_entry.delete(0, "end")
            self._toast_status(f"Created {t['id']}: {t['title']}")
            self._refresh_team_tasks(force=True)
        except Exception as e:
            self._toast_status(f"Could not add task: {e}")

    def _task_action(self, task_id: str, action: str) -> None:
        try:
            if action == "claim_me":
                ok, msg = self.swarm.update_team_task(task_id, status="in_progress", owner="user", actor="User")
            elif action == "done":
                ok, msg = self.swarm.update_team_task(task_id, status="completed", actor="User")
            elif action == "reopen":
                ok, msg = self.swarm.update_team_task(task_id, status="pending", owner=" ", actor="User")
            elif action == "ask_team":
                ok, msg = self.swarm.update_team_task(task_id, status="pending", owner=" ", actor="User")
                if ok:
                    n = self.swarm.notify_idle_agents_of_tasks()
                    msg += f" Woke {n} idle teammate(s) to take it."
            else:
                return
            self._toast_status(msg)
            self._refresh_team_tasks(force=True)
        except Exception as e:
            self._toast_status(f"Task action failed: {e}")

    def _refresh_team_tasks(self, force: bool = False) -> None:
        try:
            tasks = self.swarm.list_team_tasks("all")
        except Exception:
            return
        sig = "|".join(
            f"{t['id']}:{t['status']}:{t.get('owner','')}:{len(t.get('result',''))}:{t.get('title','')}:{','.join(t.get('blocked_by') or [])}"
            for t in tasks
        )
        if not force and sig == self._last_tasks_sig:
            return
        self._last_tasks_sig = sig
        try:
            for w in list(self.tasks_scroll.winfo_children()):
                w.destroy()
            if not tasks:
                ctk.CTkLabel(
                    self.tasks_scroll,
                    text="No Team Tasks yet.\n\nAdd one above — or just tell your team what you need in Team Chat.\n"
                         "Teammates create and claim tasks here too, and will pick up open ones while you're away.",
                    font=_font(11), text_color=TEXT_MUTED, justify="center",
                ).pack(pady=30, padx=10)
                return
            order = {"in_progress": 0, "pending": 1, "completed": 2, "cancelled": 3}
            tasks = sorted(tasks, key=lambda t: (order.get(t["status"], 9), int(str(t["id"])[1:])))[:50]
            status_col = {"pending": AMBER, "in_progress": "#38BDF8", "completed": GREEN, "cancelled": TEXT_MUTED}
            for t in tasks:
                card = ctk.CTkFrame(self.tasks_scroll, fg_color=BG_INPUT, corner_radius=8, border_width=1, border_color=BORDER)
                card.pack(fill="x", padx=4, pady=4)
                hdr = ctk.CTkFrame(card, fg_color="transparent")
                hdr.pack(fill="x", padx=8, pady=(6, 0))
                st = t["status"]
                ctk.CTkLabel(
                    hdr, text=f"{t['id']} · {st.replace('_', ' ').upper()}", font=_font(10, "bold"),
                    text_color=status_col.get(st, TEXT_MUTED),
                ).pack(side="left")
                owner_txt = t.get("owner") or "unclaimed"
                ctk.CTkLabel(hdr, text=f"👤 {owner_txt}", font=_font(10), text_color=TEXT_MUTED).pack(side="right")
                ctk.CTkLabel(
                    card, text=t["title"], font=_font(12, "bold"), text_color=TEXT, anchor="w",
                    justify="left", wraplength=400,
                ).pack(fill="x", padx=8, pady=(2, 0))
                if t.get("description"):
                    ctk.CTkLabel(
                        card, text=t["description"][:260], font=_font(10), text_color=TEXT_MUTED, anchor="w",
                        justify="left", wraplength=400,
                    ).pack(fill="x", padx=8, pady=(1, 0))
                blocks = [b for b in (t.get("blocked_by") or []) if not any(x["id"] == b and x["status"] in ("completed", "cancelled") for x in tasks)]
                if blocks:
                    ctk.CTkLabel(card, text=f"⛔ blocked by {', '.join(blocks)}", font=_font(10), text_color=AMBER).pack(anchor="w", padx=8)
                if t.get("result"):
                    ctk.CTkLabel(
                        card, text=f"✔ {t['result'][:300]}", font=_font(10), text_color=GREEN, anchor="w",
                        justify="left", wraplength=400,
                    ).pack(fill="x", padx=8, pady=(2, 0))
                btns = ctk.CTkFrame(card, fg_color="transparent")
                btns.pack(fill="x", padx=8, pady=(4, 6))
                if st in ("pending", "in_progress"):
                    if t.get("owner") != "user":
                        ctk.CTkButton(
                            btns, text="🙋 I'll do it", width=86, height=24, fg_color="#26334D", hover_color="#334155",
                            font=_font(10), command=lambda tid=t["id"]: self._task_action(tid, "claim_me"),
                        ).pack(side="left", padx=(0, 4))
                    else:
                        ctk.CTkButton(
                            btns, text="↩ Let team take it", width=118, height=24, fg_color="#26334D", hover_color="#334155",
                            font=_font(10), command=lambda tid=t["id"]: self._task_action(tid, "ask_team"),
                        ).pack(side="left", padx=(0, 4))
                    ctk.CTkButton(
                        btns, text="✔ Done", width=66, height=24, fg_color="#15803D", hover_color="#166534",
                        font=_font(10, "bold"), command=lambda tid=t["id"]: self._task_action(tid, "done"),
                    ).pack(side="left")
                else:
                    ctk.CTkButton(
                        btns, text="↩ Reopen", width=72, height=24, fg_color=BG_CARD, hover_color=BORDER,
                        font=_font(10), command=lambda tid=t["id"]: self._task_action(tid, "reopen"),
                    ).pack(side="left")
        except Exception as e:
            print(f"[OpenHive UI] task render error: {e}")

    def _on_chat_message_event(self, ev: dict) -> None:
        sender = ev.get("sender", "Agent")
        kind = ev.get("kind", "chat")
        to_name = ev.get("to", "")
        if kind == "user":
            to_disp = {"team": "Everyone (team)", "user": "You"}.get(to_name, to_name)
        elif to_name == "user":
            to_disp = "you"
        elif to_name in ("all", ""):
            to_disp = "team" if to_name == "all" else ""
        else:
            to_disp = to_name
        self._append_chat_message(sender, ev.get("color", "#22D3EE"), ev.get("text", ""), to_disp)

    # ================================================================== FEED & BLACKBOARD

    def _configure_feed_tags(self) -> None:
        tb = self.feed_box._textbox
        tb.tag_configure("bold", font=(FONT_FAMILY, 11, "bold"))
        for tag, color in [
            ("ts", TEXT_DIM), ("user_msg", CYAN), ("thought", "#C4B5FD"),
            ("tool_call", AMBER), ("tool_result", "#CBD5E1"), ("report", GREEN),
            ("error", RED), ("denied", "#F87171"), ("system", TEXT_MUTED),
            ("chat", "#F472B6"), ("msg", "#A78BFA"),
        ]:
            tb.tag_configure(tag, foreground=color)

    def _append_feed(self, kind: str, title: str, text: str) -> None:
        if kind not in ("user_msg", "thought", "tool_call", "tool_result", "report", "error", "denied", "system", "chat", "msg"):
            kind = "system"
        ts = time.strftime("%H:%M:%S")
        tb = self.feed_box._textbox
        try:
            self.feed_box.configure(state="normal")
            tb.insert("end", f"[{ts}] ", "ts")
            label_map = {
                "tool_call": "TOOL", "tool_result": "RESULT", "report": "REPORT",
                "thought": "THOUGHT", "user_msg": "USER", "denied": "DENIED",
                "error": "ERROR", "system": "INFO",
            }
            tb.insert("end", f"{label_map.get(kind, kind.upper())} · {title}\n", (kind, "bold"))
            body = str(text)
            if len(body) > 2200:
                body = body[:2200] + "\n...[trimmed in view]"
            tb.insert("end", body + "\n\n", kind)
            line_count = int(tb.index("end-1c").split(".")[0])
            if line_count > 1600:
                tb.delete("1.0", f"{line_count - 1400}.0")
            self.feed_box.see("end")
            self.feed_box.configure(state="disabled")
        except Exception:
            pass

        # Persist to JSONL transcript asynchronously-free append (small)
        try:
            with open(self._transcript_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": ts, "kind": kind, "title": title, "text": str(text)[:4000]}, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _refresh_blackboard(self) -> None:
        snap = self.swarm.blackboard.snapshot()
        if not snap:
            txt = "(Blackboard is empty. Agents write shared notes here using write_blackboard.)"
        else:
            txt = "\n\n".join(f"■ {k}\n{v}" for k, v in sorted(snap.items()))
        self._set_text(self.bb_box, txt)

    @staticmethod
    def _set_text(widget: ctk.CTkTextbox, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    # ================================================================== APPROVALS

    def _approve_card(self, req_id: str, modified_args: dict | None) -> None:
        self.swarm.approvals.approve(req_id, modified_args)

    def _deny_card(self, req_id: str, feedback: str) -> None:
        self.swarm.approvals.deny(req_id, feedback)

    def _approve_all(self) -> None:
        n = self.swarm.approvals.approve_all()
        if n:
            self._toast_status(f"Approved {n} pending request(s).")

    def _deny_all(self) -> None:
        n = self.swarm.approvals.deny_all("Denied by user (Deny All).")
        if n:
            self._toast_status(f"Denied {n} pending request(s).")

    def _sync_approval_cards(self) -> None:
        pending = self.swarm.approvals.get_pending()
        pending_ids = {r.id for r in pending}
        for rid in list(self._approval_cards.keys()):
            if rid not in pending_ids:
                try:
                    self._approval_cards.pop(rid).destroy()
                except Exception:
                    pass
        for r in pending:
            if r.id not in self._approval_cards:
                try:
                    card = ApprovalCard(self.ap_scroll, r, self._approve_card, self._deny_card)
                    self._approval_cards[r.id] = card
                except Exception as e:
                    self._toast_status(f"Approval card error: {e}")
        if self._approval_cards:
            self.lbl_no_ap.pack_forget()
            for rid in sorted(self._approval_cards.keys()):
                try:
                    self._approval_cards[rid].pack(fill="x", padx=4, pady=5)
                except Exception:
                    pass
        else:
            self.lbl_no_ap.pack(pady=24, padx=12)

        cnt = len(pending)
        self.lbl_ap_title.configure(text=f"Approval Inbox ({cnt})" if cnt else "Approval Inbox")
        self.badge_ap.set_status(f"{cnt} pending" if cnt else "0 pending", AMBER if cnt else "#475569")

    # ================================================================== EVENT PUMPING

    def _poll_bus(self) -> None:
        try:
            events = self.swarm.bus.drain(max_events=250)
            for ev in events:
                try:
                    self._handle_bus_event(ev)
                except Exception as e:
                    print(f"[OpenHive UI] event error: {e}")
        except Exception:
            pass
        if not self._stop_bg.is_set():
            self.after(80, self._poll_bus)

    def _handle_bus_event(self, ev: dict) -> None:
        et = ev.get("type")
        if et == "agent_added":
            aid = ev["agent_id"]
            info = {
                "name": ev.get("name", aid), "role_key": ev.get("role_key", "generalist"),
                "role_label": ev.get("role_label", "Agent"), "role_color": ev.get("role_color", "#6366F1"),
                "color": ev.get("role_color", "#6366F1"), "badge": ev.get("badge", "AG"),
                "task": ev.get("task", ""), "status": ev.get("status", "idle"), "model": ev.get("model", ""),
            }
            self._ensure_agent_ui(aid, info)
            self.canvas.upsert_agent(aid, **info)
            if info["role_key"] != "commander":
                self.canvas.pulse(None, aid, info["role_color"])
            self._refresh_chat_targets()

        elif et == "chat_message":
            self._on_chat_message_event(ev)

        elif et == "tasks_updated":
            self._refresh_team_tasks(force=True)

        elif et == "free_time_changed":
            try:
                if ev.get("enabled"):
                    self.sw_free_time.select()
                else:
                    self.sw_free_time.deselect()
            except Exception:
                pass

        elif et == "hotkey_toggle_window":
            self.toggle_window()

        elif et == "agent_spoke_user":
            try:
                if self.state() == "withdrawn" and self.tray is not None:
                    self.tray.notify(str(ev.get("text", ""))[:180], f"{ev.get('name', 'Teammate')} says")
            except Exception:
                pass

        elif et == "agent_idle":
            aid = ev.get("agent_id")
            if aid in self._agent_ui:
                ui = self._agent_ui[aid]
                ui["status"] = "idle"
                ui["activity"] = "On standby — chat or follow-up to wake"
                if ev.get("result"):
                    ui["result"] = ev.get("result", "")
                ag = self.swarm.agents.get(aid)
                if ag:
                    ui["steps"] = ag.steps
                    ui["tools"] = ag.tool_calls_count
                self._refresh_agent_card(ui)
                self.canvas.upsert_agent(aid, status="idle")
                if self._selected_agent_id == aid:
                    self._update_inspector(aid)

        elif et == "agent_started":
            aid = ev["agent_id"]
            if aid in self._agent_ui:
                self._agent_ui[aid]["status"] = "thinking"

        elif et == "agent_status":
            aid = ev["agent_id"]
            if aid in self._agent_ui:
                ui = self._agent_ui[aid]
                ui["status"] = ev.get("status", ui["status"])
                ui["activity"] = ev.get("activity") or ui["activity"]
                self._refresh_agent_card(ui)
                self.canvas.upsert_agent(aid, status=ui["status"])
            ag = self.swarm.agents.get(aid)
            if ag is not None and aid in self._agent_ui:
                self._agent_ui[aid]["steps"] = ag.steps
                self._agent_ui[aid]["tools"] = ag.tool_calls_count
                self._refresh_agent_card(self._agent_ui[aid])

        elif et == "agent_activity":
            aid = ev["agent_id"]
            if aid in self._agent_ui:
                self._agent_ui[aid]["activity"] = ev.get("activity", "")
                self._agent_ui[aid]["lbl_act"].configure(text=str(ev.get("activity", ""))[:90])

        elif et == "agent_latency":
            aid = ev["agent_id"]
            if aid in self._agent_ui:
                self._agent_ui[aid]["latency"] = float(ev.get("latency") or 0.0)
                ag = self.swarm.agents.get(aid)
                if ag:
                    self._agent_ui[aid]["steps"] = ag.steps
                    self._agent_ui[aid]["tools"] = ag.tool_calls_count
                self._refresh_agent_card(self._agent_ui[aid])

        elif et == "agent_finished":
            aid = ev["agent_id"]
            if aid in self._agent_ui:
                ui = self._agent_ui[aid]
                ui["status"] = ev.get("status", "done")
                ui["result"] = ev.get("result", "")
                ui["activity"] = ui["status"].capitalize()
                ag = self.swarm.agents.get(aid)
                if ag:
                    ui["steps"] = ag.steps
                    ui["tools"] = ag.tool_calls_count
                self._refresh_agent_card(ui)
                self.canvas.upsert_agent(aid, status=ui["status"])
                if self._selected_agent_id == aid:
                    self._update_inspector(aid)

        elif et == "inbox_message":
            aid = ev.get("agent_id")
            if aid:
                self.canvas.pulse(None, aid, PURPLE)

        elif et == "feed":
            self._append_feed(ev.get("kind", "system"), ev.get("agent_name", "Agent"), ev.get("text", ""))
            aid = ev.get("agent_id")
            if ev.get("kind") == "tool_call" and aid in self._agent_ui:
                self._agent_ui[aid]["tools"] = self._agent_ui[aid].get("tools", 0) + 1
                self._agent_ui[aid]["lbl_stats"].configure(
                    text=f"{self._agent_ui[aid].get('steps', 0)} steps · {self._agent_ui[aid]['tools']} tools"
                )
            if aid:
                col = ev.get("agent_color") or CYAN
                self.canvas.pulse(aid, None, col)

        elif et == "approval_requested":
            req = ev.get("request")
            self._sync_approval_cards()
            if req is not None:
                self._append_feed("system", "Approval Needed", f"{req.agent_name} requests {req.tool_name}: {req.summary}")
                if self.config.get("alert_sound", True):
                    try:
                        winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
                    except Exception:
                        pass
            if str(self.config.get("provider")) and self.tabs.get() != "Live Feed":
                # Do not force-switch tabs while user is reading, just flash status bar
                pass

        elif et == "approval_resolved":
            self._sync_approval_cards()

        elif et == "approval_mode_changed":
            mode = ev.get("mode", "everything")
            self.om_approval.set(APPROVAL_LABELS.get(mode, "Approve Everything"))
            self._update_mode_desc(mode)

        elif et == "blackboard_update":
            self._refresh_blackboard()

        elif et == "screenshot_taken":
            p = ev.get("path")
            if p and Path(p).exists():
                self._load_preview_from_file(p)

        elif et == "emergency_stop":
            reason = ev.get("reason", "Emergency stop")
            self._refresh_kill_ui(True)
            self._toast_status(f"⚠ EMERGENCY STOP: {reason} — Click 'Re-arm Safety' when ready.")
            self._append_feed("error", "Emergency Stop", reason)
            try:
                winsound.PlaySound("SystemHand", winsound.SND_ALIAS | winsound.SND_ASYNC)
            except Exception:
                pass

        elif et == "safety_reset":
            self._refresh_kill_ui(False)

        elif et == "mission_started":
            self._refresh_blackboard()
            self._append_feed("system", f"Mission #{ev.get('mission_id')}", f"Goal: {ev.get('goal')}")

        elif et == "mission_commander_done":
            self._append_feed("report", "Commander Finished", ev.get("summary", ""))

        elif et == "mission_complete":
            dur = float(ev.get("duration") or 0.0)
            self._append_feed("system", "Mission Complete", f"All agents finished in {dur:.1f}s.")
            self._toast_status(f"Mission complete ({dur:.0f}s). See reports in Live Feed / Inspector.")

        elif et == "agents_cleared":
            self._agent_ui.clear()
            self.canvas.remove_all()
            self.lbl_agents_count.configure(text="Agents (0)")
            self._refresh_chat_targets()
            self._refresh_team_tasks(force=True)

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "toast":
                    try:
                        self.lbl_toast.configure(text=str(payload)[:170])
                    except Exception:
                        pass
                elif kind == "preview":
                    img = payload
                    try:
                        ctk_img = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)
                        self._preview_img_ref = ctk_img
                        self.lbl_preview.configure(image=ctk_img, text="")
                    except Exception:
                        pass
                    self._preview_busy = False
                elif kind == "model_values":
                    vals = payload
                    cur = self.cb_model.get()
                    self.cb_model.configure(values=vals)
                    if cur:
                        self.cb_model.set(cur)
                elif kind == "backend_status":
                    prov, gx_ok, ol_ok = payload
                    self._apply_backend_status(prov, gx_ok, ol_ok)
                elif kind == "refresh_bar":
                    self.refresh_backend_bar()
                elif kind == "show_window":
                    self.show_window()
                elif kind == "hide_window":
                    self.hide_to_tray()
                elif kind == "toggle_window":
                    self.toggle_window()
                elif kind == "tray_stop_swarm":
                    self.swarm.emergency_stop("Tray → STOP SWARM pressed")
                elif kind == "tray_rearm_safety":
                    self._rearm_safety()
                elif kind == "quit_app":
                    self.quit_app()
                    return
        except queue.Empty:
            pass
        if not self._stop_bg.is_set():
            self.after(200, self._poll_ui_queue)

    # ================================================================== WINDOW / TRAY LIFECYCLE

    def _enter_background_mode(self) -> None:
        try:
            self.withdraw()
        except Exception:
            pass
        if self.cursor_overlay is not None:
            self.after(60, self.cursor_overlay.ensure_visible)
        try:
            if self.tray is not None and self.tray.is_running and not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.after(1100, lambda: self.tray.notify(
                    "Running in the background. Teammates stay online — right-click the tray icon to STOP or Quit.",
                    "OpenHive is alive",
                ))
        except Exception:
            pass
        self._append_feed("system", "Background Mode", "OpenHive is running in the system tray. Ctrl+Alt+H shows the window; Ctrl+Alt+S stops everything.")

    def _minimize_to_taskbar(self) -> None:
        try:
            self.iconify()
        except Exception:
            pass
        if self.cursor_overlay is not None:
            self.after(60, self.cursor_overlay.ensure_visible)

    def show_window(self) -> None:
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(300, lambda: self._drop_topmost())
            self.focus_force()
        except Exception:
            pass
        if self.cursor_overlay is not None:
            self.after(60, self.cursor_overlay.ensure_visible)

    def _drop_topmost(self) -> None:
        try:
            self.attributes("-topmost", False)
        except Exception:
            pass

    def hide_to_tray(self, silent: bool = False) -> None:
        if self.tray is None or not self.tray.is_running:
            if not silent:
                self._toast_status("System tray icon is unavailable — keeping the window open.")
            return
        try:
            self.withdraw()
        except Exception:
            pass
        if self.cursor_overlay is not None:
            self.after(60, self.cursor_overlay.ensure_visible)
        if not self._tray_hint_shown and not silent:
            self._tray_hint_shown = True
            try:
                self.tray.notify(
                    "OpenHive keeps running in the background. Teammates stay online — right-click the tray icon to STOP or Quit.",
                    "Still alive in the tray",
                )
            except Exception:
                pass

    def toggle_window(self) -> None:
        try:
            st = self.state()
            if st in ("withdrawn", "iconic"):
                self.show_window()
            else:
                self.hide_to_tray()
        except Exception:
            pass

    def _toast_status(self, msg: str) -> None:
        # Always render on the main thread via _poll_ui_queue
        self._ui_queue.put(("toast", str(msg)))

    def _periodic_ui_tick(self) -> None:
        if self._stop_bg.is_set():
            return
        now = time.time()
        # Keep approval cards reconciled (catches cancellations)
        self._sync_approval_cards()
        if self._selected_agent_id and self.tabs.get() == "Inspector":
            # Update stats line without resetting scroll if user isn't at bottom
            pass
        if self._preview_live and now - self._last_preview_ts > 1.8 and not self._preview_busy:
            self._request_preview()
        try:
            self._refresh_team_tasks()
        except Exception:
            pass
        try:
            status = self.swarm.idle_summary_text()
            if self.swarm.free_time_enabled:
                status += " · 🎮 Free-Time ON"
                if self.swarm.free_time_note:
                    status += f" · {self.swarm.free_time_note}"
            self.lbl_team_status.configure(text=status[:120])
        except Exception:
            pass
        self.after(1200, self._periodic_ui_tick)

    # ================================================================== SCREEN PREVIEW

    def _on_live_switch(self) -> None:
        self._preview_live = bool(self.sw_live.get())
        if self._preview_live:
            self._request_preview()

    def _request_preview_once(self) -> None:
        self._request_preview()

    def _request_preview(self) -> None:
        if self._preview_busy:
            return
        self._preview_busy = True
        self._last_preview_ts = time.time()

        def run():
            try:
                import mss
                from PIL import Image
                with mss.MSS() as sct:
                    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    raw = sct.grab(mon)
                    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                    img.thumbnail((380, 245), Image.Resampling.LANCZOS)
                    self._ui_queue.put(("preview", img))
            except Exception as e:
                self._preview_busy = False
                self._ui_queue.put(("toast", f"Screen preview error: {e}"))

        threading.Thread(target=run, daemon=True).start()

    def _load_preview_from_file(self, path: str) -> None:
        def run():
            try:
                from PIL import Image
                with Image.open(path) as im:
                    img = im.convert("RGB")
                    img.thumbnail((380, 245), Image.Resampling.LANCZOS)
                    self._ui_queue.put(("preview", img))
            except Exception:
                self._preview_busy = False

        threading.Thread(target=run, daemon=True).start()

    # ================================================================== TELEMETRY

    def _start_background_threads(self) -> None:
        import psutil

        psutil.cpu_percent(interval=None)

        def hw_probe():
            self._npu_hw_cache = detect_npu_hardware()

        threading.Thread(target=hw_probe, daemon=True).start()

        def loop():
            last_net_check = 0.0
            while not self._stop_bg.is_set():
                m = {"available": False, "tps": 0.0, "active": False, "decode_tps": 0.0}
                try:
                    import psutil
                    cpu = psutil.cpu_percent(interval=None)
                    mem = psutil.virtual_memory()
                    any_thinking = any(
                        ui.get("status") in ("thinking", "working", "acting")
                        for ui in list(self._agent_ui.values())
                    )
                    m = self.geniex_server.read_metrics(host=str(self.config.get("geniex_host", "127.0.0.1:18181"))) if self._geniex_reachable else {"available": False, "tps": 0.0, "active": False}
                    self._last_tps = m.get("decode_tps", 0.0) or m.get("tps", 0.0)
                    npu = self.npu_monitor.sample(npu_busy_hint=False)
                    if npu.get("learned") and npu.get("luid") and npu["luid"] != self.config.get("npu_luid"):
                        self.config.set("npu_luid", npu["luid"])

                    now = time.time()
                    if now - last_net_check > 5.0:
                        last_net_check = now
                        gx_ok = self.geniex_server.is_reachable(str(self.config.get("geniex_url", "http://127.0.0.1:18181/v1")), timeout=1.2)
                        self._geniex_reachable = gx_ok
                        self._npu_evidence = self.geniex_server.npu_evidence() if gx_ok else {"htp_loaded": False, "evidence": []}
                        prov = str(self.config.get("provider", "geniex"))
                        ol_ok = self._ollama_reachable
                        if prov == "ollama":
                            try:
                                import requests
                                r = requests.get(str(self.config.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/") + "/api/tags", timeout=1.2)
                                ol_ok = r.status_code == 200
                            except Exception:
                                ol_ok = False
                        self._ui_queue.put(("backend_status", (prov, gx_ok, ol_ok)))

                    item = {
                        "cpu": cpu, "ram_used_gb": mem.used / (1024 ** 3), "ram_total_gb": mem.total / (1024 ** 3),
                        "ram_avail_gb": mem.available / (1024 ** 3), "npu": npu, "tps": self._last_tps,
                        "htp_active": bool(m.get("active", False)),
                        "htp_loaded": self._npu_evidence.get("htp_loaded", False),
                    }
                    try:
                        self._telemetry_queue.put_nowait(item)
                    except queue.Full:
                        try:
                            self._telemetry_queue.get_nowait()
                            self._telemetry_queue.put_nowait(item)
                        except Exception:
                            pass
                except Exception:
                    pass
                self._stop_bg.wait(1.3)

        threading.Thread(target=loop, daemon=True).start()

    def _poll_telemetry(self) -> None:
        try:
            latest = None
            while True:
                latest = self._telemetry_queue.get_nowait()
        except queue.Empty:
            pass
        if latest is not None:
            try:
                npu = latest["npu"]
                tps = float(latest.get("tps") or 0.0)
                if str(self.config.get("provider", "geniex")) == "geniex":
                    self.npu_meter.update_htp(
                        bool(latest.get("htp_loaded")),
                        decode_tps=tps,
                        active=bool(latest.get("htp_active")),
                    )
                else:
                    self.npu_meter.update_value(float(npu.get("util", 0.0)))
                self.lbl_sys.configure(
                    text=f"CPU {latest['cpu']:.0f}% · RAM {latest['ram_used_gb']:.1f}/{latest['ram_total_gb']:.1f} GB ({latest['ram_avail_gb']:.1f} free)"
                )
            except Exception:
                pass
        if not self._stop_bg.is_set():
            self.after(600, self._poll_telemetry)

    # ================================================================== SHUTDOWN

    def _on_close(self) -> None:
        # X hides to the tray while agents stay alive — use tray "Quit" or File-less full exit to stop the app.
        if self._quitting:
            return
        if bool(self.config.get("run_in_background", True)):
            self.hide_to_tray()
            return
        self.quit_app()

    def quit_app(self) -> None:
        """Full, idempotent teardown (tray Quit / IPC QUIT / exit when background disabled)."""
        if self._quitting:
            return
        self._quitting = True
        self._stop_bg.set()
        try:
            self.swarm.stop_all_agents()
        except Exception:
            pass
        try:
            self.swarm.close()
        except Exception:
            pass
        try:
            set_keep_awake(False)
        except Exception:
            pass
        try:
            self.swarm.guard.stop_hotkey()
        except Exception:
            pass
        try:
            if self._instance_server is not None:
                self._instance_server.stop()
        except Exception:
            pass
        try:
            if self.cursor_overlay is not None:
                self.cursor_overlay.destroy()
        except Exception:
            pass
        try:
            if self.tray is not None:
                self.tray.stop()
        except Exception:
            pass
        try:
            self.npu_monitor.close()
        except Exception:
            pass
        # If we launched a GenieX process, shut it down to free several GB of RAM on this laptop
        try:
            if self.geniex_server is not None and self.geniex_server.process is not None:
                self.geniex_server.stop()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def run_app(start_background: bool = False, start_minimized: bool = False) -> None:
    app = OpenHiveApp(start_background=start_background, start_minimized=start_minimized)
    app.mainloop()


if __name__ == "__main__":
    run_app()