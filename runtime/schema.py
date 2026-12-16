"""Data types shared with other modules."""

from dataclasses import dataclass
from pathlib import Path


@dataclass
class ToolResult:
    ok: bool
    output: str
    error_type: str | None
    duration_ms: int


@dataclass
class SandboxInfo:
    agent_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass
class LLMResponse:
    # Raw assistant message. Append it to the conversation as is.
    message: dict
    content: str | None
    tool_calls: list[dict]
    usage: dict
    duration_ms: int
    # "length" when the reply hit LLM_MAX_TOKENS and was cut off.
    finish_reason: str | None = None


class ToolError(Exception):
    """A tool failure with a known error type."""

    def __init__(self, error_type: str, message: str):
        super().__init__(message)
        self.error_type = error_type
