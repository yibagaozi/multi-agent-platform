"""Shapes of module B's (`runtime`) public interface, as the orchestrator relies on them.

They mirror module_api.md §3 and §4 so module A can be built and tested before
`runtime` ships. The real `runtime` module satisfies `RuntimeAPI` structurally,
so nothing here has to change once it lands — pass `load_runtime()` instead of a fake.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ToolResult:
    ok: bool
    output: str
    error_type: str | None  # None on success; see module_api.md §3 for the values
    duration_ms: int


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[dict] = field(default_factory=list)  # [{"id", "name", "args"}]
    usage: dict = field(default_factory=dict)  # {"prompt_tokens", "completion_tokens"}
    duration_ms: int = 0
    finish_reason: str | None = None  # "length" when the reply was cut off at the token limit


class RuntimeAPI(Protocol):
    def list_tools(self) -> list[dict]: ...

    def execute_tool(
        self,
        agent_id: str,
        task_id: str,
        name: str,
        args: dict,
        timeout_s: int = 60,
        approved: bool = False,
    ) -> ToolResult: ...

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,  # None: the runtime's default output cap
    ) -> LLMResponse: ...

    # Used by the team layer, not by a single agent.

    def create_sandbox(self, agent_id: str): ...  # -> SandboxInfo with .workspace_dir

    def log_event(
        self,
        kind: str,
        name: str,
        agent_id: str | None,
        task_id: str | None,
        start: float,  # time.time() when the call began
        ok: bool = True,
        error_type: str | None = None,
        args: object = "",
        output: object = "",
        tokens: dict | None = None,
    ) -> dict: ...


def load_runtime() -> RuntimeAPI:
    """Return module B's real implementation."""
    import runtime

    return runtime  # type: ignore[return-value]
