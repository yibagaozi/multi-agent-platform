"""Tool registry and the single entry point that runs tools."""

import inspect
import subprocess
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

import requests
from ddgs.exceptions import DDGSException

from . import config
from .events import log_event
from .sandbox import create_sandbox
from .schema import ToolError, ToolResult

TOOLS: dict[str, Callable] = {}

# JSON schema for each supported parameter annotation.
PARAM_TYPES = {
    str: {"type": "string"},
    int: {"type": "integer"},
    list: {"type": "array", "items": {"type": "string"}},
}

# First match wins, so subclasses come before their parents.
ERROR_TYPES = [
    (FileNotFoundError, "not_found"),
    (PermissionError, "permission_denied"),
    (subprocess.TimeoutExpired, "timeout"),
    ((requests.RequestException, DDGSException), "network_error"),
    ((TypeError, ValueError, OSError), "invalid_args"),
]


@dataclass
class Context:
    """What a tool needs to act inside one agent's workspace."""

    agent_id: str
    workspace: Path
    timeout_s: int

    def path(self, relative: str) -> Path:
        """Resolve a path and refuse anything outside the workspace."""
        target = (self.workspace / relative).resolve()
        if not target.is_relative_to(self.workspace):
            raise ToolError("permission_denied", f"Path is outside the workspace: {relative}")
        return target

    def run(self, *command: str) -> str:
        """Run a command in the workspace and return its combined output."""
        done = subprocess.run(command, cwd=self.workspace, capture_output=True,
                              text=True, timeout=self.timeout_s)
        output = done.stdout + done.stderr
        if done.returncode:
            raise ToolError("runtime_error", output)
        return output


def tool(fn: Callable = None, *, critical: bool = False):
    """Register a function as a tool. Its docstring is shown to the model."""
    if fn is None:
        return partial(tool, critical=critical)
    fn.critical = critical
    TOOLS[fn.__name__] = fn
    return fn


def list_tools() -> list[dict]:
    """Describe every tool as a function calling schema."""
    return [_schema(fn) for fn in TOOLS.values()]


def execute_tool(agent_id: str, task_id: str, name: str, args: dict,
                 timeout_s: int = 60, approved: bool = False) -> ToolResult:
    """Run one tool call. Failures are returned, never raised."""
    start = time.time()
    try:
        output, error = _call(agent_id, name, args, timeout_s, approved), None
    except Exception as exc:
        output, error = str(exc), _error_type(exc)
    event = log_event("tool", name, agent_id, task_id, start, error is None, error, args, output)
    return ToolResult(error is None, output[:config.OUTPUT_LIMIT], error, event["duration_ms"])


def _call(agent_id: str, name: str, args: dict, timeout_s: int, approved: bool) -> str:
    fn = TOOLS.get(name)
    if fn is None:
        raise ToolError("invalid_args", f"Unknown tool: {name}")
    if fn.critical and not approved:
        raise ToolError("needs_approval", f"{name} needs human approval")
    workspace = create_sandbox(agent_id).workspace_dir
    return fn(Context(agent_id, workspace, timeout_s), **args)


def _error_type(exc: Exception) -> str:
    if isinstance(exc, ToolError):
        return exc.error_type
    return next((name for kind, name in ERROR_TYPES if isinstance(exc, kind)), "internal_error")


def _schema(fn: Callable) -> dict:
    # The first parameter is the context, which the model never sees.
    params = list(inspect.signature(fn).parameters.values())[1:]
    return {
        "type": "function",
        "critical": fn.critical,
        "function": {
            "name": fn.__name__,
            "description": fn.__doc__,
            "parameters": {
                "type": "object",
                "properties": {p.name: PARAM_TYPES[p.annotation] for p in params},
                "required": [p.name for p in params if p.default is p.empty],
            },
        },
    }
