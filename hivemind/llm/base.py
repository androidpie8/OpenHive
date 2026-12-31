"""LLM client base types and exceptions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ToolsUnsupportedError(Exception):
    """Raised when an inference server/model rejects native `tools` parameter."""


class ContextLengthError(Exception):
    """Raised when prompt exceeds the model/server context window."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    latency: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)
