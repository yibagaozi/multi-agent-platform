"""Per-agent sandbox directories."""

import shutil
from pathlib import Path

from . import config
from .schema import SandboxInfo


def create_sandbox(agent_id: str) -> SandboxInfo:
    """Create the sandbox if missing and return its paths."""
    root = config.SANDBOX_ROOT / agent_id
    info = SandboxInfo(agent_id, root / "workspace", root / "memory")
    info.workspace_dir.mkdir(parents=True, exist_ok=True)
    info.memory_dir.mkdir(parents=True, exist_ok=True)
    return info


def memory_dir(agent_id: str) -> Path:
    return create_sandbox(agent_id).memory_dir


def destroy_sandbox(agent_id: str, keep_memory: bool = True) -> None:
    root = config.SANDBOX_ROOT / agent_id
    shutil.rmtree(root / "workspace" if keep_memory else root, ignore_errors=True)


def reset_sandbox(agent_id: str, keep_memory: bool = True) -> None:
    """Give the agent an empty workspace."""
    destroy_sandbox(agent_id, keep_memory)
    create_sandbox(agent_id)


def reset_all(keep_memory: bool = True) -> None:
    for root in config.SANDBOX_ROOT.glob("*"):
        reset_sandbox(root.name, keep_memory)
