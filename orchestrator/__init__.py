"""Module A: orchestration — routing, delegation, the agent loop, and human interaction."""

from .agent import (
    ASK_HUMAN,
    DEFAULT_APPROVAL_TOOLS,
    Agent,
    AgentSpec,
    HumanRequest,
    InternalTool,
    RunResult,
    RunState,
    Suspension,
    ToolContext,
    ToolOutcome,
    error_fingerprint,
    repeated_error,
)
from .contracts import LLMResponse, RuntimeAPI, ToolResult, load_runtime
from .finish import FINISH, VerificationReport
from .roles import DEFAULT_TEAM, DEV, PM, QA, Role, software_team
from .progress import TaskProgress
from .team import ASK_PM, DELEGATE, NO_HUMAN, Team, auto_human

__all__ = [
    "ASK_HUMAN",
    "ASK_PM",
    "DEFAULT_APPROVAL_TOOLS",
    "DEFAULT_TEAM",
    "DELEGATE",
    "DEV",
    "FINISH",
    "NO_HUMAN",
    "PM",
    "QA",
    "Agent",
    "AgentSpec",
    "HumanRequest",
    "InternalTool",
    "LLMResponse",
    "Role",
    "RunResult",
    "RunState",
    "RuntimeAPI",
    "Suspension",
    "Team",
    "TaskProgress",
    "ToolContext",
    "ToolOutcome",
    "ToolResult",
    "VerificationReport",
    "auto_human",
    "error_fingerprint",
    "load_runtime",
    "repeated_error",
    "software_team",
]
