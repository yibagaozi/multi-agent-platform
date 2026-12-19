"""Production work reserves time on the active goal clock, even across nested calls."""
import pytest

from orchestrator import Team
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.contracts import LLMResponse
from tests.fakes import ALL_TOOLS, FakeClock, FakeRuntime, call, ok


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr('orchestrator.team.GoalBudget', lambda p, a: GoalBudget(p, a, clock))
    return clock


def finish():
    return call('finish', {'summary': 'done'})


def work(agent='dev-1', task='Draft the article'):
    return call('delegate', {'agent': agent, 'task': task})


def setup(tmp_path, scripts, *, policy=GoalPolicy(), results=None, **spec):
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts=scripts, root=tmp_path, results=results)
    return rt, Team(rt, goal_policy=policy, id_prefix='batch',
                    spec_overrides={'completion': 'finish', **spec})


def turns(rt, agent='dev-1'):
    return [r for r in rt.chat_calls if r['agent_id'] == agent]


def handback(result):
    return next(m['content'] for m in result.new_messages if m['role'] == 'tool' and 'sub-task' in m['content'])


@pytest.mark.parametrize('left,expected', [(600, 330), (500, 230), (310, 120), (105, 105)])
def test_work_window_floor_and_owner_reserve(clock, left, expected):
    budget = GoalBudget(GoalPolicy(), 'pm', clock)
    clock.t = 600 - left
    window = budget.work_window()
    assert window.seconds_left() == expected
    with budget.human_wait():
        clock.t += 300
    assert window.seconds_left() == expected
    clock.t += expected
    assert window.seconds_left() == 0 and budget.seconds_left() == left - expected


def test_work_closes_then_finishes_on_its_own_clock(tmp_path, clock):
    def read(args):
        clock.t += args['elapsed']
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [call('read_file', {'elapsed': 270}), call('read_file', {'elapsed': 30}), finish()],
    }, results={'read_file': read})
    result = team.assign('goal')
    first, closing, last = turns(rt)
    assert 'Assignment time left: 330.0s' in str(first['messages'])
    assert 'CLOSING: save your work now, stop polishing' in closing['messages'][-1]['content']
    assert 'web_search' not in str(closing['tools']) and 'write_file' in str(closing['tools'])
    assert [t['function']['name'] for t in last['tools']] == ['finish']
    assert 'FINAL CALL ONLY' in last['messages'][-1]['content']
    assert result.ok and team._budget('batch-1').seconds_left() == 300
    assert 'Assignment time left:' not in turns(rt, 'pm')[-1]['messages'][-1]['content']


def test_nested_work_cannot_extend_the_parent_clock(tmp_path, clock):
    def read(args):
        clock.t += args['elapsed']
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [work('qa', 'assemble package'), finish()],
        'qa': [call('read_file', {'elapsed': 240}), work()],
        'dev-1': [call('read_file', {'elapsed': 91}), finish()],
    }, results={'read_file': read})
    res = team.assign('goal')
    assert res.ok and 'Work cut short' in handback(res)
    assert len(turns(rt)) == 1 and 'Assignment time left: 90.0s' in str(turns(rt)[0]['messages'])
    assert len(turns(rt, 'qa')) == 2
    assert [e['error_type'] for e in rt.events if e['name'] == 'subtask'] == ['deadline', 'deadline']
    assert team._budget('batch-1').seconds_left() == 269


def test_cutoff_during_model_call_saves_existing_files_and_skips_late_edit(tmp_path, clock, monkeypatch):
    def write(args):
        path = rt.create_sandbox('dev-1').workspace_dir / args['path']
        path.write_text(args['content'])
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [call('write_file', {'path': 'article.md', 'content': 'draft'}),
                  call('write_file', {'path': 'article.md', 'content': 'late rewrite'})],
    }, results={'write_file': write})
    chat = rt.chat

    def overrun(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1' and len(turns(rt)) == 2:
            clock.t = 340
        return reply

    monkeypatch.setattr(rt, 'chat', overrun)
    res = team.assign('goal')
    text = handback(res)
    assert res.ok and 'Work cut short' in text and 'article.md' in text and 'Branch saved: True' in text
    assert (rt.create_sandbox('dev-1').workspace_dir / 'article.md').read_text() == 'draft'
    assert any(a == 'dev-1' and t == 'git_submit' for a, _, t, _ in rt.tool_log)


def late_reply(rt, clock, monkeypatch, turn, at):
    """Let dev-1's given model call return only once the goal clock reads `at`."""
    chat = rt.chat

    def overrun(*args, **kwargs):
        reply = chat(*args, **kwargs)
        if kwargs['agent_id'] == 'dev-1' and len(turns(rt)) == turn:
            clock.t = at
        return reply

    monkeypatch.setattr(rt, 'chat', overrun)


def test_late_finish_is_verified_and_reaches_the_lead(tmp_path, clock, monkeypatch):
    def read(args):
        clock.t += args['elapsed']
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [call('read_file', {'elapsed': 110}),
                  call('finish', {'summary': 'draft saved', 'open_issues': ['Q4 figure unverified']})],
    }, policy=GoalPolicy(active_seconds=310), results={'read_file': read})
    late_reply(rt, clock, monkeypatch, 2, 125)  # the work window is 120 s
    text = handback(team.assign('goal'))
    assert 'FINAL CALL ONLY' in turns(rt)[-1]['messages'][-1]['content']
    assert 'draft saved' in text and 'Q4 figure unverified' in text and 'Work cut short' not in text
    assert [e['ok'] for e in rt.events if e['name'] == 'subtask'] == [True]
    assert not team._budget('batch-1').interrupted


