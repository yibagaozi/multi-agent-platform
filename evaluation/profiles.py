"""Explicit execution policies; no-search remains a real model run."""
import copy
from orchestrator.budget import GoalPolicy

EXECUTION_PROMPT = '''
Delivery priority: identify the minimum required outputs and write runnable/useful versions
before optional research, extra analyses, decoration or strict word-count polishing. If an
HTML artifact is required, write a usable HTML file early. Never claim a file exists until
it has been written. Gather essential preference questions in one ask_human call. Retain
temporary checks in .validation/ or .scratch/ until delivery; defer optional cleanup.
Use the budget displayed each turn. Parallelize independent production work. For any
independent check, the lead assigns one focused reviewer after the relevant work is saved.
Do not repeat completed checks. Call `finish` alone with saved paths, checks run, your own
open_issues and any review_findings. Account for each teammate issue as resolved or open.
Keep `summary` concise: lead with the outcome, list at most three main deliverables, then one
short check/limitation note. Use Markdown bold and short bullets. Put detailed analysis in the
deliverable files. Never claim unrun checks or omit material failed checks.
'''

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
