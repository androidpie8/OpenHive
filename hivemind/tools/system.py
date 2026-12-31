"""System & script execution tools (kill-switch-aware, deadlock-free output capture)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

from .registry import AgentContext, Tool, props_schema

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _run_script_process(
    argv: list[str],
    timeout: int,
    cwd: str | None = None,
    _context: AgentContext | None = None,
) -> str:
    try:
        timeout = int(timeout)
    except Exception:
        timeout = 120
    # timeout <= 0 means unlimited (still instantly killable by STOP SWARM / kill switch);
    # large positive timeouts are allowed up to 1 hour.
    if timeout > 0:
        timeout = min(timeout, 3600)
    guard = _context.guard if _context is not None else None
    out_f = tempfile.NamedTemporaryFile(mode="w+b", delete=False, suffix=".out")
    err_f = tempfile.NamedTemporaryFile(mode="w+b", delete=False, suffix=".err")
    out_path, err_path = out_f.name, err_f.name
    proc = None
    timed_out = False
    killed = False
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdout=out_f,
            stderr=err_f,
            stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        if guard is not None:
            guard.register_child(proc)
        start = time.time()
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if guard is not None and guard.kill_event.is_set():
                killed = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            if timeout > 0 and time.time() - start > timeout:
                timed_out = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            time.sleep(0.15)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    except Exception as e:
        out_f.close()
        err_f.close()
        Path(out_path).unlink(missing_ok=True)
        Path(err_path).unlink(missing_ok=True)
        return f"Failed to start process: {e}"
    finally:
        out_f.close()
        err_f.close()
        if guard is not None and proc is not None:
            guard.unregister_child(proc)

    try:
        out = Path(out_path).read_bytes().decode("utf-8", errors="replace").strip()
        err = Path(err_path).read_bytes().decode("utf-8", errors="replace").strip()
    finally:
        Path(out_path).unlink(missing_ok=True)
        Path(err_path).unlink(missing_ok=True)

    max_each = 5000
    if len(out) > max_each:
        out = out[:max_each] + f"\n...[stdout truncated, total {len(out)} chars]..."
    if len(err) > 2000:
        err = err[:2000] + "\n...[stderr truncated]..."

    status = f"Exit code: {proc.returncode if proc else 'unknown'}"
    if timed_out:
        status = f"TIMED OUT after {timeout}s (process killed)"
    if killed:
        status = "ABORTED by emergency STOP kill switch (process killed)"
    parts = [status]
    if out:
        parts.append(f"STDOUT:\n{out}")
    if err:
        parts.append(f"STDERR:\n{err}")
    if not out and not err:
        parts.append("(no output)")
    return "\n".join(parts)


def build_system_tools() -> list[Tool]:
    tools = []

    def run_powershell(command: str, timeout: int = 30, _context: AgentContext | None = None) -> str:
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
        return _run_script_process(argv, timeout, _context=_context)

    tools.append(Tool(
        name="run_powershell",
        description=(
            "Run a Windows PowerShell command and return stdout/stderr and exit code. "
            "Useful for file operations, system queries, launching processes, and automation. "
            "The user must approve each command before it runs."
        ),
        parameters=props_schema({
            "command": {"type": "string", "description": "PowerShell command to execute"},
            "timeout": {"type": "integer", "description": "Max seconds to wait (default 30, max 3600; 0 = no limit)", "default": 30},
        }, ["command"]),
        risk="exec", category="system", func=run_powershell,
    ))

    def run_python(code: str, timeout: int = 30, _context: AgentContext | None = None) -> str:
        tmp_dir = Path.home() / ".hivemind" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        script = tmp_dir / f"script_{int(time.time() * 1000)}.py"
        script.write_text(code, encoding="utf-8")
        try:
            return _run_script_process([sys.executable, "-u", str(script)], timeout, _context=_context)
        finally:
            script.unlink(missing_ok=True)

    tools.append(Tool(
        name="run_python",
        description="Execute Python code using the local Python interpreter and return stdout/stderr.",
        parameters=props_schema({
            "code": {"type": "string"},
            "timeout": {"type": "integer", "default": 30},
        }, ["code"]),
        risk="exec", category="system", func=run_python,
    ))

    def system_info() -> str:
        mem = psutil.virtual_memory()
        cpu_pct = psutil.cpu_percent(interval=0.25)
        lines = [
            f"CPU: {cpu_pct}% used across {psutil.cpu_count(logical=True)} logical cores",
            f"RAM: {_gb(mem.used)} / {_gb(mem.total)} GB used ({mem.percent}%)",
        ]
        for part in psutil.disk_partitions():
            try:
                u = psutil.disk_usage(part.mountpoint)
                lines.append(f"Disk {part.device} ({part.fstype}): {_gb(u.used)} / {_gb(u.total)} GB used ({u.percent}%), {_gb(u.free)} GB free")
            except Exception:
                pass
        try:
            batt = psutil.sensors_battery()
            if batt:
                lines.append(f"Battery: {batt.percent:.0f}% {'(plugged in)' if batt.power_plugged else '(on battery)'}")
        except Exception:
            pass
        up_sec = int(time.time() - psutil.boot_time())
        lines.append(f"System uptime: {up_sec // 3600}h {(up_sec % 3600) // 60}m")
        return "\n".join(lines)

    tools.append(Tool(
        name="system_info",
        description="Get current CPU, RAM, disk, battery, and uptime statistics of this PC.",
        parameters=props_schema({}),
        risk="read", category="system", func=system_info,
    ))

    def list_processes(sort_by: str = "memory", limit: int = 25) -> str:
        lim = max(1, min(int(limit), 100))
        procs = []
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                p.cpu_percent(None)
                procs.append(p)
            except Exception:
                pass
        time.sleep(0.25)
        rows = []
        for p in procs:
            try:
                info = p.info
                mem_mb = (info["memory_info"].rss / (1024 * 1024)) if info["memory_info"] else 0
                cpu = p.cpu_percent(None)
                rows.append((info["pid"], info["name"] or "?", mem_mb, cpu))
            except Exception:
                pass
        by_cpu = str(sort_by).lower().startswith("cpu")
        rows.sort(key=lambda r: -r[3] if by_cpu else -r[2])
        lines = [f"Top {min(lim, len(rows))} processes by {'CPU' if by_cpu else 'memory'}:"]
        for pid, name, mem, cpu in rows[:lim]:
            lines.append(f"PID {pid:<6} {name:<32} RAM={mem:.0f} MB  CPU={cpu:.1f}%")
        return "\n".join(lines)

    tools.append(Tool(
        name="list_processes",
        description="List top running processes with PID, memory usage, and CPU usage.",
        parameters=props_schema({
            "sort_by": {"type": "string", "description": "'memory' or 'cpu'", "default": "memory"},
            "limit": {"type": "integer", "default": 25},
        }),
        risk="read", category="system", func=list_processes,
    ))

    return tools


def _gb(n: float) -> str:
    return f"{n / (1024 ** 3):.1f}"
