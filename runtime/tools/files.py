"""File tools scoped to the agent's workspace."""

import difflib
import re
import shutil
import tempfile
from itertools import islice
from pathlib import Path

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


def _counts(text):
    lines = text.splitlines()
    words = outside = 0
    in_table = False
    for i, line in enumerate(lines):
        # A pipe header followed by a delimiter row starts a table, even without outer pipes.
        if "|" not in line:
            in_table = False
        elif not in_table and i + 1 < len(lines):
            separator = lines[i + 1].strip()
            in_table = "|" in separator and all(
                re.fullmatch(r":?-+:?", cell.strip()) for cell in separator.strip("|").split("|"))
        count = len(line.split())
        words += count
        if not in_table:
            outside += count
    result = f"Approximate counts: {len(lines)} lines, {words} words, {outside} words outside Markdown tables"
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text):
        result += f", {sum(not c.isspace() for c in text)} non-whitespace characters"
    return result


def _write_result(path, text, skipped=()):
    result = "\n".join([f"Wrote {path}", *skipped])
    if Path(path).suffix.lower() in {".md", ".txt"}:
        try:
            result += "\n" + _counts(text)
        except Exception:
            pass  # The write already succeeded. Counts are advisory.
    return result


@tool
def write_file(ctx: Context, path: str, content: str) -> str:
    """Create a text file, replacing any existing one."""
    target = ctx.path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return _write_result(path, content)


_MISSING = object()
MAX_MATCH_LINES = 20


def _match_error(text, old, expected, actual):
    lines = []
    if actual:
        start, line = 0, 1
        for match in islice(re.finditer(re.escape(old), text), MAX_MATCH_LINES):
            line += text.count("\n", start, match.start())
            lines.append(str(line))
            start = match.start()
        if actual > len(lines):
            lines.append(f"{actual - len(lines)} more")
    message = f"expected {expected}, found {actual} matches (lines: {', '.join(lines) or 'none'})"
    if not actual:
        anchor = max(old.split("\n"), key=len)
        source = text.split("\n")
        close = difflib.get_close_matches(anchor, source, n=1, cutoff=0.75)
        if close:
            message += f"; closest line {source.index(close[0]) + 1}: {close[0][:240]!r}"
    return message


@tool
def update_file(ctx: Context, path: str, old: str = _MISSING, new: str = _MISSING,
                count: int = _MISSING, edits: list[dict] = _MISSING) -> str:
    """Replace old with new, or pass edits=[{old,new,count?},...]. Each must match exactly
    count times (default 1, non-overlapping). Later edits see earlier replacements. Skip identical
    pairs in batches. All real edits must succeed and the file must change."""
    if edits is _MISSING:
        edits = [{"old": old, "new": new, "count": 1 if count is _MISSING else count}]
    elif any(v is not _MISSING for v in (old, new, count)) or not isinstance(edits, list) or not edits:
        raise ToolError("invalid_args", "Supply old/new and optional count OR a non-empty edits list.")

    target = ctx.path(path)
    with target.open(encoding="utf-8", newline="") as source:
        original = source.read()
    # read_file shows "\r\n" as "\n", so match in that form and put the file's own endings back.
    crlf = 0 < original.count("\r\n") == original.count("\n")
    if crlf:
        original = original.replace("\r\n", "\n")
    text = original
    errors, skipped = [], []
    for index, edit in enumerate(edits, 1):
        if not isinstance(edit, dict) or edit.keys() - {"old", "new", "count"}:
            errors.append(f"Edit {index}: expected {{old, new, count?}}")
            continue
        old, new, count = edit.get("old"), edit.get("new"), edit.get("count", 1)
        if isinstance(old, str) and isinstance(new, str):
            old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            errors.append(f"Edit {index}: require non-empty old and a new string")
        elif type(count) is not int or count < 1:
            errors.append(f"Edit {index}: count must be a positive integer")
        elif old == new:
            skipped.append(f"Edit {index} skipped: old and new are identical")
        elif (actual := text.count(old)) != count:
            errors.append(f"Edit {index}: " + _match_error(text, old, count, actual))
        else:
            text = text.replace(old, new)
    if errors:
        raise ToolError("invalid_args", "File unchanged.\n" + "\n".join(errors))
    if len(skipped) == len(edits):
        raise ToolError("invalid_args", "All edits have identical old and new text; file unchanged.")
    if text == original:
        raise ToolError("invalid_args", "Edits cancel out; file unchanged.")

    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(text.replace("\n", "\r\n") if crlf else text, encoding="utf-8", newline="")
        shutil.copymode(target, staged)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    return _write_result(path, text, skipped)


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
