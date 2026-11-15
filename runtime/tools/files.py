"""File tools scoped to the agent's workspace."""

import shutil

from .. import sandbox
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
    entries = sorted(entry for entry in ctx.path(path).iterdir() if entry.name != ".git")
    return "\n".join(entry.name + "/" * entry.is_dir() for entry in entries)


@tool
def share_file(ctx: Context, path: str, to_agent: str) -> str:
    """Copy a file or folder into the inbox of another agent, keeping its folder structure."""
    workspace = sandbox.root(to_agent) / "workspace"
    if not workspace.is_dir():
        raise FileNotFoundError(f"Unknown agent: {to_agent}")
    source = ctx.path(path)
    target = workspace / "inbox" / ctx.agent_id / source.relative_to(ctx.workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        # Links are copied as links, so a link to a file outside the workspace carries no content.
        shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git"))
    else:
        shutil.copy(source, target)
    return f"Shared {path} with {to_agent}"
