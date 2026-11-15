"""A scripted stand-in for module B, so the loop can be tested without a model or sandbox."""

from __future__ import annotations

from orchestrator.contracts import LLMResponse, ToolResult

CRITICAL = {"delete_file", "git_push"}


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
    def __init__(self, responses, tools=("read_file", "write_file", "git_push"), results=None):
        self._responses = list(responses)  # LLMResponse, or an Exception to raise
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

    def list_tools(self):
        return self._tools

    def chat(self, messages, tools=None, agent_id=None, task_id=None, temperature=0.7):
        self.chat_calls.append({"messages": list(messages), "tools": tools, "task_id": task_id})
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def execute_tool(self, agent_id, task_id, name, args, timeout_s=60, approved=False):
        self.tool_calls.append((name, args, approved))
        if name in CRITICAL and not approved:
            return fail("needs_approval", "")
        result = self._results.get(name, ok(f"{name} ok"))
        return result(args) if callable(result) else result


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t