@pytest.mark.parametrize('args,reason', [
    ({'summary': ''}, 'deadline'),
    ({'summary': 'done', 'artifacts': ['missing.md']}, 'unverified_finish'),
])
def test_late_bad_finish_ends_without_another_call(tmp_path, clock, monkeypatch, args, reason):
    rt, team = setup(tmp_path, {'pm': [work(), finish()], 'dev-1': [call('finish', args)]})
    late_reply(rt, clock, monkeypatch, 1, 335)
    team.assign('goal')
    assert len(turns(rt)) == 1
    assert [e['error_type'] for e in rt.events if e['name'] == 'subtask'] == [reason]


def test_late_batch_with_finish_runs_nothing(tmp_path, clock, monkeypatch):
    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [LLMResponse(None, [
            {'id': 'a', 'name': 'write_file', 'args': {'path': 'a.md', 'content': 'x'}},
            {'id': 'b', 'name': 'finish', 'args': {'summary': 'done'}}], {})],
    })
    late_reply(rt, clock, monkeypatch, 1, 335)
    assert 'Work cut short' in handback(team.assign('goal'))
    assert not any(t == 'write_file' for _, _, t, _ in rt.tool_log)


def test_window_does_not_stay_on_the_member(tmp_path, clock):
    rt, team = setup(tmp_path, {'pm': [work(), finish()], 'dev-1': [finish(), finish()]})
    assert team.assign('goal').ok
    clock.t = 400  # past the first assignment's cutoff
    assert team.direct_message('dev-1', 'What did you change?').ok
    assert 'Assignment time left:' in str(turns(rt)[0]['messages'][-1])
    assert 'Assignment time left:' not in str(turns(rt)[1]['messages'][-1])


def test_review_changes_only_future_work_reserves(tmp_path, clock):
    rt, team = setup(tmp_path, {
        'pm': [call('delegate', {'assignments': [
            {'agent': 'dev-1', 'task': 'draft'},
            {'agent': 'qa', 'kind': 'review', 'task': 'check source data'}]}),
            work(task='apply changes'), finish()],
        'qa': [finish()], 'dev-1': [finish(), finish()],
    })
    assert team.assign('goal').ok
    first, second = turns(rt)
    assert 'Assignment time left: 330.0s' in str(first['messages'])
    assert 'Assignment time left: 450.0s' in str(second['messages'])
    review = turns(rt, 'qa')[0]
    assert 'Review time left: 180.0s' in str(review['messages'])
    assert 'Assignment time left' not in str(review['messages'])


def test_retry_and_recovery_do_not_reset_work_time(tmp_path, clock):
    def read(args):
        clock.t += args['elapsed']
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [call('read_file', {'elapsed': 200}), RuntimeError('connection lost'),
                  call('read_file', {'elapsed': 135})],
    }, policy=GoalPolicy(recovery_rounds=1), results={'read_file': read}, max_steps=2)
    # The lead exhausts its own step budget after delegation. Recovery is independent.
    team.members['pm'].agent.spec.max_steps = 1
    res = team.assign('goal')
    assert 'Assignment time left: 130.0s' in str(turns(rt)[-1]['messages'])
    assert res.ok and team._budget('batch-1').recoveries == 1
    recovery = turns(rt, 'pm')[-1]['messages'][-1]['content']
    assert 'deadline' in recovery and 'Assignment time left:' not in recovery


def test_work_crash_does_not_poison_next_assignment(tmp_path, clock):
    rt, team = setup(tmp_path, {
        'pm': [work(), work(task='try the other file'), finish()],
        'dev-1': [object(), finish()],
    })
    res = team.assign('goal')
    assert res.ok and 'crash' in handback(res)
    assert [e['ok'] for e in rt.events if e['name'] == 'subtask'] == [False, True]
    assert not team._busy


def test_unbudgeted_work_keeps_original_agent_limits(tmp_path, clock):
    rt, team = setup(tmp_path, {
        'pm': [work(), finish()],
        'dev-1': [call('read_file', {'path': 'article.md'}), finish()],
    }, policy=None)
    assert team.assign('goal').ok
    assert all('Assignment time left:' not in str(t['messages']) for t in turns(rt))
    assert not team._budget('batch-1')


def test_parallel_review_can_finish_after_work_cutoff(tmp_path, clock):
    from threading import Barrier

    rendezvous = Barrier(2, timeout=5)

    def read(args):
        rendezvous.wait()
        if args['path'] == 'draft.md':
            clock.t = 130  # the work window is 120 s, the review window is 170 s
        rendezvous.wait()
        return ok()

    rt, team = setup(tmp_path, {
        'pm': [call('delegate', {'assignments': [
            {'agent': 'dev-1', 'task': 'update draft'},
            {'agent': 'qa', 'kind': 'review', 'task': 'check data'}]}), finish()],
        'dev-1': [call('read_file', {'path': 'draft.md'})],
        'qa': [call('read_file', {'path': 'source.csv'}), finish()],
    }, policy=GoalPolicy(active_seconds=320), results={'read_file': read})
    result = team.assign('goal')
    assert 'Work cut short' in handback(result) and 'qa finished' in handback(result)
    assert 'Review time left: 40.0s' in str(turns(rt, 'qa')[-1]['messages'])
    assert len(turns(rt)) == 1
