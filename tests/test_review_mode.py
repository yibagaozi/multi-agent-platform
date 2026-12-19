"""Offline review-mode regressions with scripted calls and a shared fake clock."""
import threading

import pytest

from orchestrator import Team
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.review import Review
from tests.fakes import ALL_TOOLS, FakeClock, FakeRuntime, call, ok


def finish(**fields):
    return call('finish', {'summary': 'done', **fields})


def delegate(*others, kind='review'):
    return call('delegate', {'assignments': [
        {'agent': 'dev-1', 'kind': kind, 'task': 'check report.md'}, *others]})


def setup_team(tmp_path, scripts, *, policy=None, results=None, human=None, **overrides):
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path, results=results)
    team = Team(rt, goal_policy=policy, spec_overrides={'completion': 'finish', **overrides},
                human=human, id_prefix='test')
    return rt, team


def handback(result):
    return next(m['content'] for m in result.new_messages if m['role'] == 'tool' and
                ('sub-task' in m['content'] or 'goal_budget' in m['content'] or 'invalid_args' in m['content']))


def reviews(rt):
    return [r for r in rt.chat_calls if r['agent_id'] == 'dev-1']


def test_review_is_isolated_and_receives_visible_session_answers(tmp_path):
    replies = iter(['private answer', 'blue', 'two pages'])
    rt, team = setup_team(tmp_path, {
        'pm': [call('ask_human', {'question': 'private?'}), finish(),
               call('ask_human', {'question': 'color?'}), finish(),
               call('ask_human', {'question': 'length?'}), delegate(), finish(),
               delegate(), finish()],
        'dev-1': [finish(), finish()],
    }, human=lambda *_: {'answer': next(replies)})
    assert team.direct_message('pm', 'private').ok
    assert team.group_message('first goal').ok
    assert team.group_message('second goal').ok
    text = str(reviews(rt)[0]['messages'])
    assert all(x in text for x in ['second goal', 'color?', 'blue', 'length?', 'two pages', 'check report.md'])
    assert 'private answer' not in text
    team.new_session()
    assert team.assign('third goal').ok
    text = str(reviews(rt)[1]['messages'])
    assert 'blue' not in text and 'No human answers' in text


def test_tools_restricted_even_for_unadvertised_calls_and_role_restored(tmp_path):
    blocked = ['write_file', 'update_file', 'delete_file', 'git_submit', 'git_publish',
               'share_file', 'delegate', 'ask_human', 'ask_pm']
    rt, team = setup_team(tmp_path, {
        'pm': [call('ask_human', {'question': 'Who?'}), delegate(), finish(), delegate(kind='work'), finish()],
        'dev-1': [*(call(name) for name in blocked), finish(), call('write_file', {'path': 'a'}), finish()],
    }, context_chars=24000)
    result = team.assign('request')
    assert result.ok and 'git_merge' not in handback(result)
    first = reviews(rt)[0]
    assert 'Who?' in str(first['messages']) and 'No human answer' in str(first['messages'])
    assert {s['function']['name'] for s in first['tools']} == {
        'read_file', 'list_dir', 'web_fetch', 'web_search', 'run_python', 'run_tests',
        'read_evidence', 'record_finding', 'finish'}
    assert not any(a == 'dev-1' and tool in blocked for a, _, tool, _ in rt.tool_log)
    assert team.assign('next job').ok
    assert any(a == 'dev-1' and tool == 'write_file' for a, _, tool, _ in rt.tool_log)
    assert 'record_finding' not in str(reviews(rt)[-1]['tools'])


@pytest.mark.parametrize('rejected,policy,overrides', [
    (2, GoalPolicy(), {}),  # the third invalid finish ends the review
    (0, GoalPolicy(max_model_calls=4, reserve_calls=2), {'finalize_steps': 1}),  # last shared call
])
def test_last_malformed_finish_keeps_its_findings(tmp_path, rejected, policy, overrides):
    bad = finish(summary='', review_findings=['total is wrong'])
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: still open'])],
        'dev-1': [bad] * (rejected + 1),
    }, policy=policy, **overrides)
    result = team.assign('report')
    assert len(reviews(rt)) == rejected + 1
    assert 'R1 (dev-1): total is wrong' in handback(result) and 'R2 (' not in handback(result)


