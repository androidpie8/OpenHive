"""OpenAI-compatible HTTP client for GenieX (Hexagon NPU), Foundry Local, or any OpenAI-style server."""

from __future__ import annotations

import time

import requests

from .base import ContextLengthError, LLMResult, ToolCall, ToolsUnsupportedError
from .json_tools import normalize_arguments, to_openai_history_messages


class OpenAICompatibleClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "local",
        default_model: str = "",
        timeout: int = 300,
        label: str = "OpenAI-compatible",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or "local"
        self.default_model = default_model
        self.timeout = timeout
        self.label = label
        self._session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def is_running(self, timeout: float = 2.5) -> bool:
        try:
            r = requests.get(self.base_url + "/models", headers=self._headers(), timeout=timeout)
            return r.status_code == 200
        except Exception:
            return False

    def list_models(self) -> list[str]:
        try:
            r = requests.get(self.base_url + "/models", headers=self._headers(), timeout=6)
            if r.status_code == 200:
                data = r.json().get("data", [])
                return [m.get("id", "") for m in data if m.get("id")]
        except Exception:
            pass
        return []

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str | None = None,
        temperature: float = 0.15,
        max_tokens: int = 0,  # 0 = no cap
        tool_mode: str = "native",
        enable_thinking: bool = False,
    ) -> LLMResult:
        payload: dict = {
            "model": model or self.default_model,
            "messages": to_openai_history_messages(messages),
            "temperature": temperature,
            "stream": False,
        }
        if int(max_tokens) > 0:
            payload["max_tokens"] = int(max_tokens)
        use_tools = bool(tools) and tool_mode == "native"
        if use_tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # Disable reasoning blocks for models that support enable_thinking flag
        if not enable_thinking:
            payload["enable_thinking"] = False
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        start = time.time()
        try:
            r = self._session.post(
                self.base_url + "/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=self.timeout,
            )
        except requests.ConnectionError as e:
            raise RuntimeError(f"Cannot connect to {self.label} server at {self.base_url}. ({e})")
        except Exception as e:
            raise RuntimeError(f"{self.label} request error: {e}")
        latency = time.time() - start

        if r.status_code >= 400 and not enable_thinking:
            # Strict OpenAI-compatible servers (e.g. OpenAI itself) reject unknown template kwargs
            low_err = r.text[:600].lower()
            if ("chat_template_kwargs" in low_err or "enable_thinking" in low_err) and any(
                k in low_err for k in ("unrecognized", "unexpected", "extra_forbidden", "unknown", "not permitted", "additional")
            ):
                payload.pop("chat_template_kwargs", None)
                payload.pop("enable_thinking", None)
                try:
                    t_retry = time.time()
                    r = self._session.post(
                        self.base_url + "/chat/completions",
                        headers=self._headers(),
                        json=payload,
                        timeout=self.timeout,
                    )
                    latency = time.time() - t_retry
                except Exception as e:
                    raise RuntimeError(f"{self.label} retry error: {e}")

        if r.status_code >= 400:
            body = r.text[:700]
            low = body.lower()
            if use_tools and r.status_code == 400 and any(k in low for k in ("tool", "tool_choice", "function")):
                # Some servers reject tools param or specific chat template tools flag
                if any(k in low for k in ("support", "unknown", "unrecognized", "not allow", "invalid", "extra", "template")):
                    raise ToolsUnsupportedError(body)
            if any(k in low for k in ("exceed_context", "context length", "context window", "n_ctx", "context size")) and (
                "exceed" in low or "too long" in low or "larger" in low or "max" in low
            ):
                raise ContextLengthError(body)
            raise RuntimeError(f"{self.label} HTTP {r.status_code}: {body}")

        try:
            data = r.json()
        except Exception as e:
            raise RuntimeError(f"{self.label} returned non-JSON response: {r.text[:300]}")

        choices = data.get("choices") or []
        if not choices:
            # GenieX / some runtimes may return errors inside JSON body
            err = data.get("error") or data.get("detail") or str(data)[:300]
            raise RuntimeError(f"{self.label} returned no choices: {err}")

        msg = choices[0].get("message", {}) or {}
        content = msg.get("content") or ""
        # Some models put reasoning in reasoning_content; leave it out of tool loop context
        tcs: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {}) or {}
            name = fn.get("name", "")
            args = normalize_arguments(fn.get("arguments", {}))
            if name:
                tcs.append(ToolCall(id=tc.get("id") or f"call_{int(time.time() * 1000)}_{len(tcs)}", name=name, arguments=args))
        return LLMResult(content=content, tool_calls=tcs, latency=latency, raw=data)
