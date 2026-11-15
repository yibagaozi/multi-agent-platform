"""Version control tools.

Every workspace is a clone of the team repository and works on a branch named after its
agent. Code moves between agents only through that repository. Only git_push leaves the
machine, and it needs human approval.
"""

import re
import tempfile

from ..executor import Context, tool
from ..schema import ToolError


@tool
def git_sync(ctx: Context) -> str:
    """Bring the latest main branch of the team repository into your branch."""
    return _merge(ctx, "origin/main")


@tool
def git_submit(ctx: Context, message: str) -> str:
    """Commit every change and push it to your own branch of the team repository."""
    _git(ctx, "add", "--all")
    changed = bool(_git(ctx, "status", "--porcelain"))
    if changed:
        _git(ctx, "commit", "--quiet", "--message", message)
    _git(ctx, "push", "--quiet", "origin", f"HEAD:refs/heads/{ctx.agent_id}")
    status = "Committed" if changed else "No changes to commit"
    return f"{status}. Branch {ctx.agent_id} in the team repository is up to date."


@tool
def git_merge(ctx: Context, branch: str) -> str:
    """Merge another agent's branch from the team repository into your branch."""
    return _merge(ctx, f"origin/{branch}")


@tool
def git_publish(ctx: Context) -> str:
    """Publish your branch as the new main of the team repository."""
    _git(ctx, "fetch", "--quiet", "origin")
    try:
        _git(ctx, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    except ToolError:
        raise ToolError("runtime_error",
                        "main has commits your branch lacks. Run git_sync, then publish again.") from None
    _git(ctx, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    return "Published your branch to main."


@tool
def git_commit(ctx: Context, message: str) -> str:
    """Commit every change in the workspace without sharing it."""
    _git(ctx, "add", "--all")
    return _git(ctx, "commit", "--message", message)


@tool(critical=True)
def git_push(ctx: Context, remote: str, branch: str = "main") -> str:
    """Push your branch to a GitHub repository, given by its URL."""
    _require_repository(ctx)
    if not re.match(r"(https?|ssh|file)://|git@", remote):
        raise ToolError("invalid_args", "Give the repository URL as remote")
    # Agent code can plant hooks and settings in the workspace's .git folder. The push runs on
    # the host, so it goes from a fresh clone that carries the commits and nothing else.
    with tempfile.TemporaryDirectory() as clone:
        ctx.run_host("git", "clone", "--quiet", "--no-local", str(ctx.workspace), clone)
        return ctx.run_host("git", "-C", clone, "push", remote, f"HEAD:{branch}")


def _git(ctx: Context, *args: str) -> str:
    _require_repository(ctx)
    return ctx.run("git", *args)


def _require_repository(ctx: Context) -> None:
    # Without its own repository, git would climb to the enclosing project and act on it.
    if not (ctx.workspace / ".git").is_dir():
        raise ToolError("runtime_error", "The workspace is not a git repository")


def _merge(ctx: Context, ref: str) -> str:
    """Merge a branch of the team repository, undoing the merge if it conflicts."""
    _git(ctx, "fetch", "--quiet", "origin")
    try:
        return _git(ctx, "merge", "--no-edit", ref)
    except ToolError:
        conflicts = _git(ctx, "diff", "--name-only", "--diff-filter=U").split()
        if not conflicts:
            raise
        _git(ctx, "merge", "--abort")
        raise ToolError("runtime_error",
                        "Merge undone because of conflicts in: " + ", ".join(conflicts)) from None
