"""A scripted stand-in for module B, so the loop can be tested without a model or sandbox."""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from orchestrator.contracts import LLMResponse, ToolResult

CRITICAL = {"delete_file", "git_push"}
# Module B's tools, in its order.
ALL_TOOLS = ("web_search", "web_fetch", "read_file", "write_file", "update_file", "delete_file",
             "list_dir", "run_python", "run_tests", "git_sync", "git_submit", "git_merge",
             "git_publish", "git_commit", "git_push", "share_file")


def say(text: str) -> LLMResponse:
    return LLMResponse(content=text, usage={"prompt_tokens": 10, "completion_tokens": 5})


def call(name: str, args: dict | str | None = None, call_id: str = "c1", text: str | None = None) -> LLMResponse:
    return LLMResponse(
        content=text,
        tool_calls=[{"id": call_id, "name": name, "args": {} if args is None else args}],
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def ok(output: str = "ok") -> ToolResult:
    return ToolResult(ok=True, output=output, error_type=None, duration_ms=1)


def fail(error_type: str, output: str = "boom") -> ToolResult:
    return ToolResult(ok=False, output=output, error_type=error_type, duration_ms=1)


class FakeRuntime:
    def __init__(self, responses, tools=("read_file", "write_file", "git_push"), results=None, root=None,
                 scripts=None):
        self._responses = list(responses)  # LLMResponse, or an Exception to raise
        # Per-agent replies, for runs where agents work in parallel and the order is not fixed.
        self._scripts = {agent: list(replies) for agent, replies in (scripts or {}).items()}
        self._root = Path(root) if root else None
        self.events: list[dict] = []
        self._tools = [
            {
                "type": "function",
                "function": {"name": n, "description": n, "parameters": {"type": "object", "properties": {}}},
                "critical": n in CRITICAL,
            }
            for n in tools
        ]
        self._results = results or {}  # tool name -> ToolResult | callable(args) -> ToolResult
        self.chat_calls: list[dict] = []
        self.tool_calls: list[tuple[str, dict, bool]] = []
        self.tool_log: list[tuple[str, str, str, dict]] = []  # (agent_id, task_id, name, args)

    def list_tools(self):
        return self._tools

    def chat(self, messages, tools=None, agent_id=None, task_id=None, temperature=0.7, max_tokens=None):
        self.chat_calls.append({"messages": list(messages), "tools": tools, "task_id": task_id,
                                "agent_id": agent_id})
        queue = self._scripts.get(agent_id) or self._responses
        nxt = queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def execute_tool(self, agent_id, task_id, name, args, timeout_s=60, approved=False):
        self.tool_calls.append((name, args, approved))
        self.tool_log.append((agent_id, task_id, name, args))
        if name in CRITICAL and not approved:
            return fail("needs_approval", "")
        result = self._results.get(name, ok(f"{name} ok"))
        return result(args) if callable(result) else result

    def create_sandbox(self, agent_id):
        if self._root is None:
            self._root = Path(tempfile.mkdtemp())
        workspace = self._root / agent_id / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(agent_id=agent_id, workspace_dir=workspace, memory_dir=self._root / agent_id / "memory")

    def log_event(self, kind, name, agent_id, task_id, start, ok=True, error_type=None,
                  args="", output="", tokens=None):
        event = {"kind": kind, "name": name, "agent_id": agent_id, "task_id": task_id, "start": start,
                 "ok": ok, "error_type": error_type, "args": args, "output": output, "tokens": tokens}
        self.events.append(event)
        return event


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t
