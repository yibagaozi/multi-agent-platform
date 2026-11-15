"""Code execution tools. Processes run inside the agent's sandbox."""

from ..executor import Context, tool


@tool
def run_python(ctx: Context, path: str = "", code: str = "", args: list = ()) -> str:
    """Run a Python script given by path, or a snippet given as code."""
    target = [ctx.relative(path)] if path else ["-c", code]
    return ctx.run(ctx.python, *target, *args)


@tool
def run_tests(ctx: Context, path: str = ".") -> str:
    """Run pytest on a file or folder."""
    return ctx.run(ctx.python, "-m", "pytest", "-q", ctx.relative(path))
