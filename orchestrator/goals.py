"""Goal lifecycle records, gap-driven bounded recovery, verification context, and delivery assembly."""

from __future__ import annotations

import dataclasses

from .agent import RunResult
from .contracts import RuntimeAPI
from .delivery import handoff as delivery_handoff, inventory, primary_files
from .evidence import EvidenceStore
from .handoff import OUT_OF_BUDGET
from .progress import TaskProgress
from .tracing import TraceCallback, emit


def new_goal_record(agent_id: str, text: str, start: float) -> dict:
    return {
        'agent_id': agent_id,
        'text': text,
        'start': start,
        'segments': [],
        'interrupted_subtasks': [],
        'checks': [],
        'result': None,
        'participants': {agent_id},
        'evidence': EvidenceStore(),
    }


def record_segment(goal_data: dict, task_id: str, result: RunResult, on_trace: TraceCallback | None) -> None:
    goal_data['segments'].append(result)
    emit(on_trace, 'goal_segment_finish', goal_data['agent_id'], task_id,
         ok=result.ok, stop_reason=result.stop_reason, steps=result.steps)


def segment_made_progress(
    result: RunResult,
    seg_before: dict | None,
    seg_after: dict | None,
) -> bool:
    """Whether a recovery segment produced any new observable facts.

    New facts mean changed/deleted workspace paths, a passing run_tests, or a branch
    merge. Scripts that only print files (run_python) are not new facts. If none
    happened, another recovery round would end the same way.
    """
    progress = result.progress
    if seg_before is not None and seg_after is not None:
        if seg_before != seg_after:
            return True
    elif progress is not None and (progress.successful_writes or progress.deleted_paths):
        return True
    if any(c.get('ok') and c.get('tool') == 'run_tests' for c in result.tool_checks):
        return True
    if progress is not None and progress.merged_branches:
        return True
    return False


def can_recover(
    goal_data: dict,
    res: RunResult,
    *,
    is_recovery_segment: bool = False,
    seg_before: dict | None = None,
    seg_after: dict | None = None,
) -> bool:
    """Recovery triggers only on OUT_OF_BUDGET (incl. unverified_finish) or generic stuck."""
    if res.ok:
        return False
    if res.stop_reason not in OUT_OF_BUDGET and res.stop_reason != 'stuck':
        return False
    if res.stop_reason == 'stuck':
        prior_stuck = {
            s.error_fingerprint for s in goal_data['segments'][:-1]
            if not s.ok and s.stop_reason == 'stuck' and s.error_fingerprint
        }
        if res.error_fingerprint and res.error_fingerprint in prior_stuck:
            return False
    if is_recovery_segment and not segment_made_progress(res, seg_before, seg_after):
        return False
    return True


