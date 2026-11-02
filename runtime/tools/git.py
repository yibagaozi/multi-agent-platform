"""Version control tools. Each workspace is its own repository."""

from ..executor import Context, tool


@tool
def git_commit(ctx: Context, message: str) -> str:
    """Commit every change in the workspace."""
    # Without its own repository, git would act on the enclosing project.
    if not (ctx.workspace / ".git").exists():
        ctx.run("git", "init", "--initial-branch=main")
    ctx.run("git", "add", "--all")
    identity = ["-c", f"user.name={ctx.agent_id}", "-c", f"user.email={ctx.agent_id}@agents.local"]
    return ctx.run("git", *identity, "commit", "-m", message)


@tool(critical=True)
def git_push(ctx: Context, remote: str = "origin", branch: str = "main") -> str:
    """Push commits to a remote, given as a name or a repository URL."""
    return ctx.run("git", "push", remote, f"HEAD:{branch}")
