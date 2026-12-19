"""Explicit execution policies; no-search remains a real model run."""
import copy
from orchestrator.budget import GoalPolicy

EXECUTION_PROMPT = '''
Use the displayed budget. Save usable required outputs (including HTML) before optional research,
decoration or polishing. Claim only existing files. Batch questions in one ask_human call.
Keep temporary checks in .validation/ or .scratch/ until delivery. Defer optional cleanup.
Parallelize independent production work. Agree on assumptions, data, units and formats, then
assign separate files or sections together in ONE delegate call. Merge before kind="review".
After fixes, search all delivered files for the claim, including headlines, summaries and tables.
Only resolve fully corrected findings. Leave partial fixes open. Call `finish` alone with saved
paths, actual checks, open_issues and review_findings. Account for each teammate issue by ID.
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
