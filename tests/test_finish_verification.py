"""Stage 4 regressions: explicit verified `finish`, text-only nudge/fallback, final_only & raw text mode."""
from __future__ import annotations

from pathlib import Path

import pytest

from evaluation.config import validate_suite
from evaluation.context_replay import pairing_errors
from evaluation.profiles import apply_profile
from orchestrator import Agent, AgentSpec, FINISH, Team
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.contracts import LLMResponse
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, ok, say


def finish_call(summary='Done', artifacts=None, checks=None, open_issues=None, call_id='fin'):
    return call(FINISH, {
        'summary': summary,
        'artifacts': [] if artifacts is None else artifacts,
        'checks': [] if checks is None else checks,
        'open_issues': [] if open_issues is None else open_issues,
    }, call_id=call_id)


def tool_names(request):
    return [t['function']['name'] for t in request['tools'] or []]


def tool_replies(result):
    return [m['content'] for m in result.new_messages if m['role'] == 'tool']


def disk_write(rt, agent_id='dev'):
    def _write(args):
        target = rt.create_sandbox(agent_id).workspace_dir / args['path']
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args['content'], encoding='utf-8')
        return ok(f"Wrote {args['path']}")
    return _write


# --- 1. Hard-fail rules a-d, warnings, unknown, pure-answer, rejection cap ---------------


