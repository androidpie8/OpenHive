# OpenHive Pro — AI Agent Swarm Command Center

This repository is the **OpenHive Pro-tier build**, which includes the switchable **Pro Mode ($15/month)** plan tier alongside the free **Test (Free)** tier.

## Pro Mode — $15/month

**Pro ($15/month)** unlocks all five Pro abilities:

| Included in Pro | What it unlocks |
|---|---|
| **Free-Time Mode** | Idle teammates pursue their own interests, explore, and create on their own when nothing is assigned (Team Chat → **Free-Time Mode** switch, or Settings). |
| **Website access** | `web_search`, `fetch_page`, and `open_url` — web search, reading pages, and opening sites in your browser. |
| **Coding-Abilities** | `run_python` and `run_powershell` — writing and executing Python code and PowerShell automation. |
| **Gaming-Abilities** | Desktop control for playing/interacting with apps & games: open/focus windows, mouse movement & clicks, keyboard keys & typing, scrolling, screenshots, OCR text clicking, and virtual desktops. |
| **Building abilities** | `write_file`, `append_file`, `create_folder`, `move_file`, `copy_file`, and `delete_to_recycle` — creating and modifying real files and projects. |

### Switching plans (tier option)

- **Pro ($15/month) is active by default** in this Pro build (`plan_tier: "pro"` in `config.py`).
- To switch plans on this PC, either:
  1. Click the **Plan button** on the right of the **Team Chat** bar (`★ Pro Mode ACTIVE ($15/mo)` / `Upgrade · Pro $15/mo`) to open the **OpenHive Pro — $15/month** dialog, or
  2. Open **Settings → Swarm & Safety → Plan (tier option)** and pick **`Pro ($15/month)`** or **`Test (Free)`**, then click **Save Swarm & Safety Settings**.
- On **Test (Free)**:
  - File reading, directory listing, team chat, blackboard, Team Tasks, and swarm coordination stay available.
  - The five Pro abilities above are blocked at tool execution and for Free-Time Mode; agents get a clear message telling you how to switch to Pro.
  - Switching back to **Pro ($15/month)** immediately unlocks all five again.
- **Billing note:** this open-source desktop build stores the chosen plan locally on the PC (`plan_tier` in `~/.hivemind/config.json`). **Card checkout is not connected** — `$15/month` is the listed Pro tier price, and choosing Pro in the dialog or Settings is the unlock for now.
- **Safety is identical on every plan:** STOP SWARM, global `Ctrl+Alt+S`, the `(0,0)` PyAutoGUI corner failsafe, approval policies, and No-disturb background mode always work.

---

A native Windows 11 desktop application (dark CustomTkinter GUI) that runs a **Commander** plus parallel **persistent specialist AI agents** controlling your PC — files, apps & windows, browser & web research, and scripts/automation — with local inference on your laptop's **Qualcomm Hexagon NPU**.

Built and tuned specifically for **ASUS Vivobook 16 (Snapdragon X X126100 ARM64, Hexagon HTP v73, 8 GB RAM)**.

---

## Quick Start

Double-click **`OpenHive.bat`** (or legacy `HiveMind.bat` for compatibility) on your desktop / in this folder.

Or from PowerShell:
```powershell
python run_hivemind.py
```
*(Use `python` — Python 3.13 ARM64 where all packages are installed — not `py`.)*

### First run in 30 seconds

1. **NPU Backend (default, selected automatically):**
   - Model: **`unsloth/Qwen3-1.7B-GGUF:Q4_0`** (downloaded & verified on your Hexagon NPU).
   - Click **`▶ Start NPU Server`** in the top bar.
   - GenieX starts at `http://127.0.0.1:18181/v1` (OpenAI-compatible), loading `HTP0` (Hexagon NPU) via `llama_cpp` with `mmap` weights, 6144-token context, and `--think=false`.
   - Model load on first inference takes ~3–5s; afterwards prompt processing runs at **~800–2,000 tok/s** and decoding at **~40+ tok/s** on the NPU.
2. **Try a mission** (safety policy defaults to **Autopilot**):
   - Click a preset button like **Summarize Downloads**, **Notepad GUI Test**, **Web Research Note**, or **PC Health Report**, or type your own mission and press **Launch Mission** (`Ctrl+Enter`).
   - Depending on the Safety Policy, actions appear as cards in the **Approval Inbox** (right panel) — review, **Edit** arguments, **Approve**, **Deny** (with optional feedback to the agent), or use **Approve All / Deny All**.
   - Switch **Safety Policy** dropdown to:
     - **Approve Everything**: every file, window, web and script action asks you first.
     - **Balanced (reads auto)**: read-only actions run automatically; writes, clicks, and scripts still ask you.
     - **Autopilot** (default): all actions run automatically (kill switches remain active).
3. **Instant No-Model Demo:** click **`🧪 Try Demo Swarm`** to switch to built-in Demo Mode — a simulated LLM drives your real PC tools so you can see swarm spawning, approvals, topology, and blackboard in action without starting any model server.

