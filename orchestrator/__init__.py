"""Module A: orchestration — routing, delegation, the agent loop, and human interaction."""

from .agent import (
    Agent,
    AgentSpec,
    ApprovalRequest,
    InternalTool,
    RunResult,
    ToolContext,
    ToolOutcome,
    error_fingerprint,
    repeated_error,
)
from .contracts import LLMResponse, RuntimeAPI, ToolResult, load_runtime

__all__ = [
    "Agent",
    "AgentSpec",
    "ApprovalRequest",
    "InternalTool",
    "LLMResponse",
    "RunResult",
    "RuntimeAPI",
    "ToolContext",
    "ToolOutcome",
    "ToolResult",
    "error_fingerprint",
    "load_runtime",
    "repeated_error",
]
