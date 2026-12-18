"""Git sync, branch save, and subtask handoff helpers for Team."""

from __future__ import annotations

import logging

from .agent import RunResult
from .contracts import RuntimeAPI, ToolResult

log = logging.getLogger(__name__)

# Module B's git tools the team runs on an agent's behalf.
SYNC, MERGE, SUBMIT = "git_sync", "git_merge", "git_submit"

# Stop reasons whose unfinished workspace edits are still saved to the agent's branch.
OUT_OF_BUDGET = frozenset({"deadline", "max_steps", "goal_budget", "goal_deadline", "empty_final", "unverified_finish"})


def clip(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def commit_message(task_id: str, subject: str) -> str:
    """One line for the team repository's log, e.g. `t-1.2: Write textstats/words.py ...`."""
    first = next((line.strip() for line in subject.splitlines() if line.strip()), "work")
    return clip(f"{task_id}: {first}", 72)


def keeps_work(res: RunResult) -> bool:
    """Whether a task's changes go onto the agent's branch when the task ends.

    Finished work is saved. So is work that ran out of time/steps or ended with an
    unverified finish: it is usually most of the task, and the delegator is told it
    is unfinished. A crashed, failed, or stuck run is not saved, so nobody merges
    a broken attempt. Changes left unsaved stay in the workspace and go out with
    the agent's next saved task.
    """
    return res.ok or res.stop_reason in OUT_OF_BUDGET


def git_tool(runtime: RuntimeAPI, agent_id: str, task_id: str, name: str, args: dict) -> ToolResult:
    """Run a git tool through execute_tool so the event log records it under the task."""
    try:
        return runtime.execute_tool(agent_id, task_id, name, args)
    except Exception as exc:  # contract says execute_tool never raises; guard anyway
        log.exception("%s for %s raised", name, agent_id)
        return ToolResult(False, f"{name} raised {exc!r}", "internal_error", 0)


def sync_workspace(runtime: RuntimeAPI, agent_id: str, task_id: str, base: str | None) -> str:
    """Bring main, then `base`'s branch, into the agent's branch.

    Returns a note for the agent's brief about whatever could not be brought in. B undoes
    a merge that conflicts, so the workspace is still the agent's own work either way.
    """
    notes = []
    res = git_tool(runtime, agent_id, task_id, SYNC, {})
    if not res.ok:
        notes.append(f"main could not be brought into your branch ({res.error_type}): {res.output}")
    if base is not None:
        res = git_tool(runtime, agent_id, task_id, MERGE, {"branch": base})
        if not res.ok:
            notes.append(f"{base}'s branch could not be merged into yours ({res.error_type}): {res.output}")
    return "".join(f"\n\nNote: {note}" for note in notes)


def save_workspace(runtime: RuntimeAPI, agent_id: str, task_id: str, subject: str) -> ToolResult:
    """Commit everything in the agent's workspace and push it to the agent's branch."""
    return git_tool(runtime, agent_id, task_id, SUBMIT, {"message": commit_message(task_id, subject)})


def subtask_handoff(agent_id: str, res: RunResult, saved: ToolResult | None) -> str:
    """Describe the final branch save for whoever delegated this work."""
    if saved is None:
        return f"\n\n{agent_id}'s changes from this task were not saved to its branch."
    if not saved.ok:
        return (f"\n\n{agent_id}'s work could not be saved to the team repository "
                f"({saved.error_type}): {saved.output}")
    if not res.ok:
        reason = (f"ran out of {'time' if res.stop_reason == 'deadline' else 'steps'} before finishing"
                  if res.stop_reason in {'max_steps', 'deadline'} else
                  f'stopped before final delivery ({res.stop_reason})')
        return (f"\n\n{agent_id} {reason}. "
                f"Its saved work is on its branch; check it before "
                f'git_merge(branch="{agent_id}").')
    return (f"\n\n{agent_id}'s work is on its branch of the team repository; "
            f'git_merge(branch="{agent_id}") brings it in.')