def test_direct_finish_delivers_ranked_findings_and_clips_only_above_1200(tmp_path):
    findings = ['a' * 1200, 'b' * 1201, 'missing date']
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1, R2, R3: still open'])],
        'dev-1': [finish(review_findings=findings)],
    }, policy=GoalPolicy())
    result = team.assign('report')
    assert result.ok and len(reviews(rt)) == 1
    issues = handback(result).split('Issues your teammates reported back:\n')[1]
    assert issues.splitlines()[:3] == [
        '- R1 (dev-1): ' + findings[0],
        '- R2 (dev-1): ' + 'b' * 1200 + '…',
        '- R3 (dev-1): missing date',
    ]


def test_ranked_findings_deduplicate_and_overflow_without_extra_ids(tmp_path):
    problems = [f'problem {i}' for i in range(7)]
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1, R2, R3, R4, R5: still open'])],
        'dev-1': [call('record_finding', {'finding': '  R13: problem 1 '}),
                  call('record_finding', {'finding': 'problem 1'}),
                  call('record_finding', {'finding': 'problem 6'}),
                  finish(review_findings=problems[:6] + ['problem 0'], open_issues=['no browser'])],
    }, policy=GoalPolicy())
    res = team.assign('report')
    text = handback(res)
    assert res.ok and 'R6' not in text and 'no browser' in text
    assert all(text.count(problem) == 1 for problem in problems)
    assert all(f'R{i+1} (dev-1): {problem}' in text for i, problem in enumerate(problems[:5]))
    assert 'additional notes' in text and 'git_merge' not in text
    assert not res.progress.pending_merges


@pytest.mark.parametrize('value', [None, True, '180', 0, -2, 44, float('inf'), float('nan')])
def test_invalid_review_seconds(value):
    with pytest.raises(ValueError, match='review_seconds'):
        GoalPolicy(review_seconds=value)


@pytest.mark.parametrize('mixed', [False, True])
def test_review_refusal_does_not_spend_budget_or_cancel_work(tmp_path, mixed):
    jobs = [{'agent': 'dev-2', 'task': 'draft'}] if mixed else []
    rt, team = setup_team(tmp_path, {'pm': [delegate(*jobs), finish()], 'dev-2': [finish()]},
                          policy=GoalPolicy(active_seconds=194))
    res = team.assign('goal')
    text = handback(res)
    assert res.ok and 'no independent check was made' in text and 'yourself' in text
    assert not reviews(rt) and team._budget('test-1').subtasks == int(mixed)
    assert ('dev-2 finished' in text) == mixed


def test_invalid_kind(tmp_path):
    rt, team = setup_team(tmp_path, {'pm': [delegate(kind='typo'), finish()]})
    assert 'kind must be work or review' in handback(team.assign('goal'))
    assert not reviews(rt)


@pytest.mark.parametrize('duration,cap,effective', [(600, 180, 180), (195, 180, 45), (600, 75, 75)])
def test_timed_review_beside_work_keeps_findings_and_shared_budget(tmp_path, monkeypatch, duration, cap, effective):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    barrier = threading.Barrier(2, timeout=5)

    def read(args):
        barrier.wait()
        if args['path'] == 'report.md':
            clock.t += effective * .75
        return ok('data')

    rt, team = setup_team(tmp_path, {
        'pm': [delegate({'agent': 'dev-2', 'task': 'produce'}), finish(open_issues=['R1: pending'])],
        'dev-1': [call('read_file', {'path': 'report.md'}), call('record_finding', {'finding': 'wrong figure'}),
                  call('run_python', {'code': 'print(1)'}), finish()],
        'dev-2': [call('read_file', {'path': 'input'}), finish()],
    }, results={'read_file': read}, max_steps=2,
       policy=GoalPolicy(active_seconds=duration, review_seconds=cap))
    chat = rt.chat

    def slow_reply(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1' and len(reviews(rt)) == 3:
            clock.t = effective
        return reply

    monkeypatch.setattr(rt, 'chat', slow_reply)
    res = team.assign('goal')
    text = handback(res)
    assert res.ok and 'Review stopped early (deadline)' in text and 'R1 (dev-1): wrong figure' in text
    assert 'read_file report.md (ok)' in text and 'run_python (ok)' not in text and 'unknown' in text
    assert {t['function']['name'] for t in reviews(rt)[1]['tools']} == {'finish', 'record_finding'}
    assert 'Only record_finding and finish' in str(reviews(rt)[1]['messages'])
    assert 'dev-2 finished' in text and 'git_merge(branch="dev-2")' in text
    assert 'git_merge(branch="dev-1")' not in text
    assert 'one third' in str(reviews(rt)[1]['messages']) and len(reviews(rt)) == 3
    assert team._budget('test-1').calls == 7
    assert team._budget('test-1').seconds_left() == duration - effective


def test_partial_findings_survive_goal_recovery(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))

    def expire(_):
        clock.t = 180
        return ok()

    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: unresolved'])],
        'dev-1': [call('record_finding', {'finding': 'broken example'}), call('run_tests')],
    }, policy=GoalPolicy(recovery_rounds=1), results={'run_tests': expire}, max_steps=1)
    res = team.assign('goal')
    assert res.ok and team._budget('test-1').recoveries == 1
    recovery = rt.chat_calls[-1]['messages'][-1]['content']
    assert 'R1 (dev-1): broken example' in recovery and 'Unmerged teammate' not in recovery


