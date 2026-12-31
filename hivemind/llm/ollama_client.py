"""Ollama HTTP client (runs on CPU on Snapdragon Windows; good fallback backend)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import requests

from .base import ContextLengthError, LLMResult, ToolCall, ToolsUnsupportedError

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def find_ollama_exe() -> Path | None:
    w = shutil.which("ollama")
    if w:
        return Path(w)
    p = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    if p.exists():
        return p
    return None


def _to_ollama_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            out.append({
                "role": "assistant",
                "content": m.get("content") or "",
                "tool_calls": [
                    {"function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in m["tool_calls"]
                ],
            })
        elif role == "tool":
            item = {"role": "tool", "content": str(m.get("content", ""))}
            if m.get("name"):
                item["name"] = m["name"]
            out.append(item)
        else:
            out.append({"role": role, "content": str(m.get("content", ""))})
    return out


class OllamaClient:
    def __init__(self, base_url: str = "http://127.0.0.1:11434", default_model: str = "qwen2.5:3b", num_ctx: int = 8192) -> None:
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.num_ctx = num_ctx
        self._server_proc: subprocess.Popen | None = None

    def is_running(self, timeout: float = 2.5) -> bool:
        try:
            r = requests.get(self.base_url + "/api/tags", timeout=timeout)
            return r.status_code == 200
        except Exception:
            return False

    def list_models(self) -> list[str]:
        try:
            r = requests.get(self.base_url + "/api/tags", timeout=5)
            if r.status_code == 200:
                return [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]
        except Exception:
            pass
        return []

    def ensure_server(self, timeout: int = 25) -> bool:
        if self.is_running():
            return True
        exe = find_ollama_exe()
        if not exe:
            return False
        env = os.environ.copy()
        env.setdefault("OLLAMA_HOST", "127.0.0.1:11434")
        try:
            self._server_proc = subprocess.Popen(
                [str(exe), "serve"],
                cwd=str(exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            )
        except Exception:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_running():
                return True
            time.sleep(0.8)
        return self.is_running()

    def pull_model(
        self,
        model: str,
        progress_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str]:
        try:
            with requests.post(
                self.base_url + "/api/pull",
                json={"name": model, "stream": True},
                stream=True,
                timeout=(10, 600),
            ) as r:
                if r.status_code != 200:
                    return False, f"Ollama pull failed ({r.status_code}): {r.text[:300]}"
                for line in r.iter_lines(decode_unicode=True):
                    if cancel_event and cancel_event.is_set():
                        return False, "Download cancelled."
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    status = obj.get("status", "")
                    comp, tot = obj.get("completed"), obj.get("total")
                    msg = status
                    if comp is not None and tot:
                        pct = 100.0 * comp / tot
                        msg = f"{status}: {pct:.1f}% ({comp / 1e6:.0f}/{tot / 1e6:.0f} MB)"
                    if progress_cb:
                        progress_cb(msg)
                    if status == "success":
                        return True, f"Ollama model '{model}' ready."
            return True, f"Ollama model '{model}' pull finished."
        except Exception as e:
            return False, f"Ollama pull error: {e}"

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str | None = None,
        temperature: float = 0.15,
        max_tokens: int = 0,
        tool_mode: str = "native",
        enable_thinking: bool = False,
        **_extra,
    ) -> LLMResult:
        mdl = model or self.default_model
        payload: dict = {
            "model": mdl,
            "messages": _to_ollama_messages(messages),
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_ctx": self.num_ctx,
                **({"num_predict": max_tokens} if int(max_tokens) > 0 else {}),
            },
        }
        ml = mdl.lower()
        if any(k in ml for k in ("qwen3", "deepseek", "gpt-oss", "thinking")):
            payload["think"] = False

        use_tools = tools and tool_mode == "native"
        if use_tools:
            payload["tools"] = tools

        start = time.time()
        try:
            r = requests.post(self.base_url + "/api/chat", json=payload, timeout=300)
        except requests.ConnectionError as e:
            raise RuntimeError(f"Cannot connect to Ollama at {self.base_url}. Is 'ollama serve' running? ({e})")
        except Exception as e:
            raise RuntimeError(f"Ollama request error: {e}")
        latency = time.time() - start

        if r.status_code >= 400:
            body = r.text[:500]
            if r.status_code == 400 and "tool" in body.lower() and ("support" in body.lower() or "not" in body.lower()) and use_tools:
                raise ToolsUnsupportedError(body)
            if "context" in body.lower() and ("length" in body.lower() or "exceed" in body.lower() or "window" in body.lower()):
                raise ContextLengthError(body)
            raise RuntimeError(f"Ollama HTTP {r.status_code}: {body}")

        data = r.json()
        msg = data.get("message", {})
        content = msg.get("content") or ""
        tcs: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            args = fn.get("arguments", {})
            if isinstance(args, str):
                from .json_tools import normalize_arguments
                args = normalize_arguments(args)
            tcs.append(ToolCall(id=tc.get("id") or f"call_{int(time.time() * 1000)}_{len(tcs)}", name=name, arguments=args))
        return LLMResult(content=content, tool_calls=tcs, latency=latency, raw=data)
