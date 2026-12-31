"""Tool registry and OpenAI-compatible schema generation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class AgentContext:
    agent_id: str
    agent_name: str
    blackboard: Any = None
    swarm: Any = None
    guard: Any = None
    approvals: Any = None
    bus: Any = None
    state: dict[str, Any] = field(default_factory=dict)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    risk: str  # internal | read | write | exec | delete
    category: str
    func: Callable[..., str]

    def openai_schema(self, compact: bool = False) -> dict[str, Any]:
        desc = self.description
        params = self.parameters
        if compact:
            # Trim long descriptions to keep NPU prompt tiny & fast when many teammates run
            first = desc.split("\n")[0].split(". ")[0].strip()
            desc = first[:115] + ("…" if len(first) > 115 else "")
            new_props = {}
            for k, v in (params.get("properties") or {}).items():
                pv = dict(v) if isinstance(v, dict) else {}
                if "description" in pv and isinstance(pv["description"], str) and len(pv["description"]) > 65:
                    pv["description"] = pv["description"][:62] + "…"
                new_props[k] = pv
            params = {"type": "object", "properties": new_props, "required": params.get("required") or []}
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": desc,
                "parameters": params,
            },
        }


def props_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
    }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools.keys())

    def by_category(self, category: str) -> list[str]:
        return sorted(t.name for t in self._tools.values() if t.category == category)

    def get_many(self, names: list[str]) -> list[Tool]:
        out = []
        for n in names:
            t = self._tools.get(n)
            if t is not None and t not in out:
                out.append(t)
        return out

    def schemas_for(self, names: list[str], compact: bool = False) -> list[dict[str, Any]]:
        return [t.openai_schema(compact=compact) for t in self.get_many(names)]