---

## Emergency Kill Switches

- **STOP SWARM button** (big red button, top-right of safety strip)
- **Global hotkey `Ctrl+Alt+S`** — works even when OpenHive is not focused
- **Slam mouse to top-left corner `(0,0)`** — PyAutoGUI failsafe escalates to full emergency stop

Triggering any kill switch immediately sets a latch that:
- stops all agent loops,
- denies all pending approval requests and cancels future ones,
- terminates child script processes spawned by agents.

After an emergency stop, click **✔ Re-arm Safety** to resume.

---

## Architecture

```
OpenHive
├── run_hivemind.py / OpenHive.bat    Launchers (clear SSLKEYLOGFILE, DPI awareness)
├── hivemind/
│   ├── npu.py                        Hexagon NPU hardware detection, GenieX server manager, /metrics + HTP tok/s telemetry
│   ├── config.py                     Persistent settings (~/.hivemind/config.json, includes plan_tier)
│   ├── plan.py                       Pro ($15/month) vs Test (Free) tier definitions and tool/Free-Time gating
│   ├── llm/                          OpenAI-compatible client (GenieX/custom), Ollama client, JSON-tool fallback, Mock clients
│   ├── safety/                       Approval queue (everything/balanced/autopilot) + SafetyGuard (hotkey, failsafe, child kill)
│   ├── tools/                        Sandboxed-to-role tools: files (Recycle Bin deletes), desktop (pywinauto/pyautogui/WinRT OCR), web, system
│   ├── swarm/                        EventBus, Blackboard, role definitions, Agent loop, SwarmManager orchestrator
│   └── ui/                           CustomTkinter Mission Control: topology canvas, agent cards, approval inbox, live desktop preview
└── tests/test_core.py                34 unit tests (approvals, kill switch, JSON tools, swarm, file safety, failsafe, Pro tier)
```

### Specialist Roles
| Role | Badge | Tools focus |
|---|---|---|
| **Commander** | `CMD` | Decomposes mission, spawns specialists in parallel, coordinates via inbox & blackboard, calls `finish_mission` |
| **File Scout** | `FILE` | List/read/search/write/append/move/copy/create folders, delete **to Recycle Bin only**, PDF text reading |
| **Window Pilot** | `WIN` | List/focus/open/close/min/max windows, UIAutomation element inspection & clicking, OCR `click_text`, typing, hotkeys, screenshots |
| **Web Scout** | `WEB` | Web search, fetch page text, open URL in browser, read/write summary notes in workspace |
| **Script Runner** | `SYS` | Sandboxed-by-approval PowerShell & Python execution (child processes tracked by kill switch), process & system info |
| **Generalist** | `GEN` | Curated cross-domain mix for multi-domain direct tasks |

Friendly folder aliases work everywhere: `workspace` → `C:\Users\apie2\HiveMind-Workspace`, `Downloads`, `Desktop`, `Documents`, `Pictures`.

### Other Inference Backends Supported
- **Ollama (CPU fallback)** — select `Ollama (CPU)` in the backend dropdown. Click `▶ Start Ollama`. Pull a model in Settings (e.g. `qwen2.5:1.5b` or `qwen2.5:3b`). Ollama runs on Snapdragon CPU cores, not the NPU.
- **OpenAI Compatible** — point Settings at any OpenAI `/v1` server (LM Studio, Foundry Local, vLLM, etc.). Includes automatic retry without Qwen-specific `chat_template_kwargs` for strict servers, plus automatic JSON-tool-prompt fallback if native `tools` are rejected.

### Model Notes for 8 GB RAM + Hexagon NPU
- **`Q4_0` quantization is strongly preferred** over `Q4_K_M` on Hexagon (`Q4_K_M` partially falls back to CPU).
- `--load-mode mmap` keeps model weights file-backed so the OS can page them, keeping private RAM use low on an 8 GB laptop.
- The broken/untested QAIRT `qualcomm/Qwen3-4B-Instruct-2507` (W4A16 `.bin` shards) was replaced as default after it failed `QnnContext_createFromBinary` (FastRPC `map result: 8003` shared-buffer mapping error). You can still try other QAIRT bundles from Settings → NPU Model Downloads.
- An additional larger model (`unsloth/Qwen3-4B-Instruct-2507-GGUF:Q4_0`) can be pulled in **Settings → Download NPU Model** for higher reasoning quality (uses more RAM; keep other apps closed when using it).

---

## Logs, Config & Transcripts
- Config: `C:\Users\apie2\.hivemind\config.json`
- Server & swarm logs: `C:\Users\apie2\.hivemind\logs\` (`geniex_server.log`, timestamped transcripts)
- Screenshots taken by agents: `C:\Users\apie2\.hivemind\screenshots\`
- Workspace folder for agent-created files: `C:\Users\apie2\HiveMind-Workspace`

## Running Tests
```powershell
python -m unittest discover -s tests -v
```


## License

BSD 3-Clause. See `LICENSE`.
