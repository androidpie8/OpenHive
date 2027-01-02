"""Settings and Model/Server Manager dialogs."""

from __future__ import annotations

import threading

import customtkinter as ctk

from ..llm.ollama_client import OllamaClient
from ..npu import GenieXServer
from .theme import ACCENT, ACCENT_HOVER, AMBER, BG_CARD, BG_DARK, BG_INPUT, BG_PANEL, BORDER, CYAN, FONT_FAMILY, GREEN, RED_DARK, TEXT, TEXT_MUTED

FONT = (FONT_FAMILY, 11)


class ServerSettingsDialog(ctk.CTkToplevel):
    def __init__(self, master, app) -> None:
        super().__init__(master)
        self.app = app
        self.config = app.config
        self.swarm = app.swarm
        self.geniex: GenieXServer = app.geniex_server

        self.title("OpenHive — AI Backend, NPU & Safety Settings")
        self.geometry("820x720")
        self.minsize(780, 640)
        self.configure(fg_color=BG_DARK)
        self.transient(master)
        self.grab_set()

        self._pull_cancel = threading.Event()

        tabs = ctk.CTkTabview(self, fg_color=BG_PANEL, segmented_button_selected_color=ACCENT, segmented_button_unselected_color=BG_CARD)
        tabs.pack(fill="both", expand=True, padx=12, pady=12)
        t_npu = tabs.add("Hexagon NPU (GenieX)")
        t_ollama = tabs.add("Ollama (CPU)")
        t_swarm = tabs.add("Swarm & Safety")

        # ---------------- NPU TAB ----------------
        ctk.CTkLabel(t_npu, text="Qualcomm Hexagon NPU — GenieX Server", font=ctk.CTkFont(family=FONT_FAMILY, size=16, weight="bold"), text_color=CYAN).pack(anchor="w", padx=14, pady=(12, 4))
        self.npu_hw_label = ctk.CTkLabel(t_npu, text="Detecting NPU hardware...", text_color=TEXT_MUTED, justify="left", anchor="w")
        self.npu_hw_label.pack(fill="x", padx=14)
        threading.Thread(target=self._load_hw_info, daemon=True).start()

        form = ctk.CTkFrame(t_npu, fg_color=BG_CARD, corner_radius=10)
        form.pack(fill="x", padx=14, pady=10)
        form.columnconfigure(1, weight=1)

        self.e_geniex_host = self._row_entry(form, 0, "Server host:port", str(self.config.get("geniex_host")))
        self.e_geniex_url = self._row_entry(form, 1, "OpenAI base URL (/v1)", str(self.config.get("geniex_url")))
        self.e_geniex_model = self._row_entry(form, 2, "Model name", str(self.config.get("geniex_model")))

        ctk.CTkLabel(form, text="Compute device", text_color=TEXT).grid(row=3, column=0, sticky="w", padx=12, pady=6)
        self.om_compute = ctk.CTkOptionMenu(form, values=["npu", "hybrid", "gpu", "cpu"], fg_color=BG_INPUT, button_color=ACCENT, button_hover_color=ACCENT_HOVER)
        self.om_compute.set(str(self.config.get("geniex_compute", "npu")))
        self.om_compute.grid(row=3, column=1, sticky="ew", padx=12, pady=6)

        self.e_geniex_nctx = self._row_entry(form, 4, "Context window (nctx)", str(self.config.get("geniex_nctx", 8192)))
        self.e_power_mode = self._row_entry(form, 5, "HTP power mode", str(self.config.get("geniex_power_mode", "sustained_high_performance")))
        self.cb_think = ctk.CTkCheckBox(form, text="Enable model 'thinking' tokens (slower; off recommended)", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("geniex_think"):
            self.cb_think.select()
        self.cb_think.grid(row=6, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        btns = ctk.CTkFrame(t_npu, fg_color="transparent")
        btns.pack(fill="x", padx=14, pady=(2, 4))
        self.btn_start_npu = ctk.CTkButton(btns, text="▶ Start NPU Server", fg_color="#15803D", hover_color="#166534", command=self._start_geniex)
        self.btn_start_npu.pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="■ Stop NPU Server", fg_color=RED_DARK, command=self._stop_geniex).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Save & Use NPU", fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self._save_npu).pack(side="left")

        self.npu_status_lbl = ctk.CTkLabel(t_npu, text="Server status: checking...", text_color=TEXT_MUTED, justify="left", anchor="w", wraplength=740)
        self.npu_status_lbl.pack(fill="x", padx=14, pady=(4, 2))

        # Pull models section
        pull_box = ctk.CTkFrame(t_npu, fg_color=BG_CARD, corner_radius=10)
        pull_box.pack(fill="x", padx=14, pady=8)
        ctk.CTkLabel(pull_box, text="Download NPU Model (AI Hub / HuggingFace GGUF)", font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"), text_color=TEXT).pack(anchor="w", padx=12, pady=(10, 4))
        row_p = ctk.CTkFrame(pull_box, fg_color="transparent")
        row_p.pack(fill="x", padx=12)
        self.e_pull_spec = ctk.CTkEntry(row_p, placeholder_text="e.g. qualcomm/Qwen3-4B-Instruct-2507", fg_color=BG_INPUT)
        self.e_pull_spec.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.e_pull_spec.insert(0, str(self.config.get("geniex_model")))
        self.btn_pull_npu = ctk.CTkButton(row_p, text="Download / Pull", width=140, fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self._pull_geniex)
        self.btn_pull_npu.pack(side="left")

        presets_row = ctk.CTkFrame(pull_box, fg_color="transparent")
        presets_row.pack(fill="x", padx=12, pady=(6, 0))
        ctk.CTkLabel(presets_row, text="Presets:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 6))
        for label, spec in [
            ("Qwen3-1.7B GGUF (NPU)", "unsloth/Qwen3-1.7B-GGUF:Q4_0"),
            ("Qwen3-4B GGUF (NPU)", "unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_0"),
            ("Qwen3-0.6B GGUF (tiny)", "unsloth/Qwen3-0.6B-GGUF:Q4_0"),
            ("Qwen3-1.7B (AI Hub)", "qualcomm/Qwen3-1.7B"),
        ]:
            ctk.CTkButton(presets_row, text=label, width=130, height=24, fg_color="#273449", hover_color="#334155",
                          font=ctk.CTkFont(size=11), command=lambda s=spec: self._set_pull_spec(s)).pack(side="left", padx=(0, 6))

        self.pull_progress = ctk.CTkLabel(pull_box, text="Models already cached are listed below.", text_color=CYAN, wraplength=740, justify="left", anchor="w")
        self.pull_progress.pack(fill="x", padx=12, pady=(6, 2))

        self.cached_lbl = ctk.CTkLabel(pull_box, text="Checking cached models...", text_color=TEXT_MUTED, justify="left", anchor="w")
        self.cached_lbl.pack(fill="x", padx=12, pady=(0, 10))
        threading.Thread(target=self._refresh_cached_models, daemon=True).start()
        self._poll_npu_status()

        # ---------------- OLLAMA TAB ----------------
        ctk.CTkLabel(t_ollama, text="Ollama Backend (runs on Snapdragon CPU)", font=ctk.CTkFont(family=FONT_FAMILY, size=16, weight="bold"), text_color=AMBER).pack(anchor="w", padx=14, pady=(14, 4))
        ctk.CTkLabel(
            t_ollama,
            text="Note: Ollama for Windows ARM64 currently executes on CPU (no Hexagon NPU backend shipped yet). Great as a fallback.\nSmall models like qwen2.5:3b or qwen2.5:1.5b run well on CPU with 7.6 GB RAM.",
            text_color=TEXT_MUTED, wraplength=740, justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 10))

        oform = ctk.CTkFrame(t_ollama, fg_color=BG_CARD, corner_radius=10)
        oform.pack(fill="x", padx=14, pady=6)
        oform.columnconfigure(1, weight=1)
        self.e_ollama_url = self._row_entry(oform, 0, "Ollama URL", str(self.config.get("ollama_url")))
        self.e_ollama_model = self._row_entry(oform, 1, "Ollama model", str(self.config.get("ollama_model")))

        ob = ctk.CTkFrame(t_ollama, fg_color="transparent")
        ob.pack(fill="x", padx=14, pady=8)
        ctk.CTkButton(ob, text="▶ Start Ollama Server", fg_color="#15803D", hover_color="#166534", command=self._start_ollama).pack(side="left", padx=(0, 8))
        ctk.CTkButton(ob, text="Save & Use Ollama", fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self._save_ollama).pack(side="left")

        pull_o = ctk.CTkFrame(t_ollama, fg_color=BG_CARD, corner_radius=10)
        pull_o.pack(fill="x", padx=14, pady=10)
        ctk.CTkLabel(pull_o, text="Download Ollama Model", font=ctk.CTkFont(weight="bold"), text_color=TEXT).pack(anchor="w", padx=12, pady=(10, 4))
        orow = ctk.CTkFrame(pull_o, fg_color="transparent")
        orow.pack(fill="x", padx=12)
        self.e_ollama_pull = ctk.CTkEntry(orow, fg_color=BG_INPUT)
        self.e_ollama_pull.insert(0, str(self.config.get("ollama_model")))
        self.e_ollama_pull.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.btn_pull_ollama = ctk.CTkButton(orow, text="Pull Model", width=130, fg_color=ACCENT, command=self._pull_ollama)
        self.btn_pull_ollama.pack(side="left")
        self.ollama_status_lbl = ctk.CTkLabel(pull_o, text="", text_color=CYAN, wraplength=740, justify="left", anchor="w")
        self.ollama_status_lbl.pack(fill="x", padx=12, pady=10)

        # ---------------- SWARM & SAFETY TAB ----------------
        sform = ctk.CTkScrollableFrame(t_swarm, fg_color=BG_CARD, corner_radius=10)
        sform.pack(fill="both", expand=True, padx=14, pady=12)
        sform.columnconfigure(1, weight=1)

        ctk.CTkLabel(sform, text="Max AI agents on desktop/team (1-64):", font=FONT, text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 6))
        agents_row = ctk.CTkFrame(sform, fg_color="transparent")
        agents_row.grid(row=0, column=1, sticky="ew", padx=12, pady=(10, 6))
        self.lbl_max_agents = ctk.CTkLabel(agents_row, text=str(int(self.config.get("max_agents", 24))), font=("Segoe UI", 11, "bold"), text_color=TEXT, width=34)
        self.lbl_max_agents.pack(side="left", padx=(0, 8))
        self.sl_max_agents = ctk.CTkSlider(agents_row, from_=1, to=64, number_of_steps=63, command=self._on_max_agents_change)
        try:
            self.sl_max_agents.set(max(1, min(64, int(self.config.get("max_agents", 24)))))
        except Exception:
            self.sl_max_agents.set(24)
        self.sl_max_agents.pack(side="left", fill="x", expand=True)
        self.e_max_agents = None
        self.e_max_steps = self._row_entry(sform, 1, "Max steps per burst (0 = unlimited)", str(self.config.get("max_steps_per_agent", 0)))
        self.e_max_tokens = self._row_entry(sform, 2, "Max tokens per model reply (0 = no limit)", str(self.config.get("max_tokens", 0)))
        self.e_temperature = self._row_entry(sform, 3, "Temperature (0.0 - 1.0)", str(self.config.get("temperature", 0.2)))

        ctk.CTkLabel(sform, text="Tool calling mode", text_color=TEXT).grid(row=4, column=0, sticky="w", padx=12, pady=6)
        self.om_tool_mode = ctk.CTkOptionMenu(sform, values=["auto", "native", "json"], fg_color=BG_INPUT, button_color=ACCENT)
        self.om_tool_mode.set(str(self.config.get("tool_mode", "auto")))
        self.om_tool_mode.grid(row=4, column=1, sticky="ew", padx=12, pady=6)

        self.cb_approve_internal = ctk.CTkCheckBox(sform, text="Also require approval for swarm coordination (spawn/wait/blackboard)", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("approve_internal", False):
            self.cb_approve_internal.select()
        self.cb_approve_internal.grid(row=5, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_hotkey = ctk.CTkCheckBox(sform, text=f"Enable global emergency kill hotkey ({self.config.get('hotkey_display', 'Ctrl+Alt+S')})", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("hotkey_enabled", True):
            self.cb_hotkey.select()
        self.cb_hotkey.grid(row=6, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_alert = ctk.CTkCheckBox(sform, text="Play alert sound when approval is needed", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("alert_sound", True):
            self.cb_alert.select()
        self.cb_alert.grid(row=7, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        try:
            from ..startup import is_startup_enabled
            startup_now = is_startup_enabled()
        except Exception:
            startup_now = bool(self.config.get("launch_at_startup", False))
        self.cb_startup = ctk.CTkCheckBox(sform, text="Start OpenHive automatically when I sign in to Windows (in the system tray)", text_color=TEXT, fg_color=ACCENT)
        if startup_now:
            self.cb_startup.select()
        self.cb_startup.grid(row=8, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_run_bg = ctk.CTkCheckBox(sform, text="Keep running in the system tray when I close the window (X hides, agents stay online)", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("run_in_background", True):
            self.cb_run_bg.select()
        self.cb_run_bg.grid(row=9, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_cursors = ctk.CTkCheckBox(sform, text="Show teammates' colored cursors + speech bubbles on the desktop", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("swarm_cursors_enabled", True):
            self.cb_cursors.select()
        self.cb_cursors.grid(row=10, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        ctk.CTkLabel(sform, text="Desktop AI cursors visible (0-80):", font=FONT, text_color=TEXT_MUTED).grid(row=11, column=0, sticky="w", padx=12, pady=(10, 6))
        cur_row = ctk.CTkFrame(sform, fg_color="transparent")
        cur_row.grid(row=11, column=1, sticky="ew", padx=12, pady=(10, 6))
        self.lbl_cursor_count = ctk.CTkLabel(cur_row, text=str(int(self.config.get("max_visible_cursors", 80))), font=("Segoe UI", 11, "bold"), text_color=TEXT, width=34)
        self.lbl_cursor_count.pack(side="left", padx=(0, 8))
        self.sl_cursor_count = ctk.CTkSlider(cur_row, from_=0, to=80, number_of_steps=80, command=self._on_cursor_count_change)
        try:
            self.sl_cursor_count.set(max(0, min(80, int(self.config.get("max_visible_cursors", 80)))))
        except Exception:
            self.sl_cursor_count.set(80)
        self.sl_cursor_count.pack(side="left", fill="x", expand=True)

        self.cb_idle_auto = ctk.CTkCheckBox(sform, text="Idle Auto-Work: teammates continue open Team Tasks while I'm away from the PC", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("idle_auto_work_enabled", True):
            self.cb_idle_auto.select()
        self.cb_idle_auto.grid(row=12, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.e_idle_sec = self._row_entry(sform, 13, "Idle Auto-Work after N seconds without input", str(self.config.get("idle_auto_work_delay_sec", 90)))

        self.cb_keep_awake = ctk.CTkCheckBox(sform, text="Keep the PC awake while OpenHive runs (the display may still turn off)", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("keep_awake_enabled", True):
            self.cb_keep_awake.select()
        self.cb_keep_awake.grid(row=14, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_free_time = ctk.CTkCheckBox(sform, text="Free-Time Mode: when nothing is assigned, teammates may do whatever they want on the PC", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("free_time_enabled", False):
            self.cb_free_time.select()
        self.cb_free_time.grid(row=15, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        self.cb_no_disturb = ctk.CTkCheckBox(sform, text="No-disturb background mode: avoid mouse/keyboard and window switching", text_color=TEXT, fg_color=ACCENT)
        if self.config.get("no_disturb_background_mode", False):
            self.cb_no_disturb.select()
        self.cb_no_disturb.grid(row=16, column=0, columnspan=2, sticky="w", padx=12, pady=6)

        from ..plan import PRO_LABEL, PRO_PRICE, TEST_LABEL, label_for_tier

        ctk.CTkLabel(sform, text="Plan (tier option):", font=FONT, text_color=TEXT_MUTED).grid(row=17, column=0, sticky="w", padx=12, pady=(10, 6))
        plan_row = ctk.CTkFrame(sform, fg_color="transparent")
        plan_row.grid(row=17, column=1, sticky="ew", padx=12, pady=(10, 6))
        self.om_plan = ctk.CTkOptionMenu(
            plan_row, values=[PRO_LABEL, TEST_LABEL], width=190, fg_color=BG_INPUT, button_color=ACCENT,
            command=self._on_plan_dropdown_change,
        )
        self.om_plan.set(label_for_tier(str(self.config.get("plan_tier", "pro"))))
        self.om_plan.pack(side="left")
        ctk.CTkLabel(
            plan_row,
            text=f"Pro {PRO_PRICE} unlocks all 5 abilities listed above. Stored on this PC.",
            font=("Segoe UI", 10), text_color=TEXT_MUTED, wraplength=320, justify="left",
        ).pack(side="left", padx=(10, 0))
        self._on_plan_dropdown_change(self.om_plan.get())

        ctk.CTkButton(sform, text="Save Swarm & Safety Settings", fg_color=ACCENT, hover_color=ACCENT_HOVER, height=36, command=self._save_swarm).grid(row=18, column=0, columnspan=2, pady=14, padx=12)

        ctk.CTkLabel(
            t_swarm,
            text="Safety layers always active:\n• Approval Inbox gates every non-internal tool action (per Approval Mode).\n• pyautogui corner failsafe: slamming mouse to top-left (0,0) halts input tools.\n• STOP SWARM button + Ctrl+Alt+S kills all spawned script processes immediately.\n• Deletes via file tools go to Windows Recycle Bin (recoverable).",
            text_color=TEXT_MUTED, justify="left", wraplength=740,
        ).pack(anchor="w", padx=14, pady=(4, 10))

    def _on_plan_dropdown_change(self, label: str) -> None:
        try:
            from ..plan import tier_from_label
            if tier_from_label(label) == "pro":
                self.cb_free_time.configure(state="normal")
            else:
                self.cb_free_time.deselect()
                self.cb_free_time.configure(state="disabled")
        except Exception:
            pass

    def _on_max_agents_change(self, value: float) -> None:
        try:
            self.lbl_max_agents.configure(text=str(max(1, min(64, int(round(float(value)))))))
        except Exception:
            pass

    def _on_cursor_count_change(self, value: float) -> None:
        try:
            self.lbl_cursor_count.configure(text=str(max(0, min(80, int(round(float(value)))))))
        except Exception:
            pass

    def _row_entry(self, parent, row: int, label: str, default: str) -> ctk.CTkEntry:
        ctk.CTkLabel(parent, text=label, text_color=TEXT).grid(row=row, column=0, sticky="w", padx=12, pady=6)
        e = ctk.CTkEntry(parent, fg_color=BG_INPUT, text_color=TEXT, border_color=BORDER)
        e.grid(row=row, column=1, sticky="ew", padx=12, pady=6)
        e.insert(0, default)
        return e

    def _load_hw_info(self) -> None:
        hw = self.app.get_npu_hw_info()
        txt = (
            f"Detected hardware: {hw.get('name') or 'Hexagon NPU'} | Status: {hw.get('status', 'OK')} | "
            f"Driver: {hw.get('driver_version', '')}"
            if hw.get("present") else "NPU hardware not detected via PnP query."
        )
        self.after(0, lambda: self.npu_hw_label.configure(text=txt))

    def _refresh_cached_models(self) -> None:
        models = self.geniex.list_cached_models()
        txt = "Cached GenieX models:\n" + ("\n".join(f"• {m['name']} ({m['size']}) [{m['precisions']}]" for m in models) if models else "(none cached yet)")
        self.after(0, lambda: self.cached_lbl.configure(text=txt))

    def _poll_npu_status(self) -> None:
        if not self.winfo_exists():
            return
        def check():
            url = self.e_geniex_url.get().strip()
            running = self.geniex.is_reachable(url, timeout=1.5)
            models = []
            if running:
                try:
                    import requests
                    r = requests.get(url.rstrip("/") + "/models", timeout=2)
                    models = [m.get("id", "") for m in r.json().get("data", [])]
                except Exception:
                    pass
            ev = self.geniex.npu_evidence() if running else {}
            txt = f"Server reachable at {url}: {'YES — running' if running else 'NO — stopped'}"
            if models:
                txt += "\nLoaded/available model: " + ", ".join(models)
            if ev.get("evidence"):
                txt += "\nNPU runtime evidence: " + ev["evidence"][-1][:140]
            self.after(0, lambda: self.npu_status_lbl.configure(text=txt, text_color=GREEN if running else TEXT_MUTED))
        threading.Thread(target=check, daemon=True).start()
        self.after(4000, self._poll_npu_status)

    def _save_npu(self) -> None:
        host = self.e_geniex_host.get().strip() or "127.0.0.1:18181"
        url = self.e_geniex_url.get().strip() or f"http://{host}/v1"
        model = self.e_geniex_model.get().strip()
        try:
            nctx = max(2048, int(self.e_geniex_nctx.get().strip()))
        except ValueError:
            nctx = 8192
        self.config.update({
            "provider": "geniex",
            "geniex_host": host,
            "geniex_url": url,
            "geniex_model": model,
            "geniex_compute": self.om_compute.get(),
            "geniex_nctx": nctx,
            "geniex_power_mode": self.e_power_mode.get().strip() or "sustained_high_performance",
            "geniex_think": bool(self.cb_think.get()),
        })
        self.swarm._client_cache.clear()
        self.app.refresh_backend_bar()
        self.npu_status_lbl.configure(text=f"Saved! Provider set to GenieX NPU ({model}) at {url}.", text_color=GREEN)

    def _start_geniex(self) -> None:
        self._save_npu()
        self.btn_start_npu.configure(state="disabled", text="Starting...")
        self.npu_status_lbl.configure(text="Starting GenieX server (loading model onto NPU may take 15-60s)...", text_color=CYAN)

        def run():
            ok, msg = self.geniex.start(
                host=self.config.get("geniex_host"),
                model=self.config.get("geniex_model"),
                compute=self.config.get("geniex_compute"),
                nctx=int(self.config.get("geniex_nctx", 6144)),
                power_mode=self.config.get("geniex_power_mode"),
                think=bool(self.config.get("geniex_think", False)),
                extra_args=str(self.config.get("geniex_extra_prompt_args", "")),
                load_mode=str(self.config.get("geniex_load_mode", "mmap")),
            )
            self.after(0, lambda: self.npu_status_lbl.configure(text=msg, text_color=GREEN if ok else "#FCA5A5"))
            self.after(0, lambda: self.btn_start_npu.configure(state="normal", text="▶ Start NPU Server"))
            self.after(0, self.app.refresh_backend_bar)
        threading.Thread(target=run, daemon=True).start()

    def _stop_geniex(self) -> None:
        threading.Thread(target=self.geniex.stop, daemon=True).start()
        self.npu_status_lbl.configure(text="GenieX server stopped.", text_color=TEXT_MUTED)
        self.app.after(1500, self.app.refresh_backend_bar)

    def _set_pull_spec(self, spec: str) -> None:
        self.e_pull_spec.delete(0, "end")
        self.e_pull_spec.insert(0, spec)

    def _pull_geniex(self) -> None:
        spec = self.e_pull_spec.get().strip()
        if not spec:
            return
        self.btn_pull_npu.configure(state="disabled", text="Downloading...")
        self._pull_cancel.clear()

        def prog(msg: str):
            short = msg[:110]
            self.after(0, lambda: self.pull_progress.configure(text="Downloading: " + short))

        def run():
            ok, msg = self.geniex.pull_model(spec, progress_cb=prog, cancel_event=self._pull_cancel)
            self.after(0, lambda: self.pull_progress.configure(text=("✔ " if ok else "✖ ") + msg, text_color=GREEN if ok else "#FCA5A5"))
            self.after(0, lambda: self.btn_pull_npu.configure(state="normal", text="Download / Pull"))
            self.after(0, self._refresh_cached_models)
            if ok:
                self.after(0, lambda: (self.e_geniex_model.delete(0, "end"), self.e_geniex_model.insert(0, spec)))
        threading.Thread(target=run, daemon=True).start()

    def _start_ollama(self) -> None:
        oc = OllamaClient(self.e_ollama_url.get().strip(), self.e_ollama_model.get().strip())
        self.ollama_status_lbl.configure(text="Starting Ollama server...", text_color=CYAN)
        def run():
            ok = oc.ensure_server()
            self.after(0, lambda: self.ollama_status_lbl.configure(text="Ollama server running." if ok else "Could not start Ollama. Is it installed?", text_color=GREEN if ok else "#FCA5A5"))
            self.after(0, self.app.refresh_backend_bar)
        threading.Thread(target=run, daemon=True).start()

    def _save_ollama(self) -> None:
        self.config.update({
            "provider": "ollama",
            "ollama_url": self.e_ollama_url.get().strip(),
            "ollama_model": self.e_ollama_model.get().strip(),
        })
        self.swarm._client_cache.clear()
        self.app.refresh_backend_bar()
        self.ollama_status_lbl.configure(text="Saved! Provider set to Ollama.", text_color=GREEN)

    def _pull_ollama(self) -> None:
        model = self.e_ollama_pull.get().strip()
        oc = OllamaClient(self.e_ollama_url.get().strip(), model)
        self.btn_pull_ollama.configure(state="disabled")

        def run():
            if not oc.ensure_server():
                self.after(0, lambda: self.ollama_status_lbl.configure(text="Ollama server could not start.", text_color="#FCA5A5"))
                self.after(0, lambda: self.btn_pull_ollama.configure(state="normal"))
                return
            ok, msg = oc.pull_model(model, progress_cb=lambda m: self.after(0, lambda mm=m: self.ollama_status_lbl.configure(text=mm)))
            self.after(0, lambda: self.ollama_status_lbl.configure(text=msg, text_color=GREEN if ok else "#FCA5A5"))
            self.after(0, lambda: self.btn_pull_ollama.configure(state="normal"))
            if ok:
                self.after(0, lambda: (self.e_ollama_model.delete(0, "end"), self.e_ollama_model.insert(0, model)))
        threading.Thread(target=run, daemon=True).start()

    def _save_swarm(self) -> None:
        def _int(val, lo, hi, fallback):
            try:
                return max(lo, min(hi, int(val)))
            except Exception:
                return fallback
        try:
            temp = max(0.0, min(1.5, float(self.e_temperature.get())))
        except Exception:
            temp = 0.15
        hk = bool(self.cb_hotkey.get())
        startup_on = bool(self.cb_startup.get())
        run_bg = bool(self.cb_run_bg.get())
        cursors_on = bool(self.cb_cursors.get())
        idle_auto = bool(self.cb_idle_auto.get())
        keep_awake = bool(self.cb_keep_awake.get())
        from ..plan import label_for_tier, tier_from_label

        plan_tier = tier_from_label(self.om_plan.get())
        asked_free_time = bool(self.cb_free_time.get())
        free_time = asked_free_time and plan_tier == "pro"
        no_disturb = bool(self.cb_no_disturb.get())
        try:
            max_cursors = max(0, min(80, int(float(self.sl_cursor_count.get()))))
        except Exception:
            max_cursors = 80
        try:
            max_agents = max(1, min(64, int(float(self.sl_max_agents.get()))))
        except Exception:
            max_agents = _int(self.e_max_agents.get(), 1, 64, 24) if self.e_max_agents is not None else 24
        self.config.update({
            "max_agents": max_agents,
            "max_steps_per_agent": _int(self.e_max_steps.get(), 0, 500, 0),
            "max_tokens": _int(self.e_max_tokens.get(), 0, 65536, 0),
            "temperature": temp,
            "tool_mode": self.om_tool_mode.get(),
            "approve_internal": bool(self.cb_approve_internal.get()),
            "hotkey_enabled": hk,
            "alert_sound": bool(self.cb_alert.get()),
            "run_in_background": run_bg,
            "run_in_background_when_closed": run_bg,
            "swarm_cursors_enabled": cursors_on,
            "show_desktop_cursors": cursors_on,
            "max_visible_cursors": max_cursors,
            "idle_auto_work_enabled": idle_auto,
            "idle_auto_work_delay_sec": _int(self.e_idle_sec.get(), 15, 7200, 90),
            "keep_awake_enabled": keep_awake,
            "launch_at_startup": startup_on,
            "start_with_windows": startup_on,
            "plan_tier": plan_tier,
            "free_time_enabled": free_time,
            "no_disturb_background_mode": no_disturb,
        })
        self.swarm.approvals.approve_internal = bool(self.cb_approve_internal.get())
        if hk:
            self.swarm.guard.start_hotkey(
                str(self.config.get("emergency_hotkey", "<ctrl>+<alt>+s")),
                on_toggle_window=lambda: self.swarm.bus.publish({"type": "hotkey_toggle_window"}),
            )
        else:
            self.swarm.guard.stop_hotkey()
        # Apply live settings
        try:
            self.swarm.cursor_hub.set_enabled(cursors_on)
            self.swarm.cursor_hub.set_max_visible(max_cursors)
        except Exception:
            pass
        try:
            import sys as _sys
            from ..startup import set_startup_enabled
            ok_su, su_msg = set_startup_enabled(startup_on, background=True)
            if not ok_su:
                self.app._toast_status(su_msg)
        except Exception:
            pass
        try:
            self.swarm.set_free_time(free_time)
        except Exception:
            pass
        try:
            if hasattr(self.app, "sw_no_disturb"):
                if no_disturb:
                    self.app.sw_no_disturb.select()
                else:
                    self.app.sw_no_disturb.deselect()
        except Exception:
            pass
        try:
            if hasattr(self.app, "sw_free_time"):
                if self.swarm.free_time_enabled:
                    self.app.sw_free_time.select()
                else:
                    self.app.sw_free_time.deselect()
        except Exception:
            pass
        try:
            if hasattr(self.app, "refresh_plan_badge"):
                self.app.refresh_plan_badge()
            if hasattr(self.app, "_refresh_plan_button"):
                self.app._refresh_plan_button()
        except Exception:
            pass
        if plan_tier != "pro" and asked_free_time:
            self.app._toast_status("Saved on Test (Free) — Free-Time Mode stays off until Pro ($15/month) is selected.")
        else:
            self.app._toast_status(f"Swarm & safety settings saved. Plan: {label_for_tier(plan_tier)}")


class ProPlanDialog(ctk.CTkToplevel):
    """One-click Pro ($15/month) vs Test (Free) tier switcher for the main window."""

    def __init__(self, master, app) -> None:
        super().__init__(master)
        from ..plan import PRO_CAPABILITY_DETAILS, PRO_INCLUDES, PRO_PRICE

        self.app = app
        self.config = app.config
        self.swarm = app.swarm

        self.title("OpenHive Pro — $15/month")
        self.geometry("660x600")
        self.minsize(600, 540)
        self.configure(fg_color=BG_DARK)
        self.transient(master)
        self.grab_set()

        head = ctk.CTkFrame(self, fg_color=BG_PANEL, corner_radius=12, border_width=1, border_color=BORDER)
        head.pack(fill="x", padx=14, pady=(14, 8))
        ctk.CTkLabel(
            head, text="OpenHive Pro", font=ctk.CTkFont(family=FONT_FAMILY, size=22, weight="bold"), text_color=AMBER,
        ).pack(side="left", padx=(14, 10), pady=12)
        ctk.CTkLabel(
            head, text=PRO_PRICE, font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"), text_color=GREEN,
        ).pack(side="left")

        self.lbl_status = ctk.CTkLabel(self, text="", font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"))
        self.lbl_status.pack(anchor="w", padx=18, pady=(2, 8))

        card = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=12, border_width=1, border_color=BORDER)
        card.pack(fill="both", expand=True, padx=14, pady=4)
        ctk.CTkLabel(
            card, text="Included in Pro ($15/month):", font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            text_color=TEXT, anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 6))
        icons = ["🎮", "🌐", "💻", "🕹", "🏗"]
        for icon, title in zip(icons, PRO_INCLUDES):
            row = ctk.CTkFrame(card, fg_color="transparent")
            row.pack(fill="x", padx=14, pady=4)
            ctk.CTkLabel(row, text=f"{icon}  {title}", font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"), text_color=CYAN, anchor="w").pack(anchor="w")
            ctk.CTkLabel(
                row, text=PRO_CAPABILITY_DETAILS.get(title, ""), font=ctk.CTkFont(family=FONT_FAMILY, size=11),
                text_color=TEXT_MUTED, wraplength=570, justify="left", anchor="w",
            ).pack(anchor="w", padx=(26, 0))

        ctk.CTkLabel(
            self,
            text=(
                "Open-source desktop build: switching plans unlocks the tier on this PC (card checkout is not connected).\n"
                "Kill switches (STOP SWARM, Ctrl+Alt+S, mouse corner failsafe) and No-disturb rules work on every plan."
            ),
            font=ctk.CTkFont(family=FONT_FAMILY, size=10), text_color=TEXT_MUTED, justify="left", anchor="w",
        ).pack(fill="x", padx=16, pady=(8, 4))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=14, pady=(6, 14))
        ctk.CTkButton(
            btns, text="Activate Pro ($15/month)", fg_color="#15803D", hover_color="#166534", height=38,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            command=lambda: self._choose("pro"),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btns, text="Switch to Test (Free)", fg_color=BG_INPUT, hover_color=BORDER, height=38,
            command=lambda: self._choose("test"),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Close", width=90, height=38, fg_color=BG_CARD, hover_color=BORDER, command=self.destroy).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._refresh()

    def _refresh(self) -> None:
        from ..plan import PRO_LABEL, TEST_LABEL, is_pro

        if is_pro(self.config):
            self.lbl_status.configure(text=f"Current plan: {PRO_LABEL} — ACTIVE (all 5 abilities unlocked)", text_color=GREEN)
        else:
            self.lbl_status.configure(text=f"Current plan: {TEST_LABEL} — Pro abilities locked", text_color=AMBER)

    def _choose(self, tier: str) -> None:
        self.app.set_plan_tier(tier)
        self._refresh()