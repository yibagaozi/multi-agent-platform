"""File tools scoped to the agent's workspace."""

import shutil

from .. import config, sandbox
from ..executor import Context, tool
from ..schema import ToolError


@tool
def read_file(ctx: Context, path: str, start_line: int = 1) -> str:
    """Read a text file from start_line on. A long file comes back in parts that say where to go on."""
    lines = ctx.path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    # Return whole lines that fit in the tool output, so nothing is cut from the middle.
    budget, start = config.OUTPUT_LIMIT - 200, max(start_line, 1) - 1
    end, size = start, 0
    while end < len(lines) and (end == start or size + len(lines[end]) <= budget):
        size += len(lines[end])
        end += 1
    text = "".join(lines[start:end])
    if end < len(lines):
        text += (f"\n[Lines {start + 1}-{end} of {len(lines)}. "
                 f"Call read_file with start_line={end + 1} to read on.]")
    return text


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
    text = ctx.path(path).read_text(encoding="utf-8")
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