def test_overrunning_model_reply_keeps_findings_and_skips_late_tools(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    late = call('record_finding', {'finding': 'wrong total'})
    late.tool_calls.extend(call('run_tests', call_id='late').tool_calls)
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [late],
    }, policy=GoalPolicy())
    chat = rt.chat

    def overrun(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1':
            clock.t = 190
        return reply

    monkeypatch.setattr(rt, 'chat', overrun)
    text = handback(team.assign('goal'))
    assert 'Review stopped early (deadline)' in text and 'R1 (dev-1): wrong total' in text
    assert 'Observed tool results: none' in text
    assert not any(tool == 'run_tests' for tool, _, _ in rt.tool_calls)


def test_review_time_excludes_human_wait_and_survives_retries(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))

    def advance(_):
        clock.t += 110
        with team._budget('test-1').human_wait():
            clock.t += 300
        return ok()

    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [call('record_finding', {'finding': 'flaw'}), call('run_tests', {'path': 'suite_a'}),
                  RuntimeError('lost reply'), call('run_tests'), finish()],
    }, results={'run_tests': advance}, policy=GoalPolicy())
    text = handback(team.assign('goal'))
    assert len(reviews(rt)) == 4 and '70.0s' in str(reviews(rt)[-1]['messages'])
    assert 'Review stopped early (deadline)' in text and 'R1 (dev-1): flaw' in text
    assert 'run_tests suite_a (ok)' in text


def test_reworded_final_list_does_not_number_a_problem_twice(tmp_path):
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1, R2: pending'])],
        'dev-1': [call('record_finding', {'finding': 'total is 800 but should be 699'}),
                  finish(review_findings=['Table 2 total: 800 is wrong, use 699.', 'Headline overclaims.'])],
    }, policy=GoalPolicy())
    res = team.assign('goal')
    text = handback(res)
    assert res.ok and 'R2 (dev-1): Headline overclaims.' in text and 'R3' not in text
    assert '- total is 800 but should be 699' in text  # still passed on, as a note


def test_recorded_findings_are_numbered_when_the_final_list_is_empty(tmp_path):
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [call('record_finding', {'finding': 'wrong total'}), finish(review_findings=[])],
    }, policy=GoalPolicy())
    assert 'R1 (dev-1): wrong total' in handback(team.assign('goal'))


def test_finding_recorded_after_a_final_list_is_numbered_too():
    review = Review(None)
    record = lambda text: review.record(None, {'finding': text})
    record('early wording')
    review.merge(['ranked one'])
    record('found later')
    assert review.split(review.findings) == (['ranked one', 'found later'], ['early wording'])


def test_crashed_reviewer_hands_back_recorded_findings(tmp_path, monkeypatch):
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [call('record_finding', {'finding': 'wrong balance'}), finish()],
    }, policy=GoalPolicy())
    chat = rt.chat

    def broken(*args, **kwargs):
        reply = chat(*args, **kwargs)
        return object() if kwargs['agent_id'] == 'dev-1' and len(reviews(rt)) == 2 else reply

    monkeypatch.setattr(rt, 'chat', broken)
    text = handback(team.assign('goal'))
    assert 'Crashed' in text and 'Review stopped early (crash)' in text and 'R1 (dev-1): wrong balance' in text


