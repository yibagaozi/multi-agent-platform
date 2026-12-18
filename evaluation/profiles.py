"""Explicit execution policies; no-search remains a real model run."""
import copy
from orchestrator.budget import GoalPolicy

EXECUTION_PROMPT = '''
Delivery priority: identify the minimum required outputs and write runnable/useful versions
before optional research, extra analyses, decoration or strict word-count polishing. If an
HTML artifact is required, write a usable HTML file early. Never claim a file exists until
it has been written. Gather essential preference questions in one ask_human call. Retain
temporary checks in .validation/ or .scratch/ until delivery; defer optional cleanup.
Use the execution budget displayed each turn. Delegate independent work together; dependent
verification follows the saved implementation. When closing, integrate existing branches,
run one focused check, and call `finish(summary, artifacts, checks, open_issues)` alone with
real saved artifact paths, checks actually run, and any open issues or limitations.
Keep `summary` concise: lead with the outcome, list at most three main deliverables, then one
short check/limitation note. Use Markdown bold and short bullets. Put detailed analysis in the
deliverable files. Never claim unrun checks or omit material failed checks.
'''


def apply_profile(suite, profile='standard', network=None):
    result = copy.deepcopy(suite)
    for scene in result['scenarios']:
        scene['profile'] = profile
        scene['network'] = network or scene.get('network', 'off' if profile == 'classroom' else 'on')
        if scene['network'] not in {'on', 'off'}:
            raise ValueError('network must be on or off')
        settings = scene.setdefault('spec_overrides', {})
        settings.pop('final_response_retries', None)
        for name, value in {'finalize_steps': 4, 'context_chars': 80000 if profile == 'standard' else 16000,
                            'context_mode': 'lazy' if profile == 'standard' else 'excerpt',
                            'completion': 'finish',
                            'tool_result_chars': 1000, 'defer_cleanup': True}.items():
            settings.setdefault(name, value)
        policy = scene.setdefault('goal_policy', {})
        policy.pop('final_response_calls', None)
        policy.setdefault('max_model_calls', 160)
        policy.setdefault('recovery_rounds', 2)
        policy.setdefault('recovery_calls', 20)
        policy.setdefault('recovery_seconds', 120)
        GoalPolicy(**policy)  # Fail before creating workers, not half-way through a run.
    return result
