"""A small, inspectable agent loop: the model calls tools until it calls a finishing tool.

Every step is recorded, so a person can read exactly what the agent looked at and why it decided.
Arguments are checked against each tool's schema before the tool runs; a bad call is answered with an
error the model can correct, and never reaches the tool. An agent that runs out of steps returns nothing,
which the caller treats as "hand this to a person".
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .llm import LLM, LLMError

MAX_OUTPUT = 6000   # characters of a tool result the model sees
MAX_TRACE = 1500    # characters of a tool result kept in the incident record


@dataclass
class Tool:
    name: str
    description: str
    params: dict
    fn: Callable[[dict], Any] | None = None  # None for finishing tools: their arguments are the result
    final: bool = False

    def spec(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.params}}


@dataclass
class Result:
    final: dict | None = None
    tool: str | None = None       # which finishing tool was called
    steps: list[dict] = field(default_factory=list)
    error: str | None = None


def obj(required: list[str] | None = None, **props) -> dict:
    """JSON schema for an object with no extra keys."""
    return {"type": "object", "properties": props, "required": required or list(props),
            "additionalProperties": False}


def validate(schema: dict, value: Any, path: str = "args") -> str | None:
    """The subset of JSON Schema the tools use. Returns the first problem, or None."""
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return f"{path} must be an object"
        for k in schema.get("required", []):
            if k not in value:
                return f"{path}.{k} is required"
        props = schema.get("properties", {})
        for k, v in value.items():
            if k not in props:
                if schema.get("additionalProperties") is False:
                    return f"{path}.{k} is not a known field"
                continue
            if err := validate(props[k], v, f"{path}.{k}"):
                return err
        return None
    if t == "string":
        if not isinstance(value, str):
            return f"{path} must be a string"
        if "enum" in schema and value not in schema["enum"]:
            return f"{path} must be one of {schema['enum']}"
        if len(value) > schema.get("maxLength", 4000):
            return f"{path} is too long"
        return None
    if t in ("integer", "number"):
        ok = isinstance(value, int) if t == "integer" else isinstance(value, int | float)
        if not ok or isinstance(value, bool):
            return f"{path} must be an {t}"
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path} must be at least {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path} must be at most {schema['maximum']}"
        return None
    if t == "boolean":
        return None if isinstance(value, bool) else f"{path} must be true or false"
    if t == "array":
        if not isinstance(value, list):
            return f"{path} must be a list"
        if len(value) > schema.get("maxItems", 50):
            return f"{path} has too many items"
        for i, v in enumerate(value):
            if err := validate(schema.get("items", {}), v, f"{path}[{i}]"):
                return err
        return None
    return None


def _short(x: Any, n: int) -> str:
    s = x if isinstance(x, str) else json.dumps(x, default=str)
    return s if len(s) <= n else s[:n] + f"... [{len(s) - n} more characters]"


class Agent:
    def __init__(self, name: str, system: str, tools: list[Tool], llm: LLM, *, max_steps: int = 10,
                 clock: Callable[[], float] = time.time):
        if not any(t.final for t in tools):
            raise ValueError("an agent needs at least one finishing tool")
        self.name, self.system, self.llm, self.max_steps, self.clock = name, system, llm, max_steps, clock
        self.tools = {t.name: t for t in tools}

    def _note(self, res: Result, kind: str, **kw) -> None:
        res.steps.append({"agent": self.name, "kind": kind, "t": self.clock(), **kw})

    def run(self, task: str) -> Result:
        res = Result()
        finals = [n for n, t in self.tools.items() if t.final]
        msgs: list[dict] = [{"role": "system", "content": self.system}, {"role": "user", "content": task}]
        specs = [t.spec() for t in self.tools.values()]
        for _ in range(self.max_steps):
            try:
                msg = self.llm.chat(msgs, specs)
            except LLMError as e:
                res.error = f"model unavailable: {e}"
                self._note(res, "error", text=res.error)
                return res
            usage = msg.pop("_usage", None)
            if usage:
                self._note(res, "usage", tokens_in=usage["in"], tokens_out=usage["out"])
            msgs.append(msg)
            if msg.get("content"):
                self._note(res, "thought", text=_short(msg["content"], MAX_TRACE))
            calls = msg.get("tool_calls") or []
            if not isinstance(calls, list) or not all(isinstance(c, dict) for c in calls):
                res.error = "the model returned malformed tool calls"
                self._note(res, "error", text=res.error)
                return res
            if not calls:
                msgs.append({"role": "user", "content": f"Use a tool. When you are done, call {' or '.join(finals)}."})
                continue
            for c in calls:
                name = (c.get("function") or {}).get("name", "")
                raw = (c.get("function") or {}).get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args, err = None, "arguments are not valid JSON"
                else:
                    tool = self.tools.get(name)
                    err = f"unknown tool {name!r}" if tool is None else validate(tool.params, args)
                self._note(res, "call", tool=name, args=args if args is not None else raw)
                if err:
                    out = {"error": err}
                elif tool.final:
                    res.final, res.tool = args, name
                    self._note(res, "final", tool=name, args=args)
                    return res
                else:
                    try:
                        out = tool.fn(args)
                    except Exception as e:  # tools report problems to the model; they never crash the agent
                        out = {"error": f"{type(e).__name__}: {e}"}
                self._note(res, "result", tool=name, output=_short(out, MAX_TRACE))
                msgs.append({"role": "tool", "tool_call_id": c.get("id", name), "content": _short(out, MAX_OUTPUT)})
        res.error = f"no decision after {self.max_steps} steps"
        self._note(res, "error", text=res.error)
        return res