def test_finding_in_a_reply_past_the_goal_deadline_is_kept(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [call('record_finding', {'finding': 'late find'})],
    }, policy=GoalPolicy(recovery_rounds=1))
    chat = rt.chat

    def overrun(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1':
            clock.t = 650
        return reply

    monkeypatch.setattr(rt, 'chat', overrun)
    team.assign('goal')
    assert 'R1 (dev-1): late find' in str(rt.chat_calls[-1]['messages'])


def test_reviewer_still_sees_its_findings_after_compaction(tmp_path):
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [call('record_finding', {'finding': 'UNIQUE wrong total'}),
                  *(call('read_file', {'path': f'f{i}'}) for i in range(10)), finish()],
    }, policy=GoalPolicy(), results={'read_file': lambda a: ok(a['path'] * 1500)}, context_chars=4000)
    assert team.assign('goal').ok
    assert 'UNIQUE wrong total' in str(reviews(rt)[-1]['messages'])


def test_review_limit_does_not_reach_later_work(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))

    def slow(_):
        clock.t += 100
        return ok()

    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), call('delegate', {'agent': 'dev-1', 'task': 'fix it'}), finish()],
        'dev-1': [finish(), *(call('read_file', {'path': f'f{i}'}) for i in range(3)), finish()],
    }, policy=GoalPolicy(), results={'read_file': slow})
    assert team.assign('goal').ok and len(reviews(rt)) == 5  # 300 s of work, past the 180 s review cap


@pytest.mark.parametrize('cap,wrap', [(60, 25), (120, 30), (180, 45), (240, 45)])
def test_review_wrap_limits_schema_and_dispatch(tmp_path, monkeypatch, cap, wrap):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))

    def probe(args):
        clock.t += args['elapsed']
        return ok()

    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: still open'])],
        'dev-1': [call('run_python', {'elapsed': cap - wrap - 1}), call('run_python', {'elapsed': 1}),
                  call('run_tests', {'path': 'extra'}), call('record_finding', {'finding': 'invalid date'}),
                  finish()],
    }, policy=GoalPolicy(review_seconds=cap), results={'run_python': probe}, context_chars=8000)
    result = team.assign('goal')
    turns = reviews(rt)
    assert result.ok and 'R1 (dev-1): invalid date' in handback(result)
    assert 'run_python' in str(turns[1]['tools'])
    for turn in turns[2:]:
        assert {t['function']['name'] for t in turn['tools']} == {'record_finding', 'finish'}
        assert 'Only record_finding and finish' in turn['messages'][-1]['content']
    assert not any(name == 'run_tests' for name, _, _ in rt.tool_calls)
    assert 'dev-1 finished' in handback(result)


@pytest.mark.parametrize('fields,reason', [
    ({}, None), ({'artifacts': ['missing.md']}, 'unverified_finish'), ({'summary': ''}, 'deadline'),
])
def test_late_review_finish_is_verified_without_another_call(tmp_path, monkeypatch, fields, reason):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: still open'])],
        'dev-1': [call('record_finding', {'finding': 'incorrect price'}),
                  finish(review_findings=['Fee excluded from total'], **fields)],
    }, policy=GoalPolicy())
    chat = rt.chat

    def delayed(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1' and len(reviews(rt)) == 2:
            clock.t = 197
        return reply

    monkeypatch.setattr(rt, 'chat', delayed)
    result = team.assign('goal')
    text = handback(result)
    assert result.ok and len(reviews(rt)) == 2
    assert 'R1 (dev-1): Fee excluded from total' in text and 'incorrect price' in text
    task = next(e for e in rt.events if e['name'] == 'subtask')
    if reason:
        assert not task['ok'] and f'Review stopped early ({reason})' in text
    else:
        assert task['ok'] and 'Review ran over' in text and 'stopped early' not in text


def test_review_finish_past_goal_deadline_does_not_bypass_recovery(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    rt, team = setup_team(tmp_path, {
        'pm': [delegate(), finish(open_issues=['R1: pending'])],
        'dev-1': [finish(review_findings=['overstated claim'])],
    }, policy=GoalPolicy(recovery_rounds=1))
    chat = rt.chat

    def late(*args, **kwargs):
        result = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1':
            clock.t = 610
        return result

    monkeypatch.setattr(rt, 'chat', late)
    res = team.assign('goal')
    assert res.ok and team._budget('test-1').recoveries == 1
    assert not next(e for e in rt.events if e['name'] == 'subtask')['ok']
    assert 'R1 (dev-1): overstated claim' in str(rt.chat_calls[-1]['messages'])
