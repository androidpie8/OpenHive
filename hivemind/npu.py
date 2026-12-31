"""Qualcomm Hexagon NPU hardware detection, live utilization monitoring, and GenieX server management."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable

import requests

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def find_geniex_exe() -> Path | None:
    candidates = []
    which = shutil.which("geniex")
    if which:
        candidates.append(Path(which))
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    pf = Path(os.environ.get("ProgramFiles", "C:\\Program Files"))
    candidates += [
        local / "GenieX CLI" / "geniex.exe",
        local / "Programs" / "GenieX" / "geniex.exe",
        local / "Programs" / "GenieX CLI" / "geniex.exe",
        pf / "GenieX" / "geniex.exe",
        pf / "GenieX CLI" / "geniex.exe",
    ]
    for c in candidates:
        if c and c.exists():
            return c
    return None


def detect_npu_hardware() -> dict:
    """Return NPU hardware presence info from PnP (cached by caller)."""
    info = {"present": False, "name": "", "driver_version": "", "driver_date": "", "status": ""}
    cmd = (
        "Get-PnpDevice | Where-Object { $_.Class -eq 'ComputeAccelerator' -or $_.FriendlyName -match 'Hexagon.*NPU|NPU' } "
        "| Select-Object -First 1 FriendlyName, Status, InstanceId | ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0 and r.stdout.strip():
            obj = json.loads(r.stdout.strip())
            info["present"] = True
            info["name"] = obj.get("FriendlyName", "Qualcomm Hexagon NPU")
            info["status"] = obj.get("Status", "")
            inst = obj.get("InstanceId")
            if inst:
                dv = (
                    f"$d=Get-PnpDeviceProperty -InstanceId '{inst}' -KeyName 'DEVPKEY_Device_DriverVersion' "
                    "-ErrorAction SilentlyContinue; if ($d) { $d.Data }"
                )
                r2 = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", dv],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=10, creationflags=CREATE_NO_WINDOW,
                )
                info["driver_version"] = (r2.stdout or "").strip()
    except Exception:
        pass
    return info


class _FmtCounterValue(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class NpuMonitor:
    """Reads Windows PDH '\\GPU Engine(*)\\Utilization Percentage' scalar counters via ctypes.

    Groups utilization by adapter LUID, identifies the NPU adapter (pure compute adapter without
    a 3D engine, or learned during NPU inference load), and reports utilization percentage.
    """

    def __init__(self, saved_luid: str = "") -> None:
        self._saved_luid = saved_luid
        self._learned_luid = saved_luid
        self._lock = threading.Lock()
        self._q = wintypes.HANDLE()
        self._handles: list[tuple[str, str, wintypes.HANDLE]] = []  # (luid, engtype, handle)
        self._gpu_luid = ""  # adapter with 3D engine and highest display activity
        self._ok = False
        self._last_refresh = 0.0
        self._last_sample = {}
        self._init_pdh()

    def _init_pdh(self) -> None:
        try:
            pdh = ctypes.windll.pdh
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhOpenQueryW.restype = wintypes.DWORD
            pdh.PdhAddEnglishCounterW.argtypes = [
                wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.HANDLE)
            ]
            pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
            pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
            pdh.PdhCollectQueryData.restype = wintypes.DWORD
            pdh.PdhExpandWildCardPathW.argtypes = [
                wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD
            ]
            pdh.PdhExpandWildCardPathW.restype = wintypes.DWORD
            pdh.PdhGetFormattedCounterValue.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p
            ]
            pdh.PdhGetFormattedCounterValue.restype = wintypes.DWORD
            pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
            self._pdh = pdh

            sz = wintypes.DWORD(0)
            pdh.PdhExpandWildCardPathW(None, r"\GPU Engine(*)\Utilization Percentage", None, ctypes.byref(sz), 0)
            if sz.value == 0:
                return
            buf = ctypes.create_unicode_buffer(sz.value + 1)
            rc = pdh.PdhExpandWildCardPathW(
                None, r"\GPU Engine(*)\Utilization Percentage", buf, ctypes.byref(sz), 0
            )
            if rc != 0:
                return
            paths = [p for p in buf[: sz.value].split("\x00") if p]
            if pdh.PdhOpenQueryW(None, None, ctypes.byref(self._q)) != 0:
                return
            for p in paths:
                start = p.find("(")
                end = p.rfind(")")
                if start < 0 or end < 0:
                    continue
                inner = p[start + 1 : end]
                h = wintypes.HANDLE()
                if pdh.PdhAddEnglishCounterW(self._q, p, None, ctypes.byref(h)) != 0:
                    continue
                parts = inner.split("_")
                luid = ""
                eng = "engtype_Unknown"
                for i, tok in enumerate(parts):
                    if tok == "luid" and i + 2 < len(parts):
                        luid = parts[i + 1] + "_" + parts[i + 2]
                    elif tok == "engtype" and i + 1 < len(parts):
                        eng = "engtype_" + parts[i + 1]
                if luid:
                    self._handles.append((luid, eng, h))
            # Prime counters
            pdh.PdhCollectQueryData(self._q)
            self._ok = bool(self._handles)
        except Exception:
            self._ok = False

    def _refresh_paths(self) -> None:
        try:
            self.close()
            self._handles = []
            self._init_pdh()
        except Exception:
            pass

    def sample(self, npu_busy_hint: bool = False) -> dict:
        """Return {'util': float 0-100, 'gpu_util': float, 'luid': str, 'learned': bool, 'available': bool}."""
        with self._lock:
            if not self._ok:
                return {"util": 0.0, "gpu_util": 0.0, "luid": "", "learned": False, "available": False}
            now = time.time()
            if now - self._last_refresh > 30.0:
                self._last_refresh = now
                # New processes create new pid_* instances; refresh periodically
                self._refresh_paths()
                if not self._ok:
                    return {"util": 0.0, "gpu_util": 0.0, "luid": "", "learned": False, "available": False}

            self._pdh.PdhCollectQueryData(self._q)
            per_luid: dict[str, float] = {}
            luid_engs: dict[str, set[str]] = {}
            fv = _FmtCounterValue()
            for luid, eng, h in self._handles:
                fv = _FmtCounterValue()
                if self._pdh.PdhGetFormattedCounterValue(h, 0x200, None, ctypes.byref(fv)) == 0:
                    per_luid[luid] = per_luid.get(luid, 0.0) + max(0.0, fv.doubleValue)
                    luid_engs.setdefault(luid, set()).add(eng)

            # Identify 3D/display GPU LUID (has 3D engine and highest overall baseline, or saved)
            gpu_luids = [l for l, es in luid_engs.items() if "engtype_3D" in es]
            if gpu_luids:
                # The adapter with '3D' and highest util or smallest hex LUID tends to be physical display GPU;
                # filter out pure process-3D transient LUIDs by picking the one with video engines or max activity
                self._gpu_luid = max(gpu_luids, key=lambda l: per_luid.get(l, 0.0))

            npu_luid = self._learned_luid
            learned_now = False
            if not npu_luid:
                # Candidate: LUID without 3D engine (pure compute accelerator)
                candidates = [
                    l for l, es in luid_engs.items()
                    if "engtype_3D" not in es and l != self._gpu_luid
                ]
                if npu_busy_hint and candidates:
                    npu_luid = max(candidates, key=lambda l: per_luid.get(l, 0.0))
                    if per_luid.get(npu_luid, 0.0) > 5.0:
                        self._learned_luid = npu_luid
                        learned_now = True
                elif candidates:
                    npu_luid = max(candidates, key=lambda l: per_luid.get(l, 0.0))

            util = per_luid.get(npu_luid, 0.0) if npu_luid else 0.0
            util = max(0.0, min(100.0, util))
            gpu_util = max(0.0, min(100.0, per_luid.get(self._gpu_luid, 0.0)))
            self._last_sample = {
                "util": round(util, 1),
                "gpu_util": round(gpu_util, 1),
                "luid": npu_luid,
                "learned": bool(self._learned_luid) and not learned_now,
                "available": True,
            }
            return self._last_sample

    def close(self) -> None:
        try:
            if self._q and getattr(self, "_pdh", None):
                self._pdh.PdhCloseQuery(self._q)
        except Exception:
            pass
        self._q = wintypes.HANDLE()
        self._ok = False


class GenieXServer:
    """Manages a local `geniex serve` process (OpenAI-compatible server on Hexagon NPU/GPU/CPU)."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.log_dir / "geniex_server.log"
        self.process: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._started_config: dict = {}

    def is_reachable(self, base_url: str, timeout: float = 2.0) -> bool:
        try:
            r = requests.get(base_url.rstrip("/") + "/models", timeout=timeout)
            return r.status_code == 200
        except Exception:
            return False

    def start(
        self,
        host: str = "127.0.0.1:18181",
        model: str = "",
        compute: str = "npu",
        nctx: int = 8192,
        power_mode: str = "sustained_high_performance",
        think: bool = False,
        extra_args: str = "",
        load_mode: str = "",
    ) -> tuple[bool, str]:
        exe = find_geniex_exe()
        if not exe:
            return False, "GenieX CLI not found. Install it from https://github.com/qualcomm/GenieX/releases"
        with self._lock:
            if self.process and self.process.poll() is None:
                # Already started by us; if reachable, report running
                base_url = f"http://{host}/v1"
                if self.is_reachable(base_url):
                    return True, f"GenieX server already running at {base_url}"
                # Zombie process; kill and restart
                self._kill_proc()

            base_url = f"http://{host}/v1"
            if self.is_reachable(base_url):
                return True, f"Connected to existing GenieX server at {base_url}"

            args = [
                str(exe),
                "serve",
                "--host", host,
                "--compute", compute,
                "--nctx", str(int(nctx)),
                "--power-mode", power_mode,
                "--keepalive", "3600",
                "--metrics",
                "--skip-update",
                "--log", "info",
            ]
            if model:
                args += ["--model", model]
            if not think:
                args.append("--think=false")
            # --load-mode mmap is llama_cpp (GGUF) only; keeps weights file-backed in RAM-constrained PCs
            is_gguf = "gguf" in model.lower() or any(
                m.get("name") == model and str(m.get("precisions", "")).upper().startswith("Q")
                for m in self.list_cached_models()
            )
            if load_mode and is_gguf:
                args += ["--load-mode", load_mode]
            # Keep mmap weights in the mapped file without a CPU repack copy (saves RAM on 8 GB PCs, full NPU speed)
            if is_gguf and (not load_mode or load_mode.startswith("mmap")) and "repack" not in extra_args.lower():
                args += ["--no-repack"]
            if extra_args.strip():
                args += extra_args.split()

            # Clean log file for this launch so evidence checks only inspect current run
            env = os.environ.copy()
            env.pop("SSLKEYLOGFILE", None)
            # Put GenieX directory on PATH so plugin DLLs resolve reliably
            env["PATH"] = str(exe.parent) + os.pathsep + env.get("PATH", "")

            try:
                f = open(self.log_path, "w", encoding="utf-8", errors="replace")
                self.process = subprocess.Popen(
                    args,
                    cwd=str(exe.parent),
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
                )
            except Exception as e:
                return False, f"Failed to launch GenieX server: {e}"

            self._started_config = {"model": model, "compute": compute, "host": host, "nctx": nctx}

            # Wait up to 75s for server readiness (model load on NPU can take 10-45s first time)
            deadline = time.time() + 75
            while time.time() < deadline:
                if self.process.poll() is not None:
                    tail = self.read_log_tail(30)
                    return False, f"GenieX server exited early (code {self.process.returncode}).\n{tail}"
                if self.is_reachable(base_url, timeout=2.0):
                    return True, f"GenieX NPU server ready at {base_url} ({compute.upper()})"
                time.sleep(1.0)
            tail = self.read_log_tail(30)
            return False, f"GenieX server did not become ready within 75s.\n{tail}"

    def stop(self) -> None:
        with self._lock:
            self._kill_proc()

    def _kill_proc(self) -> None:
        p = self.process
        self.process = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                        capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW,
                    )
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass

    def read_metrics(self, host: str = "") -> dict:
        """Read Prometheus /metrics + server log to measure live NPU token throughput and activity.

        Hexagon HTP executes via CDSP FastRPC (not Windows DXGKRNL GPU queues), so PDH 'GPU Engine'
        utilization counters read 0% during NPU inference. Token counters + decode_tok_s from
        geniex are authoritative signals that inference is happening on HTP0.
        """
        out = {
            "available": False, "tokens_total": 0.0, "prompt_tokens_total": 0.0,
            "tps": 0.0, "decode_tps": 0.0, "prompt_tps": 0.0, "active": False,
        }
        h = host or str((self._started_config or {}).get("host", "127.0.0.1:18181"))
        now = time.time()
        try:
            r = requests.get(f"http://{h}/metrics", timeout=1.5)
            if r.status_code != 200:
                return out
            t_tok = 0.0
            p_tok = 0.0
            for line in r.text.splitlines():
                if line.startswith("#") or " " not in line:
                    continue
                k, _, v = line.rpartition(" ")
                kl = k.lower()
                try:
                    val = float(v)
                except ValueError:
                    continue
                if "tokens_predicted_total" in kl:
                    t_tok += val
                elif "prompt_tokens_total" in kl:
                    p_tok += val
            prev_t, prev_p, prev_time, last_act = getattr(self, "_prev_tok", (0.0, 0.0, 0.0, 0.0))
            if t_tok > prev_t or p_tok > prev_p:
                last_act = now
            window_tps = 0.0
            if prev_time > 0 and now - prev_time > 0.1 and t_tok >= prev_t:
                window_tps = (t_tok - prev_t) / (now - prev_time)
            self._prev_tok = (t_tok, p_tok, now, last_act)
            active = (now - last_act) < 4.0 and (t_tok > 0 or p_tok > 0)
            out.update({
                "available": True, "tokens_total": t_tok, "prompt_tokens_total": p_tok,
                "tps": round(window_tps, 1), "active": bool(active),
            })
        except Exception:
            pass

        # Parse most recent decode_tok_s / prompt_tok_s from Generation complete log lines
        try:
            tail = self.read_log_tail(40)
            decs = re.findall(r"decode_tok_s=([\d.]+)", tail)
            prts = re.findall(r"prompt_tok_s=([\d.]+)", tail)
            if decs:
                out["decode_tps"] = round(float(decs[-1]), 1)
            if prts:
                out["prompt_tps"] = round(float(prts[-1]), 1)
        except Exception:
            pass
        return out

    def read_log_tail(self, max_lines: int = 40) -> str:
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max_lines:])
        except Exception:
            return ""

    def npu_evidence(self) -> dict:
        """Inspect server log for Hexagon/HTP/QNN NPU execution evidence."""
        tail = self.read_log_tail(600)
        evidence_lines = []
        # Match concrete Hexagon backend/device markers, not request parameter echoes like Compute:npu
        patterns = [
            r"ggml-hexagon", r"libggml-htp", r"libqnnhtp", r"QnnHtp", r"Found device:\s*HTP",
            r"Using \d+ device\(s\):\s*HTP", r"Device 'HTP", r"\[HTP", r"hexagon_backend",
        ]
        combined = re.compile("|".join(patterns), re.IGNORECASE)
        for line in tail.splitlines():
            if "ChatCompletions param=" in line or "ERROR" in line.upper():
                continue
            if combined.search(line):
                # Trim long log lines for clean UI display
                s = line.strip()
                evidence_lines.append(s[:220] + ("..." if len(s) > 220 else ""))
        has_htp = bool(
            re.search(r"ggml-hexagon|libggml-htp|QnnHtp|Found device:\s*HTP|Using \d+ device\(s\):\s*HTP", tail, re.IGNORECASE)
        )
        # De-duplicate while keeping order
        seen = set()
        uniq = []
        for s in evidence_lines:
            key = s.split(" ", 2)[-1][:120]
            if key not in seen:
                seen.add(key)
                uniq.append(s)
        return {
            "htp_loaded": has_htp,
            "evidence": uniq[-4:],
        }

    def list_cached_models(self) -> list[dict]:
        exe = find_geniex_exe()
        if not exe:
            return []
        try:
            r = subprocess.run(
                [str(exe), "list", "--skip-update"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, cwd=str(exe.parent), creationflags=CREATE_NO_WINDOW,
            )
            out = r.stdout or ""
            models = []
            for line in out.splitlines():
                # Table rows look like: │ name │ size │ precisions │
                parts = [p.strip() for p in line.split("│")]
                if len(parts) >= 4 and parts[1] and parts[1] != "NAME":
                    models.append({"name": parts[1], "size": parts[2], "precisions": parts[3]})
            return models
        except Exception:
            return []

    def pull_model(
        self,
        model_spec: str,
        model_hub: str = "",
        progress_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str]:
        exe = find_geniex_exe()
        if not exe:
            return False, "GenieX CLI not found."
        args = [str(exe), "pull", model_spec, "--skip-update"]
        hub = model_hub.strip().lower()
        if not hub:
            prec = model_spec.split(":")[-1].upper() if ":" in model_spec else ""
            if model_spec.startswith("qualcomm/") or prec.startswith("W"):
                hub = "aihub"
            else:
                hub = "hf"
        if hub in ("aihub", "hf", "modelscope", "docker", "localfs"):
            args += ["--model-hub", hub]
        if hub in ("hf", "modelscope") and "gguf" in model_spec.lower():
            args += ["--model-type", "llm"]
        env = os.environ.copy()
        env.pop("SSLKEYLOGFILE", None)
        env["PATH"] = str(exe.parent) + os.pathsep + env.get("PATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        try:
            proc = subprocess.Popen(
                args,
                cwd=str(exe.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as e:
            return False, f"Failed to run geniex pull: {e}"

        last_line = ""
        assert proc.stdout is not None
        # Read chunks (geniex uses \r progress bars as well as \n)
        buf = ""
        while True:
            if cancel_event and cancel_event.is_set():
                try:
                    proc.kill()
                except Exception:
                    pass
                return False, "Download cancelled."
            chunk = proc.stdout.read(1)
            if not chunk:
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
                continue
            if chunk in ("\r", "\n"):
                line = buf.strip()
                buf = ""
                if line:
                    last_line = line
                    if progress_cb:
                        progress_cb(line)
            else:
                buf += chunk
                if len(buf) > 400:
                    if progress_cb:
                        progress_cb(buf[-200:])
                    buf = ""
        rc = proc.wait()
        if rc != 0:
            tail = self.read_log_tail(5)
            msg = last_line or "Unknown pull error"
            return False, f"Model pull failed (exit {rc}): {msg}"
        return True, f"Model '{model_spec}' downloaded and cached."
