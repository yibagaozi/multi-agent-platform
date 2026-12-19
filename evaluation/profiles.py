"""Explicit execution policies; no-search remains a real model run."""
import copy
from orchestrator.budget import GoalPolicy

SHARED_PROMPT = """
Respect the goal and budget. Aim for the middle of length ranges and stay below hard caps. Use the
counts write_file and update_file return: all words outside tables, notes and assumptions included.
If over, cut once in bulk, keeping required facts. To show something works, run each step once on
fresh state, confirm expected outcomes, generate the deliverable from those results and regenerate it
after relevant changes.
Never invent sources. Keep checks in .validation/ or .scratch/ until delivery. Defer optional cleanup.
Report only real files and checks performed. Disclose material failures.
"""

DELEGATION_PROMPT = """
Parallelize independent production work. Fix shared assumptions, data, units and file formats first.
Assign separate files or sections to several teammates in ONE delegate call with self-contained
briefs. Then merge work branches with git_merge(branch="agent-id"). Account for findings by ID.
After fixes, search all delivered files for the claim, including headlines, summaries and tables.
Leave partial fixes open.
"""

LEAD_PROMPT = """
Ask once about consequential open points via ask_human (numbered with defaults). Plan the minimum
outputs. Split work when possible. One small deliverable may stay with you. Save usable files
(including HTML) before optional research or polishing. Check sums and word counts yourself.
For calculations, hard limits, factual claims or software, you must delegate one focused independent
check after integration (kind: "review"), even if you wrote it all yourself. Name files and checks.
The program supplies the request and requester's answers. Address findings, run a quick end-to-end
check, then git_submit and git_publish to main. Summarize the outcome, up to three deliverables and
one check or limitation in short Markdown bullets. Keep detailed analysis in the files.
"""

TEAMMATE_PROMPT = """
Produce your assigned work once. Save a usable version early, check it once and stop polishing
when the brief is met. The lead arranges the independent check. Do not report its absence.
List only limits of your own work in open_issues.
"""


def execution_prompt(*, lead, can_delegate):
    delegation = DELEGATION_PROMPT if lead or can_delegate else ''
    return SHARED_PROMPT + delegation + (LEAD_PROMPT if lead else TEAMMATE_PROMPT)


_LEGACY_SPEC_KEYS = frozenset({
    'final_response_retries', 'context_mode', 'max_repeat_successes', 'tool_result_chars',
})
_LEGACY_POLICY_KEYS = frozenset({'final_response_calls'})


def apply_profile(suite, profile='standard', network=None):
    result = copy.deepcopy(suite)
    for scene in result['scenarios']:
        scene['profile'] = profile
        scene['network'] = network or scene.get('network', 'off' if profile == 'classroom' else 'on')
        if scene['network'] not in {'on', 'off'}:
            raise ValueError('network must be on or off')
        settings = scene.setdefault('spec_overrides', {})
        for key in _LEGACY_SPEC_KEYS:
            settings.pop(key, None)
        for name, value in {'finalize_steps': 4, 'context_chars': 80000 if profile == 'standard' else 24000,
                            'completion': 'finish', 'defer_cleanup': True}.items():
            settings.setdefault(name, value)
        policy = scene.setdefault('goal_policy', {})
        for key in _LEGACY_POLICY_KEYS:
            policy.pop(key, None)
        policy.setdefault('max_model_calls', 160)
        policy.setdefault('recovery_rounds', 2)
        policy.setdefault('recovery_calls', 20)
        policy.setdefault('recovery_seconds', 120)
        GoalPolicy(**policy)  # Fail before creating workers, not half-way through a run.
    return result
