"""Tool registry: one place that owns a tool's schema, validation and policy.

Each tool is a Pydantic model (the arguments) plus a handler. From that single
definition we derive the JSON Schema sent to Claude and the server-side
validation applied to whatever comes back, so the two cannot drift apart.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

# Strict tool use accepts a subset of JSON Schema. These keywords are stripped
# from what we send; Pydantic still enforces them when the call comes back.
_UNSUPPORTED = {
    "title", "default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minLength", "maxLength", "pattern", "multipleOf",
}


class ToolError(Exception):
    """An expected failure the model can recover from.

    The message goes back to Claude as an is_error tool_result, so write it as
    an instruction: what went wrong and what to do next.
    """


@dataclass(frozen=True)
class ToolContext:
    """Trusted, server-side facts about the caller. Never supplied by the model."""
    customer_id: str
    session_id: str
    tool_use_id: str
    db_path: str
    settings: Any


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[Any, ToolContext], Any]
    read_only: bool = True
    timeout_s: float = 10.0
    # Returns a human-readable reason when this specific call needs sign-off.
    approval_reason: Callable[[Any, ToolContext], str | None] | None = None

    def definition(self, strict: bool) -> dict:
        schema = _clean_schema(self.args_model.model_json_schema())
        tool = {"name": self.name, "description": self.description, "input_schema": schema}
        if strict:
            tool["strict"] = True
        return tool


def _clean_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [_clean_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _clean_schema(v) for k, v in node.items() if k not in _UNSUPPORTED}
    if out.get("type") == "object":
        out["additionalProperties"] = False
        out["required"] = list(out.get("properties", {}))
    return out


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool {tool.name}")
        self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def definitions(self, strict: bool = True) -> list[dict]:
        return [t.definition(strict) for t in self._tools.values()]

    def parse(self, name: str, raw_input: Any) -> tuple[Tool, BaseModel]:
        """Resolve and validate a tool call. Raises ToolError with a fixable message."""
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"Unknown tool '{name}'. Available tools: {', '.join(self._tools)}.")
        try:
            return tool, tool.args_model.model_validate(raw_input)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}" for e in exc.errors()
            )
            raise ToolError(f"Invalid input for {name}: {problems}. Fix the input and call again.")