def test_finish_hard_fail_a_missing_and_traversal_artifact(tmp_path):
    rt = FakeRuntime([
        finish_call('Delivered', artifacts=['missing.py', '../escape.py']),
        call('write_file', {'path': 'real.py', 'content': 'x = 1\n'}),
        finish_call('Delivered real.py', artifacts=['real.py']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev')
    traces = []
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt, on_trace=traces.append).run('t', 'build')
    assert res.ok and res.stop_reason == 'final_answer' and res.output == 'Delivered real.py'
    assert res.verification['status'] == 'verified' and not res.verification['hard_fails']
    first_reply = tool_replies(res)[0]
    assert '[verification_failed]' in first_reply and 'missing.py' in first_reply and '../escape.py' in first_reply
    ver_events = [e for e in traces if e['event'] == 'finish_verification']
    assert len(ver_events) == 2 and not ver_events[0]['accepted'] and ver_events[1]['accepted']


def test_finish_hard_fail_b_r3_s1_2_1_zero_work_claim_rejected(tmp_path):
    """Exact R3 s1-2.1 pattern: 4 failed update_file calls, unchanged files, claims backend.py & frontend.html."""
    rt = FakeRuntime([
        call('update_file', {'path': 'backend.py', 'old': 'x', 'new': 'y'}, call_id='u1'),
        call('update_file', {'path': 'backend.py', 'old': 'a', 'new': 'b'}, call_id='u2'),
        call('update_file', {'path': 'frontend.html', 'old': 'c', 'new': 'd'}, call_id='u3'),
        call('update_file', {'path': 'frontend.html', 'old': 'e', 'new': 'f'}, call_id='u4'),
        finish_call('Updated backend and frontend', artifacts=['backend.py', 'frontend.html']),
        finish_call('Still claiming', artifacts=['backend.py']),
        finish_call('Final unverified claim', artifacts=['backend.py']),
    ], tools=ALL_TOOLS, root=tmp_path, results={'update_file': fail('invalid_args', 'Snippet not found')})
    ws = rt.create_sandbox('dev').workspace_dir
    (ws / 'backend.py').write_text('def main(): pass\n', encoding='utf-8')
    (ws / 'frontend.html').write_text('<html><body>hi</body></html>', encoding='utf-8')

    res = Agent(AgentSpec('dev', 'p', completion='finish', max_repeat_errors=10), rt).run('t', 'extend')
    assert not res.ok and res.stop_reason == 'unverified_finish'
    assert res.verification['status'] == 'unverified'
    assert any('unchanged' in f for f in res.verification['hard_fails'])
    rejected = [r for r in tool_replies(res) if '[verification_failed]' in r]
    assert len(rejected) == 2  # 1st & 2nd rejected; 3rd accepted as unverified_finish


@pytest.mark.parametrize('filename,bad,good,err_fragment', [
    ('app.py', 'def broken(:\n    pass\n', 'def ok():\n    return 1\n', 'syntax error'),
    ('data.json', '{"a": 1,}', '{"a": 1}', 'invalid JSON'),
    ('deck.html', '<!doctype html><html><body>truncated', '<!doctype html><html><body>ok</body></html>', '</html>'),
])
def test_finish_hard_fail_c_syntax_json_and_truncated_html(tmp_path, filename, bad, good, err_fragment):
    rt = FakeRuntime([
        call('write_file', {'path': filename, 'content': bad}),
        finish_call('First try', artifacts=[filename]),
        call('write_file', {'path': filename, 'content': good}),
        finish_call('Fixed', artifacts=[filename]),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'build')
    assert res.ok and res.stop_reason == 'final_answer'
    assert err_fragment in tool_replies(res)[1]


def test_finish_hard_fail_d_failing_check_after_last_edit(tmp_path):
    rt = FakeRuntime([
        call('write_file', {'path': 'app.py', 'content': 'x = 1\n'}),
        call('run_tests', {'path': '.'}),
        finish_call('All good', artifacts=['app.py'], checks=['pytest'], open_issues=[]),
        finish_call('Known test failure', artifacts=['app.py'], checks=['pytest'], open_issues=['1 pytest failure']),
    ], tools=ALL_TOOLS, root=tmp_path, results={'run_tests': fail('runtime_error', '1 failed')})
    rt._results['write_file'] = disk_write(rt, 'dev')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'build')
    assert res.ok and res.stop_reason == 'final_answer'
    assert '[verification_failed]' in tool_replies(res)[2]
    assert 'open_issues is empty' in tool_replies(res)[2]
    assert res.verification['status'] == 'verified'


def test_finish_warnings_placeholders_stale_check_and_unmerged_branch(tmp_path):
    # Subtask writes HTML with placeholder + edits after check; lead doesn't merge dev-1 branch.
    scripts = {
        'pm': [
            call('delegate', {'agent': 'dev-1', 'task': 'build page'}),
            finish_call('Lead delivered without merging', artifacts=[], checks=[], open_issues=[]),
        ],
        'dev-1': [
            call('write_file', {'path': 'page.html', 'content': '<html><body><!-- ARTICLE TITLE GOES HERE --></body></html>'}),
            call('run_python', {'code': 'print("ok")'}),
            call('write_file', {'path': 'page.html', 'content': '<html><body>TODO fill later</body></html>'}),
            finish_call('Draft page', artifacts=['page.html'], checks=['run_python'], open_issues=[]),
        ],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev-1')
    team = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'})
    res = team.assign('Build page')
    assert res.ok and res.stop_reason == 'final_answer'
    assert any('unmerged teammate branch' in w and 'dev-1' in w for w in res.verification['warnings'])
    # Check subtask [facts] header received by pm carries verification warnings
    delegate_reply = next(m['content'] for m in res.new_messages if m['role'] == 'tool')
    assert delegate_reply.startswith('[facts] dev-1')
    assert 'finish: verified' in delegate_reply and 'placeholder in page.html' in delegate_reply
    # Goal delivery handoff carries verification
    assert res.delivery['verification']['status'] == 'verified'
    assert '完成校验：verified' in res.output


def test_finish_unknown_when_workspace_digest_unavailable(tmp_path, monkeypatch):
    import orchestrator.finish as finish_mod
    monkeypatch.setattr(finish_mod, 'workspace_digest', lambda *a, **k: None)
    rt = FakeRuntime([
        call('write_file', {'path': 'a.txt', 'content': 'hello'}),
        finish_call('Done', artifacts=['a.txt']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'write')
    assert res.ok and res.verification['status'] == 'verified'
    assert any('workspace diff unavailable' in u for u in res.verification['unknowns'])


def test_finish_pure_answer_accepted_without_artifacts(tmp_path):
    rt = FakeRuntime([finish_call('A list is mutable; a tuple is immutable.', artifacts=[])],
                     tools=ALL_TOOLS, root=tmp_path)
    res = Agent(AgentSpec('pm', 'p', completion='finish'), rt).run('t', 'Explain list vs tuple')
    assert res.ok and res.stop_reason == 'final_answer'
    assert res.verification['status'] == 'verified' and not res.verification['hard_fails']


# --- 2. Mixed batch rejection & pairing --------------------------------------------------


def test_finish_mixed_in_batch_is_rejected_and_pairing_holds(tmp_path):
    mixed = LLMResponse(None, tool_calls=[
        {'id': 'w1', 'name': 'write_file', 'args': {'path': 'a.txt', 'content': 'hi'}},
        {'id': 'f1', 'name': FINISH, 'args': {'summary': 'done', 'artifacts': ['a.txt'], 'checks': [], 'open_issues': []}},
    ])
    rt = FakeRuntime([mixed, finish_call('Now alone', artifacts=['a.txt'])], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'write')
    assert res.ok and len(rt.tool_calls) == 1
    assert 'Call `finish` alone' in tool_replies(res)[1]
    assert not pairing_errors(rt.chat_calls[-1]['messages'])


# --- 3. Text-only replies, ask_pm consultation, prose-question redirect ------------------


def test_text_only_nudge_then_verified_fallback_and_unverified_on_failed_check(tmp_path):
    # First text reply nudges; second consecutive text reply runs verification -> passes for pure answer.
    rt = FakeRuntime([say('Here is my answer.'), say('Final plain answer.')], tools=ALL_TOOLS, root=tmp_path)
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'explain')
    assert res.ok and res.stop_reason == 'final_answer' and res.output == 'Final plain answer.'
    assert 'call finish(...)' in rt.chat_calls[1]['messages'][-1]['content']
    assert res.verification['source'] == 'text_fallback'

    # With a failing run_tests and no open_issues, 2nd text reply gets one rejection nudge with the
    # failure; a 3rd text reply ends as unverified_finish (while calling finish with open_issues passes).
    rt2 = FakeRuntime([call('run_tests', {'path': '.'}), say('Looks done'), say('Still done'), say('Still done')],
                      tools=ALL_TOOLS, root=tmp_path, results={'run_tests': fail('runtime_error', 'boom')})
    res2 = Agent(AgentSpec('dev', 'p', completion='finish'), rt2).run('t', 'test')
    assert not res2.ok and res2.stop_reason == 'unverified_finish'
    assert 'run_tests' in rt2.chat_calls[3]['messages'][-1]['content']
    assert res2.verification['source'] == 'text_fallback' and res2.verification['hard_fails']

    rt3 = FakeRuntime([
        call('run_tests', {'path': '.'}), say('Looks done'), say('Still done'),
        finish_call('Tests failing', artifacts=[], checks=['pytest'], open_issues=['boom']),
    ], tools=ALL_TOOLS, root=tmp_path, results={'run_tests': fail('runtime_error', 'boom')})
    res3 = Agent(AgentSpec('dev', 'p', completion='finish'), rt3).run('t', 'test')
    assert res3.ok and res3.stop_reason == 'final_answer'


def test_finish_mode_ask_pm_consultation_uses_text_and_hides_finish(tmp_path):
    rt = FakeRuntime([
        call('delegate', {'agent': 'dev-1', 'task': 'build'}),
        call('ask_pm', {'question': 'Which port?'}),
        say('Use port 8080.'),  # pm consultation answers in plain text without calling finish
        finish_call('Built on 8080', artifacts=[]),
        finish_call('All done', artifacts=[]),
    ], tools=ALL_TOOLS, root=tmp_path)
    team = Team(rt, spec_overrides={'completion': 'finish'})
    res = team.assign('build')
    assert res.ok and FINISH not in tool_names(rt.chat_calls[2])


def test_finish_mode_preserves_prose_question_redirect(tmp_path):
    budget = GoalBudget(GoalPolicy(), 'lead')
    prose = "Which dataset should we use? Please confirm before I proceed."
    rt = FakeRuntime([
        say(prose),
        call('ask_human', {'question': 'Which dataset?'}),
        finish_call('Used dataset A', artifacts=[]),
    ], tools=ALL_TOOLS, root=tmp_path)
    agent = Agent(AgentSpec('lead', 'p', completion='finish'), rt, budget_provider=lambda _: budget)
    pause = agent.run('g', 'analyze')
    assert pause.waiting_for_human and 'use ask_human now' in rt.chat_calls[1]['messages'][-1]['content']
    assert agent.resume(pause.suspension, answer='Dataset A').ok


# --- 4. final_only offers only finish; empty/text -> program handoff -> recovery ---------


@pytest.mark.parametrize('reply', [LLMResponse(content=''), say('plain text without finish')])
@pytest.mark.parametrize('local', [True, False])
def test_final_only_offers_only_finish_and_non_finish_triggers_recovery(tmp_path, reply, local):
    rt = FakeRuntime([
        reply,
        call('write_file', {'path': 'out.txt', 'content': 'saved'}),
        finish_call('Recovered and delivered', artifacts=['out.txt']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'pm')
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=10 if local else 1, reserve_calls=0, recovery_rounds=1, recovery_calls=3),
        spec_overrides={'max_steps': 1 if local else 5, 'finalize_steps': 1, 'completion': 'finish'},
    )
    res = team.assign('Deliver out.txt')
    assert tool_names(rt.chat_calls[0]) == [FINISH]
    assert res.ok and len(res.attempts) == 2
    assert res.attempts[0]['stop_reason'] == ('max_steps' if local else 'goal_budget')
    assert '程序交付摘要' in res.attempts[0]['output']
    assert (tmp_path / 'pm/workspace/out.txt').read_text() == 'saved'


def test_unverified_finish_is_recoverable_and_keeps_work_on_branch(tmp_path):
    rt = FakeRuntime([
        call('write_file', {'path': 'bad.py', 'content': 'def broken(:\n'}),
        finish_call('Broken', artifacts=['bad.py']),  # 1st reject
        finish_call('Still broken', artifacts=['bad.py']),  # 2nd reject
        finish_call('Giving up broken', artifacts=['bad.py']),  # 3rd -> unverified_finish
        call('write_file', {'path': 'bad.py', 'content': 'def fixed():\n    return 1\n'}),
        finish_call('Fixed in recovery', artifacts=['bad.py']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'pm')
    team = Team(
        rt,
        goal_policy=GoalPolicy(recovery_rounds=1, recovery_calls=4),
        spec_overrides={'completion': 'finish'},
    )
    res = team.assign('Write bad.py')
    assert res.ok and len(res.attempts) == 2
    assert res.attempts[0]['stop_reason'] == 'unverified_finish'
    assert 'Unresolved verification failures' in rt.chat_calls[4]['messages'][-1]['content']


# --- 5. Raw text mode & config/profile validation ----------------------------------------


def test_raw_text_mode_is_simple_loop_without_intent_heuristics():
    rt = FakeRuntime([say('Let me start by reading the file.')])
    res = Agent(AgentSpec('a', 'p'), rt).run('t', 'inspect')
    assert res.ok and res.stop_reason == 'final_answer' and res.steps == 1

    rt2 = FakeRuntime([LLMResponse(content=''), LLMResponse(content='')])
    res2 = Agent(AgentSpec('a', 'p'), rt2).run('t', 'inspect')
    assert not res2.ok and res2.stop_reason == 'llm_error' and res2.steps == 2


def test_completion_profile_and_legacy_config_compatibility():
    suite = {'version': 1, 'scenarios': [{
        'id': 's', 'lead': 'a', 'members': [{'id': 'a', 'prompt': 'p'}],
        'spec_overrides': {'final_response_retries': 1},
        'goal_policy': {'max_model_calls': 20, 'final_response_calls': 1},
        'tasks': [{'id': 't', 'prompt': 'task'}],
    }]}
    validated = validate_suite(suite)
    assert 'final_response_retries' not in validated['scenarios'][0]['spec_overrides']
    assert 'final_response_calls' not in validated['scenarios'][0]['goal_policy']
    for profile in ('standard', 'classroom'):
        scene = apply_profile(validated, profile)['scenarios'][0]
        assert scene['spec_overrides']['completion'] == 'finish'
    for bad in (None, 1, 'auto'):
        with pytest.raises(ValueError, match='completion'):
            AgentSpec('a', 'p', completion=bad)
        bad_suite = {'version': 1, 'scenarios': [{
            'id': 's', 'lead': 'a', 'members': [{'id': 'a', 'prompt': 'p'}],
            'spec_overrides': {'completion': bad},
            'tasks': [{'id': 't', 'prompt': 'task'}],
        }]}
        with pytest.raises(ValueError, match='completion'):
            validate_suite(bad_suite)


# --- 6. Independent review probe scenarios (B1, B2, N1-N7) -------------------------------


def test_b1a_probe1_r3_pattern_via_prose_text_fallback_is_unverified(tmp_path):
    rt = FakeRuntime([
        call('update_file', {'path': 'backend.py', 'old': 'x', 'new': 'y'}, call_id='u1'),
        call('update_file', {'path': 'backend.py', 'old': 'a', 'new': 'b'}, call_id='u2'),
        say('I updated backend.py and all tests pass.'),
        say('I updated backend.py and all tests pass.'),
        say('I updated backend.py and all tests pass.'),
    ], tools=ALL_TOOLS, root=tmp_path, results={'update_file': fail('invalid_args', 'Snippet not found')})
    (rt.create_sandbox('dev').workspace_dir / 'backend.py').write_text('def main(): pass\n')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'extend')
    assert not res.ok and res.stop_reason == 'unverified_finish'
    assert res.verification['status'] == 'unverified'
    assert any('unresolved failed edit' in f for f in res.verification['hard_fails'])
    assert 'Finish rejected' in rt.chat_calls[-1]['messages'][-1]['content']


def test_b1b_probe2_empty_artifacts_with_failed_edit_and_unrun_checks(tmp_path):
    # Empty open_issues -> rejected; honest open_issues -> accepted with warnings.
    rt = FakeRuntime([
        call('update_file', {'path': 'backend.py', 'old': 'x', 'new': 'y'}, call_id='u1'),
        finish_call('Implemented backend.py; pytest 12 passed', artifacts=[], checks=['pytest -q: 12 passed']),
        finish_call('Could not edit backend.py', artifacts=[], checks=['pytest -q: 12 passed'],
                    open_issues=['update_file failed: snippet not found']),
    ], tools=ALL_TOOLS, root=tmp_path, results={'update_file': fail('invalid_args', 'Snippet not found')})
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'extend')
    assert res.ok and res.stop_reason == 'final_answer'
    assert '[verification_failed]' in tool_replies(res)[1]
    assert any('no run_tests/run_python' in w for w in res.verification['warnings'])
    assert any('unresolved failed edit' in w for w in res.verification['warnings'])


def test_b1c_probe3_incidental_write_does_not_defeat_per_artifact_rule_b(tmp_path):
    rt = FakeRuntime([
        call('update_file', {'path': 'backend.py', 'old': 'x', 'new': 'y'}, call_id='u1'),
        call('write_file', {'path': 'NOTES.md', 'content': 'notes'}, call_id='w1'),
        finish_call('Updated backend.py', artifacts=['backend.py']),
        finish_call('Updated notes only', artifacts=['NOTES.md'], open_issues=['backend.py edit failed']),
    ], tools=ALL_TOOLS, root=tmp_path, results={'update_file': fail('invalid_args', 'Snippet not found')})
    rt._results['write_file'] = disk_write(rt)
    (rt.create_sandbox('dev').workspace_dir / 'backend.py').write_text('def main(): pass\n')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'extend')
    assert res.ok and '[verification_failed]' in tool_replies(res)[2]
    assert 'backend.py' in tool_replies(res)[2]


def test_b2_n2_probe4_jinja_html_fragment_and_directory_artifact_pass(tmp_path):
    rt = FakeRuntime([
        call('write_file', {'path': 'templates/index.html',
                            'content': '{% extends "base.html" %}{% block body %}<h1>Hi</h1>{% endblock %}'},
             call_id='w1'),
        finish_call('Added page', artifacts=['templates/index.html', 'templates/']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt)
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'page')
    assert res.ok and res.stop_reason == 'final_answer'
    assert not res.verification['hard_fails']
    assert any('directory' in w and 'templates' in w for w in res.verification['warnings'])


def test_b2_n3_probe5_jsonc_and_preexisting_untouched_syntax_warning(tmp_path):
    # Changed tsconfig.json with comments -> hard fail; pre-existing untouched broken files -> warning only.
    rt = FakeRuntime([
        call('write_file', {'path': 'tsconfig.json',
                            'content': '{\n // strict\n "compilerOptions": {"strict": true}\n}'}, call_id='w1'),
        finish_call('cfg', artifacts=['tsconfig.json']),
        call('write_file', {'path': 'tsconfig.json',
                            'content': '{"compilerOptions": {"strict": true}}'}, call_id='w2'),
        finish_call('cfg fixed', artifacts=['tsconfig.json', 'legacy.json', 'legacy.py']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt)
    ws = rt.create_sandbox('dev').workspace_dir
    (ws / 'legacy.json').write_text('{\n // pre-existing comment\n "a": 1\n}')
    (ws / 'legacy.py').write_text('def old_broken(:\n')
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'cfg')
    assert res.ok and '[verification_failed]' in tool_replies(res)[1]
    assert any('invalid JSON in legacy.json' in w for w in res.verification['warnings'])
    assert any('syntax error in legacy.py' in w for w in res.verification['warnings'])


def test_n1_probe6_exploratory_run_python_failure_after_passing_run_tests_warns_only(tmp_path):
    rt = FakeRuntime([
        call('write_file', {'path': 'a.py', 'content': 'x=1\n'}, call_id='w1'),
        call('run_tests', {}, call_id='t1'),
        call('run_python', {'code': 'import a; a.y'}, call_id='p1'),
        say('Done: a.py defines x.'),
        say('Done: a.py defines x.'),
    ], tools=ALL_TOOLS, root=tmp_path, results={'run_python': fail('runtime_error', 'AttributeError')})
    rt._results['write_file'] = disk_write(rt)
    res = Agent(AgentSpec('dev', 'p', completion='finish'), rt).run('t', 'x')
    assert res.ok and res.stop_reason == 'final_answer'
    assert not res.verification['hard_fails']
    assert any('run_python' in w for w in res.verification['warnings'])


def test_n4_three_identical_invalid_finish_calls_end_as_unverified_not_stuck(tmp_path):
    bad = call(FINISH, {'summary': ''}, call_id='f')
    rt = FakeRuntime([
        call('write_file', {'path': 'work.txt', 'content': 'keep me'}),
        bad, bad, bad,
        finish_call('Recovered', artifacts=['work.txt']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'pm')
    team = Team(rt, goal_policy=GoalPolicy(recovery_rounds=1, recovery_calls=3),
                spec_overrides={'completion': 'finish', 'max_repeat_errors': 3})
    res = team.assign('write')
    assert res.ok and res.attempts[0]['stop_reason'] == 'unverified_finish'
    assert (tmp_path / 'pm/workspace/work.txt').read_text() == 'keep me'

    # 3rd invalid finish inside a mixed batch must still drain sibling tool calls so pairing stays valid.
    mixed_3rd = LLMResponse(None, tool_calls=[
        {'id': 'f3', 'name': FINISH, 'args': {'summary': ''}},
        {'id': 'r1', 'name': 'read_file', 'args': {'path': 'work.txt'}},
    ])
    rt2 = FakeRuntime([bad, bad, mixed_3rd], tools=ALL_TOOLS, root=tmp_path)
    res2 = Agent(AgentSpec('dev', 'p', max_steps=6, completion='finish', max_repeat_errors=3), rt2).run('t', 'go')
    assert not res2.ok and res2.stop_reason == 'unverified_finish'
    assert not pairing_errors(res2.new_messages)


def test_n1_pre_edit_failed_run_python_cleared_by_edit_and_passing_run_tests(tmp_path):
    rt = FakeRuntime([
        call('run_python', {'code': '1/0'}),
        call('write_file', {'path': 'a.py', 'content': 'x = 1\n'}),
        call('run_tests', {'path': '.'}),
        finish_call('Fixed and tested', artifacts=['a.py'], checks=['run_tests: passed']),
    ], tools=ALL_TOOLS, root=tmp_path)
    rt._results['run_python'] = fail('ZeroDivisionError', 'command_failed')
    rt._results['write_file'] = disk_write(rt, 'dev')
    rt._results['run_tests'] = ok('1 passed')
    res = Agent(AgentSpec('dev', 'p', max_steps=6, completion='finish'), rt).run('t', 'fix')
    assert res.ok and res.verification['status'] == 'verified'
    assert not any('run_python' in w for w in res.verification['warnings'])


def test_n5_final_only_mixed_and_invalid_and_non_finish_calls_return_program_handoff(tmp_path):
    mixed = LLMResponse(None, tool_calls=[
        {'id': 'w1', 'name': 'write_file', 'args': {'path': 'a.txt', 'content': 'no'}},
        {'id': 'f1', 'name': FINISH, 'args': {'summary': 'done', 'artifacts': [], 'checks': [], 'open_issues': []}},
    ])
    for bad_reply in [mixed, call(FINISH, {'summary': ''}), call('write_file', {'path': 'a.txt', 'content': 'no'})]:
        rt = FakeRuntime([bad_reply], tools=ALL_TOOLS, root=tmp_path)
        res = Agent(AgentSpec('dev', 'p', max_steps=1, finalize_steps=1, completion='finish'), rt).run('t', 'go')
        assert not res.ok and res.stop_reason == 'max_steps'
        assert '程序交付摘要' in res.output and res.delivery.get('source') == 'program'
        assert not pairing_errors(res.new_messages)


def test_n6_per_subtask_merge_tracking_and_origin_prefix_normalization(tmp_path):
    # First subtask merged via origin/dev-1 clears pending; second subtask to dev-1 re-marks dev-1 unmerged.
    scripts = {
        'pm': [
            call('delegate', {'agent': 'dev-1', 'task': 'step 1'}),
            call('git_merge', {'branch': 'origin/dev-1'}),
            call('delegate', {'agent': 'dev-1', 'task': 'step 2'}),
            finish_call('Done without merging step 2', artifacts=[]),
        ],
        'dev-1': [
            finish_call('step 1 done', artifacts=[]),
            finish_call('step 2 done', artifacts=[]),
        ],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'}).assign('build')
    assert res.ok and any('dev-1' in w for w in res.verification['warnings'])

    # Merging origin/dev-1 after step 2 clears the warning.
    scripts2 = {
        'pm': [
            call('delegate', {'agent': 'dev-1', 'task': 'step 1'}),
            call('git_merge', {'branch': 'origin/dev-1'}),
            finish_call('All merged', artifacts=[]),
        ],
        'dev-1': [finish_call('step 1 done', artifacts=[])],
    }
    rt2 = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts2, root=tmp_path)
    res2 = Team(rt2, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'}).assign('build')
    assert res2.ok and not any('unmerged' in w for w in res2.verification['warnings'])


def test_n7_partial_delegate_counts_as_recorded_work(tmp_path):
    # dev-1 succeeds and writes a.py; dev-2 fails (max_steps) -> delegate ToolResult has ok=False,
    # yet lead's TaskProgress must still record had_delegate_or_merge=True.
    scripts = {
        'pm': [
            call('delegate', {'assignments': [{'agent': 'dev-1', 'task': 'write a'}, {'agent': 'dev-2', 'task': 'write b'}]}),
            finish_call('Partial delivery', artifacts=['a.py'], open_issues=['dev-2 timed out']),
        ],
        'dev-1': [
            call('write_file', {'path': 'a.py', 'content': 'x = 1\n'}),
            finish_call('wrote a.py', artifacts=['a.py']),
        ],
        'dev-2': [call('read_file', {'path': 'a.py'})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    rt._results['write_file'] = disk_write(rt, 'dev-1')
    # Mirror a.py in pm workspace as if synced/available, without pm writing it directly.
    (rt.create_sandbox('pm').workspace_dir / 'a.py').write_text('x = 1\n')
    team = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'})
    team.members['dev-2'].agent.spec.max_steps = 1
    res = team.assign('build both')
    assert res.ok and res.progress.had_delegate_or_merge
    assert not res.verification['hard_fails']


# --- Teammate-reported issues must be accounted for before delivery ----------------------


def _review_team(tmp_path, lead_script):
    scripts = {
        'pm': [call('delegate', {'assignments': [{'agent': 'dev-1', 'task': 'check the figures'}]}), *lead_script],
        'dev-1': [call(FINISH, {'summary': 'Figures checked', 'artifacts': [], 'checks': [],
                                'open_issues': ['Section 1 claim about index holdings is unsourced']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    return rt, Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'})


def test_reported_issue_must_be_resolved_or_left_open_before_delivery(tmp_path):
    fixed = call(FINISH, {'summary': 'Delivered', 'artifacts': [], 'checks': [], 'open_issues': [],
                          'resolved_issues': ['R1: removed the unsourced holdings claim']}, call_id='fin2')
    rt, team = _review_team(tmp_path, [finish_call('Delivered'), fixed])
    res = team.assign('Write the proposal')
    lead = [c for c in rt.chat_calls if c['agent_id'] == 'pm']
    handback = next(m['content'] for m in lead[1]['messages'] if m['role'] == 'tool')
    assert 'R1 (dev-1): Section 1 claim about index holdings is unsourced' in handback
    rejection = [m['content'] for m in lead[2]['messages'] if m['role'] == 'tool'][-1]
    assert 'Finish rejected' in rejection and 'R1' in rejection
    assert res.ok and res.verification['status'] == 'verified'
    assert res.verification['resolved_issues'] == ['R1: removed the unsourced holdings claim']


def test_reported_issue_named_in_open_issues_is_accepted(tmp_path):
    rt, team = _review_team(tmp_path, [finish_call('Delivered', open_issues=['R1: no source given; kept as an assumption'])])
    res = team.assign('Write the proposal')
    assert res.ok and res.verification['status'] == 'verified'
    assert len([c for c in rt.chat_calls if c['agent_id'] == 'pm']) == 2


def test_unaccounted_issue_is_carried_into_the_delivery_when_no_retry_is_left(tmp_path):
    rt, team = _review_team(tmp_path, [finish_call('Delivered', call_id=f'f{i}') for i in range(3)])
    res = team.assign('Write the proposal')
    assert res.ok and res.verification['status'] == 'verified'
    assert any(issue.startswith('R1 (reported by dev-1, not addressed') for issue in res.verification['open_issues'])
    assert 'not addressed before delivery' in res.output and 'index holdings' in res.output


def test_issue_ids_count_only_at_the_start_of_an_entry():
    from orchestrator.finish import named_issue_ids
    assert named_issue_ids(['R2: kept R1 wording']) == {'R2'}
    assert named_issue_ids(['Cloudflare R2 bucket unavailable']) == set()
    assert named_issue_ids(['R1已修复', 'R3, R4 - both sourced', '[R5] left open']) == {'R1', 'R3', 'R4', 'R5'}
    assert named_issue_ids(['R10: fixed']) == {'R10'}


def test_last_call_finish_missing_a_reported_issue_is_delivered_with_it_carried(tmp_path):
    # Two calls only: the lead's finish on its last call cannot be rejected and retried.
    scripts = {
        'pm': [call('delegate', {'assignments': [{'agent': 'dev-1', 'task': 'check the figures'}]}),
               finish_call('Delivered')],
        'dev-1': [call(FINISH, {'summary': 'Figures checked', 'artifacts': [], 'checks': [],
                                'open_issues': ['Section 1 claim about index holdings is unsourced']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    team = Team(rt, spec_overrides={'completion': 'finish', 'max_steps': 2})
    res = team.assign('Write the proposal')
    assert res.stop_reason == 'final_answer'
    assert any(issue.startswith('R1 (reported by dev-1') for issue in res.verification['open_issues'])
    assert res.outstanding_issues == []


def test_issues_a_stopped_teammate_never_handled_reach_the_lead(tmp_path):
    # pm -> qa -> dev-1: dev-1 reports an issue, qa runs out of steps without finishing.
    scripts = {
        'pm': [call('delegate', {'assignments': [{'agent': 'qa', 'task': 'review the release'}]}),
               finish_call('Delivered', open_issues=['R2: dev-1 finding still open', 'R1: qa stopped early'])],
        'qa': [call('delegate', {'assignments': [{'agent': 'dev-1', 'task': 'check the figures'}]}),
               call('read_file', {'path': 'a.txt'}), call('read_file', {'path': 'b.txt'})],
        'dev-1': [call(FINISH, {'summary': 'Figures checked', 'artifacts': [], 'checks': [],
                                'open_issues': ['Section 1 claim about index holdings is unsourced']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    team = Team(rt, subtask_retries=0, spec_overrides={'completion': 'finish', 'max_steps': 3})
    res = team.assign('Ship the release')
    lead = [c for c in rt.chat_calls if c['agent_id'] == 'pm']
    handback = next(m['content'] for m in lead[1]['messages'] if m['role'] == 'tool')
    assert 'R1 (dev-1 via qa): Section 1 claim about index holdings is unsourced' in handback
    assert res.ok and res.verification['status'] == 'verified'


def test_program_handoff_lists_issues_no_finish_accounted_for(tmp_path):
    from orchestrator.agent import RunResult
    from orchestrator.delivery import handoff
    res = RunResult(ok=False, stop_reason='max_steps', output='', steps=3, duration_ms=0, usage={},
                    verification={'status': 'unverified', 'open_issues': ['R2: tests still flaky']},
                    outstanding_issues=[{'id': 'R1', 'from': 'qa', 'text': 'claim is unsourced'}])
    observed = {'files': [], 'truncated': False, 'errors': []}
    data, text = handoff('t1', res, observed)
    assert 'R2: tests still flaky' in text and 'R1（qa）：claim is unsourced' in text
    assert data['outstanding_issues'][0]['id'] == 'R1'


def test_review_findings_are_asked_for_but_tolerated_when_missing():
    from orchestrator.finish import FINISH_SCHEMA, parse_finish_args

    schema = FINISH_SCHEMA['function']['parameters']
    assert 'review_findings' in schema['required']
    assert schema['properties']['review_findings']['items'] == {'type': 'string'}
    parsed, err = parse_finish_args({'summary': 'ok'})
    assert err is None and parsed['review_findings'] == []
    parsed, err = parse_finish_args({'summary': 'ok', 'review_findings': ['  defect  ', '  ']})
    assert err is None and parsed['review_findings'] == ['defect']
    for invalid in ('one string', [123]):
        parsed, err = parse_finish_args({'summary': 'ok', 'review_findings': invalid})
        assert parsed is None and 'review_findings' in err


def test_review_findings_numbered_without_limits_and_missing_one_rejected(tmp_path):
    findings = [f'Section {i} lacks support' for i in range(1, 17)]
    limits = ['No interviews', 'No archive access', 'No translation checked']
    answers = [f'R{i}: added source' for i in range(1, 17)]
    scripts = {
        'pm': [call('delegate', {'agent': 'dev-1', 'task': 'check claims'}),
               call(FINISH, {'summary': 'done', 'resolved_issues': answers[:3] + answers[4:]}),
               call(FINISH, {'summary': 'done', 'resolved_issues': answers})],
        'dev-1': [call(FINISH, {'summary': 'reviewed', 'review_findings': findings, 'open_issues': limits})],
    }
    traces = []
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'},
               on_trace=traces.append).assign('prepare report')
    handback, rejection = tool_replies(res)[:2]
    assert handback.count('(dev-1):') == 16
    for i, finding in enumerate(findings, 1):
        assert f'R{i} (dev-1): {finding}' in handback
    assert 'no accounting needed' in handback and all(limit in handback for limit in limits)
    assert 'No visible deliverable' not in handback and 'changed: none' in handback
    assert 'fix each one' in handback and 'targeted edits' in handback
    assert 'R4 (dev-1)' in rejection and 'R17' not in rejection
    assert res.ok and res.verification['open_issues'] == []
    review = next(e for e in traces if e['event'] == 'finish_verification' and e['agent_id'] == 'dev-1')
    assert review['report']['review_findings'] == findings and review['report']['open_issues'] == limits


def test_parallel_review_prioritizes_findings_and_preserves_legacy_per_teammate(tmp_path):
    jobs = [{'agent': f'dev-{i}', 'task': 'check'} for i in range(1, 4)]
    scripts = {
        'pm': [call('delegate', {'assignments': jobs}), finish_call(open_issues=['R1, R2: deferred'])],
        'dev-1': [finish_call(open_issues=['R6: legacy problem'])],
        'dev-2': [call(FINISH, {'summary': 'checked', 'review_findings': ['[R13b] — new problem'],
                                'open_issues': ['incomplete coverage']})],
        'dev-3': [call(FINISH, {'summary': 'clean', 'review_findings': [], 'open_issues': []})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'}).assign('review')
    handback = tool_replies(res)[0]
    assert 'R1 (dev-2): new problem' in handback and 'R2 (dev-1): legacy problem' in handback
    assert 'incomplete coverage' in handback and 'No visible deliverable' not in handback
    assert res.ok and len(rt.chat_calls) == 5


def test_nested_reviewer_returns_own_findings_after_accounting_for_child(tmp_path):
    scripts = {
        'pm': [call('delegate', {'agent': 'qa', 'task': 'review'}), finish_call(open_issues=['R1: deferred'])],
        'qa': [call('delegate', {'agent': 'dev-1', 'task': 'check'}),
               call(FINISH, {'summary': 'checked', 'review_findings': ['D1: broken link'],
                             'resolved_issues': ['R1: corrected value'], 'open_issues': ['offline only']})],
        'dev-1': [call(FINISH, {'summary': 'checked', 'review_findings': ['E4: wrong value']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, spec_overrides={'completion': 'finish'}).assign('review')
    handback = tool_replies(res)[0]
    assert res.ok and 'R1 (qa): D1: broken link' in handback and 'offline only' in handback
    assert 'R2 (qa)' not in handback and 'wrong value' not in handback


@pytest.mark.parametrize('entry, expected', [
    ('R2 bucket', 'R2 bucket'), ('E4: unsupported', 'E4: unsupported'), ('D1: unsafe', 'D1: unsafe'),
    ('R12a: miscount', 'miscount'), ('[R4] mismatch', 'mismatch'), ('(R3) – incorrect', 'incorrect'),
    ('R5：缺失', '缺失'), ('R4 - fix', 'fix'), ('See R1: source', 'See R1: source'),
    ('R1 (blocker): no source', '(blocker): no source'), ('R3 (should-fix): x', '(should-fix): x'),
    ('R1–R5 (SHOULD-FIX) remain', 'R1–R5 (SHOULD-FIX) remain'), ('R1 – R5 remain', 'R1 – R5 remain'),
    ('R2.5 API change', 'R2.5 API change'), ('R2-backed storage', 'R2-backed storage'),
    ('R2 (us-east): bucket missing', 'R2 (us-east): bucket missing'),
])
def test_local_review_labels_only(entry, expected):
    from orchestrator.team import _LOCAL_ISSUE_LABEL
    assert _LOCAL_ISSUE_LABEL.sub('', entry) == expected


def test_top_level_review_findings_survive_delivery_and_recovery(tmp_path):
    from orchestrator.goals import new_goal_record, recovery_prompt

    findings = [f'Issue in paragraph {i}' for i in range(16)]
    rt = FakeRuntime([call(FINISH, {'summary': 'checked', 'review_findings': findings,
                                    'open_issues': ['offline']})], tools=ALL_TOOLS, root=tmp_path)
    res = Team(rt, goal_policy=GoalPolicy(), spec_overrides={'completion': 'finish'}).assign('review')
    assert res.delivery['verification']['review_findings'] == findings
    goal = new_goal_record('pm', 'review', 0)
    goal['segments'].append(res)
    prompt = recovery_prompt(rt, goal, 't1')
    assert all(item in res.output and item in prompt for item in findings + ['offline'])


def test_nested_review_last_call_keeps_unaccounted_child_finding_numbered(tmp_path):
    scripts = {
        'pm': [call('delegate', {'agent': 'qa', 'task': 'review'}),
               finish_call(open_issues=['R1, R2: deferred'])],
        'qa': [call('delegate', {'agent': 'dev-1', 'task': 'check'}),
               call(FINISH, {'summary': 'reviewed', 'review_findings': ['wrong total'],
                             'open_issues': ['no source access']})],
        'dev-1': [call(FINISH, {'summary': 'checked', 'review_findings': ['missing citation']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, spec_overrides={'completion': 'finish', 'max_steps': 2}).assign('review')
    handback = tool_replies(res)[0]
    assert res.ok and 'R1 (qa): wrong total' in handback and 'R2 (qa): (reported by dev-1, not addressed before delivery): missing citation' in handback
    assert 'no source access' in handback and 'R3 (' not in handback


def test_child_finding_a_reviewer_leaves_open_is_still_numbered_for_the_lead(tmp_path):
    # qa cannot fix dev-1's finding, so it leaves R1 open next to its own finding and a real limit.
    scripts = {
        'pm': [call('delegate', {'agent': 'qa', 'task': 'review'}), finish_call(open_issues=['R1, R2: deferred'])],
        'qa': [call('delegate', {'agent': 'dev-1', 'task': 'check'}),
               call(FINISH, {'summary': 'checked', 'review_findings': ['D1: broken link'],
                             'open_issues': ['R1: wrong value, the author must fix it', 'offline only']})],
        'dev-1': [call(FINISH, {'summary': 'checked', 'review_findings': ['E4: wrong value']})],
    }
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path)
    res = Team(rt, spec_overrides={'completion': 'finish'}).assign('review')
    handback = tool_replies(res)[0]
    assert 'R1 (qa): D1: broken link' in handback
    assert 'R2 (qa): wrong value, the author must fix it' in handback
    assert 'R3 (' not in handback and '- offline only' in handback


def test_tester_may_report_a_failing_test_as_a_finding(tmp_path):
    from orchestrator.finish import verify_finish
    from orchestrator.agent import ToolOutcome
    from orchestrator.progress import TaskProgress
    progress = TaskProgress()
    progress.observe(ToolOutcome('run_tests', {}, False, 'runtime_error', '1 failed'))

    def status(**reported):
        return verify_finish(runtime=FakeRuntime([], tools=ALL_TOOLS, root=tmp_path), agent_id='qa',
                             progress=progress, summary='tested', artifacts=[], checks=['run_tests'],
                             **{'open_issues': [], **reported}).status

    assert status(review_findings=['app.py:10 accepts a past date']) == 'verified'
    assert status() == 'unverified'


def test_evaluation_prompt_scopes_reviews_and_keeps_parallel_production():
    from evaluation.worker import member_prompt
    from orchestrator.review import REVIEW_PROMPT

    def prompt(agent, targets):
        member = {'id': agent, 'prompt': 'Role.', 'delegates_to': targets}
        return ' '.join(member_prompt({'lead': 'coordinator', 'network': 'off'}, member).split())

    lead = prompt('coordinator', ['writer'])
    worker = prompt('writer', [])
    manager = prompt('editor', ['writer'])
    for text in (lead, worker, manager):
        assert 'Network policy: no web tools' in text and len(text) < 2913
    for text in (lead, manager):
        assert 'ONE delegate call' in text and 'git_merge' in text
        assert 'headlines, summaries and tables' in text and 'Leave partial fixes open' in text
    assert 'you must delegate one focused independent check' in lead and 'kind: "review"' in lead
    assert 'even if you wrote it all yourself' in lead and "requester's answers" in lead
    assert 'sums and word counts yourself' in lead and 'git_publish' in lead
    for text in (worker, manager):
        assert all(term not in text for term in ('you must', 'ask_human', 'git_publish'))
        assert 'Do not report its absence' in text and 'open_issues' in text
    assert 'git_merge' not in worker and 'ONE delegate call' not in worker
    assert 'trace costs through totals' in REVIEW_PROMPT and 'review_findings' in REVIEW_PROMPT
