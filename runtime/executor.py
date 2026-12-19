"""Tool registry and the single entry point that runs tools."""

import inspect
import os
import subprocess
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

import requests
from ddgs.exceptions import DDGSException

from . import config, sandbox
from .events import log_event
from .schema import ToolError, ToolResult

TOOLS: dict[str, Callable] = {}

# JSON schema for each supported parameter annotation.
CONTAINER_WORKSPACE = "/workspace"  # where sandbox.py mounts the workspace

PARAM_TYPES = {
    str: {"type": "string"},
    int: {"type": "integer"},
    list: {"type": "array", "items": {"type": "string"}},
    list[dict]: {"type": "array", "minItems": 1, "items": {
        "type": "object", "required": ["old", "new"], "additionalProperties": False,
        "properties": {"old": {"type": "string", "minLength": 1}, "new": {"type": "string"},
                       "count": {"type": "integer", "minimum": 1}},
    }},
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
        # Code in the container sees the workspace as /workspace, so accept that form too.
        if relative == CONTAINER_WORKSPACE or relative.startswith(CONTAINER_WORKSPACE + "/"):
            relative = relative[len(CONTAINER_WORKSPACE):].lstrip("/") or "."
        target = (self.workspace / relative).resolve()
        if not target.is_relative_to(self.workspace):
            raise ToolError("permission_denied", f"Path is outside the workspace: {relative}. "
                                                 "Use a path relative to it, such as notes.md.")
        return target

    def relative(self, path: str) -> str:
        """A checked path relative to the workspace, so it holds inside the container too."""
        # Forward slashes also work on Windows; backslashes do not work inside
        # the Linux containers used by a Windows host.
        return self.path(path).relative_to(self.workspace).as_posix()

    @property
    def python(self) -> str:
        return sandbox.python()

    def run(self, *command: str) -> str:
        """Run a command in the agent's sandbox and return its combined output."""
        try:
            return self._run(sandbox.command(self.agent_id, command))
        except subprocess.TimeoutExpired:
            sandbox.stop_processes(self.agent_id)
            raise

    def run_host(self, *command: str) -> str:
        """Run a command on the host, for steps that need the network."""
        return self._run(list(command))

    def _run(self, command: list[str]) -> str:
        env = {key: value for key, value in os.environ.items() if key not in sandbox.SECRETS}
        done = subprocess.run(command, cwd=self.workspace, env=env, capture_output=True,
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
        # Show workspace paths as the agent writes them, not as host paths it cannot use.
        workspace = str(config.SANDBOX_ROOT / agent_id / "workspace")
        output = str(exc)
        if isinstance(exc, OSError) and exc.filename:
            try:
                relative = Path(exc.filename).relative_to(workspace).as_posix()
                output = output.replace(repr(str(exc.filename)), repr(relative))
            except ValueError:
                pass
        for prefix in (workspace, workspace.replace('\\', '\\\\')):
            output = output.replace(prefix + os.sep.replace('\\', '\\\\'), '').replace(prefix + os.sep, '').replace(prefix, '.')
        error = _error_type(exc)
    event = log_event("tool", name, agent_id, task_id, start, error is None, error, args, output)
    return ToolResult(error is None, _clip(output), error, event["duration_ms"])


def _clip(text: str) -> str:
    """Keep the head and tail of long output, since errors tend to sit at the end."""
    half = config.OUTPUT_LIMIT // 2
    if len(text) <= 2 * half:
        return text
    return f"{text[:half]}\n[{len(text) - 2 * half} characters omitted]\n{text[-half:]}"


def _call(agent_id: str, name: str, args: dict, timeout_s: int, approved: bool) -> str:
    fn = TOOLS.get(name)
    if fn is None:
        raise ToolError("invalid_args", f"Unknown tool: {name}")
    if fn.critical and not approved:
        raise ToolError("needs_approval", f"{name} needs human approval")
    workspace = sandbox.create_sandbox(agent_id).workspace_dir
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
