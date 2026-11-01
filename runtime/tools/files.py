"""File tools scoped to the agent's workspace."""

import shutil

from .. import config
from ..executor import Context, tool
from ..schema import ToolError


@tool
def read_file(ctx: Context, path: str) -> str:
    """Read a text file."""
    return ctx.path(path).read_text(encoding="utf-8")


@tool
def write_file(ctx: Context, path: str, content: str) -> str:
    """Create a text file, replacing any existing one."""
    target = ctx.path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Wrote {path}"


@tool
def update_file(ctx: Context, path: str, old: str, new: str) -> str:
    """Replace the first occurrence of a snippet in a text file."""
    text = read_file(ctx, path)
    if old not in text:
        raise ToolError("invalid_args", f"Snippet not found in {path}")
    return write_file(ctx, path, text.replace(old, new, 1))


@tool(critical=True)
def delete_file(ctx: Context, path: str) -> str:
    """Delete a file."""
    ctx.path(path).unlink()
    return f"Deleted {path}"


@tool
def list_dir(ctx: Context, path: str = ".") -> str:
    """List a directory. Folder names end with a slash."""
    entries = sorted(ctx.path(path).iterdir())
    return "\n".join(entry.name + "/" * entry.is_dir() for entry in entries)


@tool
def share_file(ctx: Context, path: str, to_agent: str) -> str:
    """Copy a file into the inbox folder of another agent."""
    workspace = config.SANDBOX_ROOT / to_agent / "workspace"
    if not workspace.is_dir():
        raise FileNotFoundError(f"Unknown agent: {to_agent}")
    inbox = workspace / "inbox" / ctx.agent_id
    inbox.mkdir(parents=True, exist_ok=True)
    shutil.copy(ctx.path(path), inbox)
    return f"Shared {path} with {to_agent}"