def recovery_prompt(
    runtime: RuntimeAPI,
    goal_data: dict,
    task_id: str,
    instruction: str | None = None,
    *,
    completion: str = 'finish',
    reported_issues: list[dict] | None = None,
) -> str:
    """Build a gap-driven recovery brief from the last segment's verification report and TaskProgress."""
    observed = inventory(runtime, goal_data['participants'], goal_data['agent_id'])
    selected, count = primary_files(observed['files'], limit=12)
    files = '\n'.join(f"- {f['agent_id']}/{f['path']}" for f in selected)
    if count > len(selected):
        files += f'\n({count - len(selected)} additional unique paths omitted; inspect workspace if needed.)'

    segments = goal_data['segments']
    previous = segments[-1] if segments else goal_data.get('result')
    progress_list = [s.progress for s in segments if s.progress is not None]
    if not progress_list and previous is not None and previous.progress is not None:
        progress_list = [previous.progress]
    combined = TaskProgress.combine(progress_list) if progress_list else TaskProgress()

    gaps: list[str] = []
    notes = ''
    if previous is not None:
        notes = f'Previous stop: {previous.stop_reason}.\n'
        ver = previous.verification or {}
        hard_fails = ver.get('hard_fails') or []
        if hard_fails:
            gaps.append('Unresolved verification failures: ' + '; '.join(hard_fails))
        if combined.unresolved_failed_edit_paths:
            gaps.append('Unresolved failed edit(s): ' + ', '.join(combined.unresolved_failed_edit_paths))
        elif combined.failed_edits > 0 and not combined.successful_writes:
            err = f' ({combined.last_edit_error[:160]})' if combined.last_edit_error else ''
            gaps.append(f'Unresolved failed edit(s): {combined.failed_edits}{err}')
        tests_check = combined.checks.get('run_tests')
        if tests_check is not None and tests_check.last_ok is False:
            detail = f': {tests_check.last_failure[:200]}' if tests_check.last_failure else ''
            gaps.append(f'Last run_tests failed{detail}')
        unmerged = list(combined.pending_merges)
        if unmerged:
            gaps.append('Unmerged teammate branch(es): ' + ', '.join(unmerged))
        if ver.get('review_findings'):
            notes += 'Previous review findings: ' + '; '.join(ver['review_findings']) + '\n'
        open_issues = ver.get('open_issues') or []
        if open_issues:
            gaps.append('Declared open issues: ' + '; '.join(open_issues))
        if previous.stop_reason == 'stuck':
            fp = previous.error_fingerprint or 'unknown'
            gaps.append(f'Repeated failing call ({fp}): change approach instead of repeating the same failing call')

    interrupted = goal_data.get('interrupted_subtasks', [])
    if interrupted:
        notes += 'Interrupted subtasks (verify before relying on their work):\n'
        notes += '\n'.join(f'- {entry}' for entry in interrupted[-6:]) + '\n'
    if gaps:
        notes += 'Concrete gaps to resolve:\n' + '\n'.join(f'- {g}' for g in gaps) + '\n'
    if reported_issues and completion == 'finish':
        notes += ('Issues teammates reported (fix them first; in finish, start an entry of resolved_issues '
                  'with each fixed ID and an entry of open_issues with each ID left open):\n'
                  + '\n'.join(f"- {item['id']} ({item['from']}): {item['text'][:300]}"
                               for item in reported_issues) + '\n')
    if previous is not None and previous.output:
        notes += f'Previous handoff: {previous.output[:400]}\n'

    return (
        f"Continue the SAME original goal {task_id}.\n"
        f"Original requirements:\n{goal_data['text']}\n\n"
        f"Actual available workspace files (not proof of acceptance):\n{files or '(none observed)'}\n\n"
        + notes
        + (f"Additional human instruction: {instruction}\n" if instruction else '')
        + 'This is bounded recovery, not fresh research. Preserve completed files, resolve the gaps above '
          '(merge saved teammate branches, fix failed edits or failing tests), run one focused check, '
          + ('then call finish with any review_findings (or return a concise final handoff '
             'with exact limitations and saved paths if unable to finish). ' if completion == 'finish' else
             'then reply with a concise final handoff: saved paths, checks run and exact limitations. ')
          + 'Do not delegate, browse, delete, '
          'or push remotely. Do not invent verification or requirements.'
    )


def aggregate_goal_result(
    runtime: RuntimeAPI,
    goal_data: dict,
    task_id: str,
    agent_id: str,
    res: RunResult,
    budget,
) -> tuple[RunResult, list[TaskProgress | None]]:
    segments = goal_data['segments']
    attempt_facts = [segment.progress for segment in segments]
    checks = [check for segment in segments for check in segment.tool_checks] + goal_data['checks']
    res = dataclasses.replace(
        res,
        steps=sum(s.steps for s in segments),
        duration_ms=sum(s.duration_ms for s in segments),
        usage={
            key: sum(s.usage.get(key, 0) for s in segments)
            for key in dict.fromkeys(k for s in segments for k in s.usage)
        },
        new_messages=[m for s in segments for m in s.new_messages],
        tool_checks=checks,
        attempts=[
            {
                'stop_reason': s.stop_reason,
                'ok': s.ok,
                'steps': s.steps,
                'active_ms': s.duration_ms,
                'output': s.output,
                **({'verification': s.verification} if s.verification is not None else {}),
            }
            for s in segments
        ],
    )
    if budget:
        observed = inventory(runtime, goal_data['participants'], agent_id)
        delivery, fallback = delivery_handoff(task_id, res, observed)
        res = dataclasses.replace(
            res,
            delivery=delivery,
            output=res.output + '\n\n' + fallback if res.ok else fallback,
        )
    return res, attempt_facts


def verification_context(before_digest: dict | None, goal_record: dict | None, task_id: str) -> dict:
    if goal_record is not None and '.' not in task_id:
        prior = [s.progress for s in goal_record['segments'] if s.progress is not None]
    else:
        prior = []
    return {'before_digest': before_digest, 'prior_progress': prior, 'unmerged_branches': []}
