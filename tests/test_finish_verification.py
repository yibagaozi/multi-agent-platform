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

    # With a failing run_tests and no open_issues, 2nd text reply fails verification -> unverified_finish.
    rt2 = FakeRuntime([call('run_tests', {'path': '.'}), say('Looks done'), say('Still done')],
                      tools=ALL_TOOLS, root=tmp_path, results={'run_tests': fail('runtime_error', 'boom')})
    res2 = Agent(AgentSpec('dev', 'p', completion='finish'), rt2).run('t', 'test')
    assert not res2.ok and res2.stop_reason == 'unverified_finish'
    assert res2.verification['source'] == 'text_fallback' and res2.verification['hard_fails']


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
