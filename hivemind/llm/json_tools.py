"""Robust JSON tool-call extraction and JSON-prompt fallback for models/servers without native tool parsing."""

from __future__ import annotations

import ast
import json
import re
import uuid
from typing import Any

from .base import ToolCall


def parse_json_loose(s: str) -> Any:
    s = s.strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    # Remove trailing commas
    cleaned = re.sub(r",\s*([}\]])", r"\1", s)
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    try:
        return ast.literal_eval(s)
    except Exception:
        pass
    raise ValueError(f"Could not parse JSON: {s[:120]}")


def normalize_arguments(args: Any) -> dict[str, Any]:
    if args is None:
        return {}
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            val = parse_json_loose(args)
            if isinstance(val, dict):
                return val
        except Exception:
            return {"__invalid_arguments__": args[:500]}
    return {"value": args}


def _extract_balanced_objects(text: str) -> list[str]:
    """Find top-level balanced {...} substrings in text."""
    objs = []
    depth = 0
    start = -1
    in_str = False
    escape = False
    quote_char = ""
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote_char:
                in_str = False
            continue
        if ch in ('"', "'"):
            in_str = True
            quote_char = ch
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                objs.append(text[start : i + 1])
                start = -1
    return objs


def _toolcall_from_dict(obj: dict, allowed_names: set[str]) -> list[ToolCall]:
    # Direct {"name": ..., "arguments": ...} or {"tool": ..., "args": ...}
    name = obj.get("name") or obj.get("tool")
    if isinstance(name, str) and name in allowed_names:
        args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
        return [ToolCall(id=f"call_{uuid.uuid4().hex[:10]}", name=name, arguments=normalize_arguments(args))]

    # OpenAI nested function format
    fn = obj.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"] in allowed_names:
        return [ToolCall(
            id=obj.get("id") or f"call_{uuid.uuid4().hex[:10]}",
            name=fn["name"],
            arguments=normalize_arguments(fn.get("arguments", {})),
        )]

    # {"tool_call": {...}}
    tc = obj.get("tool_call")
    if isinstance(tc, dict):
        return _toolcall_from_dict(tc, allowed_names)

    # {"tool_calls": [...]}
    tcs = obj.get("tool_calls")
    if isinstance(tcs, list):
        out = []
        for item in tcs:
            if isinstance(item, dict):
                out.extend(_toolcall_from_dict(item, allowed_names))
        return out
    return []


def extract_tool_calls_from_text(
    text: str,
    allowed_names: set[str],
) -> tuple[str, list[ToolCall]]:
    """Extract tool calls from model text (tags, fences, or bare JSON). Returns (clean_text, tool_calls)."""
    if not text or not allowed_names:
        return text or "", []

    calls: list[ToolCall] = []
    consumed_spans: list[tuple[int, int]] = []

    # 1) <tool_call>...</tool_call> blocks (Qwen style)
    for m in re.finditer(r"<tool_call>\s*(.*?)\s*</tool_call>", text, re.DOTALL | re.IGNORECASE):
        body = m.group(1)
        try:
            obj = parse_json_loose(body)
            if isinstance(obj, dict):
                calls.extend(_toolcall_from_dict(obj, allowed_names))
                consumed_spans.append((m.start(), m.end()))
        except Exception:
            pass

    if calls:
        clean = text
        for s, e in reversed(consumed_spans):
            clean = clean[:s] + clean[e:]
        return clean.strip(), calls

    # 2) Fenced code blocks ```json ... ```
    for m in re.finditer(r"```(?:json|tool_code)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE):
        body = m.group(1).strip()
        try:
            parsed = parse_json_loose(body)
            items = parsed if isinstance(parsed, list) else [parsed]
            block_calls = []
            for obj in items:
                if isinstance(obj, dict):
                    block_calls.extend(_toolcall_from_dict(obj, allowed_names))
            if block_calls:
                calls.extend(block_calls)
                consumed_spans.append((m.start(), m.end()))
        except Exception:
            continue

    if calls:
        clean = text
        for s, e in reversed(consumed_spans):
            clean = clean[:s] + clean[e:]
        return clean.strip(), calls

    # 3) Balanced JSON objects in plain text
    for obj_str in _extract_balanced_objects(text):
        try:
            obj = parse_json_loose(obj_str)
        except Exception:
            continue
        if isinstance(obj, dict):
            found = _toolcall_from_dict(obj, allowed_names)
            if found:
                calls.extend(found)
                pos = text.find(obj_str)
                if pos >= 0:
                    consumed_spans.append((pos, pos + len(obj_str)))

    if calls:
        # Keep surrounding natural language if short, otherwise just return non-JSON remainder
        clean = text
        for s, e in reversed(consumed_spans):
            clean = clean[:s] + " " + clean[e:]
        clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        return clean, calls

    return text, []


def build_json_tools_prompt(tools_schemas: list[dict[str, Any]]) -> str:
    specs = []
    for ts in tools_schemas:
        fn = ts.get("function", ts)
        params = fn.get("parameters", {})
        props = params.get("properties", {})
        req = set(params.get("required", []))
        compact_props = {}
        for k, v in props.items():
            t = v.get("type", "string") if isinstance(v, dict) else "string"
            desc = v.get("description", "") if isinstance(v, dict) else ""
            compact_props[k] = f"{t}{' (required)' if k in req else ' (optional)'}" + (f": {desc[:80]}" if desc else "")
        specs.append(f"- {fn['name']}: {fn.get('description', '')}\n  Parameters: {json.dumps(compact_props, ensure_ascii=False)}")

    tool_list = "\n".join(specs)
    return (
        "\n\n=== TOOL CALLING FORMAT (IMPORTANT) ===\n"
        "You do not have native function calling enabled here, so you MUST use this JSON format to use tools.\n"
        "To call ONE tool, reply with ONLY a single JSON object and nothing else:\n"
        '{"name": "TOOL_NAME", "arguments": {"param1": "value1"}}\n'
        "To call MULTIPLE tools at once, reply with:\n"
        '{"tool_calls": [{"name": "TOOL_A", "arguments": {...}}, {"name": "TOOL_B", "arguments": {...}}]}\n'
        "After each tool runs, you will receive a message starting with 'TOOL RESULT'.\n"
        "Rules:\n"
        "1. NEVER write fake tool results yourself. Only output the tool call JSON and wait for the TOOL RESULT message.\n"
        "2. Do not wrap JSON in markdown fences when calling a tool — output raw JSON only.\n"
        "3. When your task is complete and you want to give your final answer/report to the user, reply in plain English "
        "(NO tool call JSON). A plain English reply ends your turn and delivers your summary.\n"
        "Available tools:\n" + tool_list
    )


def to_openai_history_messages(messages: list[dict]) -> list[dict]:
    """Convert internal history to clean OpenAI chat messages (tool_calls canonical shape)."""
    out = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                item["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                        },
                    }
                    for tc in m["tool_calls"]
                ]
            out.append(item)
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": m.get("tool_call_id", ""),
                "content": str(m.get("content", "")),
            })
        else:
            out.append({"role": role, "content": str(m.get("content", ""))})
    return out
