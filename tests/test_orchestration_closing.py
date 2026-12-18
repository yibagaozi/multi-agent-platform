"""Offline regressions for time-based closing, handoff facts and response traces."""
import pytest

from orchestrator import Agent, AgentSpec, Team
from orchestrator.budget import GoalBudget, GoalPolicy
from tests.fakes import ALL_TOOLS, FakeClock, FakeRuntime, call, ok, say


def names(turn):
    return [tool['function']['name'] for tool in turn['tools'] or []]


@pytest.mark.parametrize('duration,cutoff', [(600, 90), (10, 2)])
def test_admission_cutoff_hides_and_refuses_new_work_only(duration, cutoff):
    clock = FakeClock()
    budget = GoalBudget(GoalPolicy(active_seconds=duration), 'lead', clock)
    clock.t = duration - cutoff - 1
    assert budget.can_delegate(['dev']) and budget.assign([('dev', 'first')]) is None
    clock.t += 1
    assert not budget.can_delegate(['qa'])
    assert 'closing' in budget.assign([('qa', 'second')])
    assert budget.subtasks == 1 and budget.take_call(False) is None


@pytest.mark.parametrize('actor,task,closing,final,recovery', [
    ('dev', 'g.1', 60, 30, False),
    ('lead', 'g', 60, 20, False),
    ('lead', 'g', 42, 18, True),
])
def test_time_windows_allow_edits_then_verified_finish(actor, task, closing, final, recovery):
    clock = FakeClock()
    budget = GoalBudget(GoalPolicy(recovery_rounds=1), 'lead', clock)
    if recovery:
        clock.t = 600
        assert budget.begin_recovery()
    clock.t += budget.seconds_left() - closing - 1

    def advance(args):
        clock.t += args['advance']
        return ok()

    rt = FakeRuntime([call('read_file', {'advance': 1}), call('web_search'),
                      call('update_file', {'advance': closing - final - 1}),
                      call('read_file', {'advance': 1}), call('finish', {'summary': 'Reviewed'})],
                     tools=ALL_TOOLS, results={'read_file': advance, 'update_file': advance})
    agent = Agent(AgentSpec(actor, 'p', completion='finish', finalize_steps=4), rt,
                  budget_provider=lambda _: budget)
    result = agent.run(task, 'review')
    assert result.ok and budget.seconds_left() == final
    first, closing_turn, edit, penultimate, last = rt.chat_calls
    assert 'CLOSING:' not in first['messages'][-1]['content']
    assert 'CLOSING:' in closing_turn['messages'][-1]['content']
    assert 'web_search' not in names(closing_turn)
    assert '[closing]' in edit['messages'][-2]['content']
    assert 'update_file' in names(penultimate)
    assert names(last) == ['finish'] and 'FINAL CALL ONLY' in last['messages'][-1]['content']
    assert [name for name, _, _ in rt.tool_calls] == ['read_file', 'update_file', 'read_file']


def test_short_budget_and_opt_in_and_failed_final_handoff():
    clock = FakeClock()
    budget = GoalBudget(GoalPolicy(active_seconds=5), 'lead', clock)
    assert budget.closing_state(False) == (False, False)
    clock.t = 4.75
    rt = FakeRuntime([say('done'), say('')], tools=ALL_TOOLS)
    assert Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget).run('g', 'go').ok
    assert 'web_search' in names(rt.chat_calls[0])
    result = Agent(AgentSpec('lead', 'p', completion='finish', finalize_steps=1), rt,
                   budget_provider=lambda _: budget).run('g', 'go')
    assert not result.ok and result.stop_reason == 'goal_deadline'


def page(first, end):
    return 'x' * 2000 + f'\n[Lines {first}-{end} of 104. Call read_file with start_line={end+1} to read on.]'


def test_partial_pages_use_raw_output_and_furthest_end_without_blocking_finish():
    pages = iter([page(1, 54) + '\nmore content', page(1, 54), page(55, 90), page(1, 54), 'last page'])
    rt = FakeRuntime([call('read_file', {'path': 'report', 'start_line': i}) for i in (1, 1, 55, 1, 91)]
                     + [call('finish', {'summary': 'done'})], results={'read_file': lambda _: ok(next(pages))})
    result = Agent(AgentSpec('lead', 'p', completion='finish', context_chars=8000, finalize_steps=2), rt).run('g', 'go')
    assert result.ok and len(rt.tool_calls) == 5
    notes = [r['messages'][-1]['content'] for r in rt.chat_calls]
    assert 'Partial reads' not in notes[1]
    assert '54 of 104' in notes[2] and 'start_line=55' in notes[2]
    assert all('start_line=91' in note for note in notes[3:5])
    assert 'Partial reads' not in notes[5]


@pytest.mark.parametrize('tool', ['write_file', 'update_file', 'delete_file', 'git_sync', 'git_merge'])
def test_partial_read_hints_are_recent_and_invalidated(tool):
    rt = FakeRuntime([call('read_file', {'path': p}) for p in ('a', 'b', 'c', 'd')]
                     + [call(tool, {'path': './d'}), call('finish', {'summary': 'done'})],
                     tools=ALL_TOOLS, results={'read_file': ok(page(1, 54))})
    agent = Agent(AgentSpec('lead', 'p', completion='finish', finalize_steps=1), rt)
    result = agent.run('g', 'go')
    if result.waiting_for_human:
        result = agent.resume(result.suspension, approved=True)
    assert result.ok
    before, after = [turn['messages'][-1]['content'] for turn in rt.chat_calls[-2:]]
    assert before.count('start_line=55') == 3 and '"a"' not in before and '"d"' in before
    assert '"d" through' not in after
    assert ('Partial reads' in after) == (not tool.startswith('git_'))


def test_recovery_includes_failed_delegates_changes_and_open_issues(tmp_path):
    def write(args):
        (rt.create_sandbox('dev-1').workspace_dir / args['path']).write_text('draft')
        return ok()

    bad = call('finish', {'summary': 'review', 'artifacts': ['missing'], 'open_issues': ['verify sources']})
    rt = FakeRuntime([call('delegate', {'agent': 'dev-1', 'task': 'review'}),
                      call('write_file', {'path': 'report.md'}), bad, bad, bad,
                      call('list_dir'), call('list_dir'), call('list_dir'),
                      # dev-1's open issue comes back to the lead as R1 and must be accounted for.
                      call('finish', {'summary': 'recovered', 'open_issues': ['R1: sources still unverified']})],
                     tools=ALL_TOOLS,
                     results={'write_file': write}, root=tmp_path)
    result = Team(rt, goal_policy=GoalPolicy(recovery_rounds=1),
                  spec_overrides={'max_steps': 4, 'completion': 'finish'}).assign('review')
    assert result.ok and len(result.attempts) == 2
    prompt = rt.chat_calls[-1]['messages'][-1]['content']
    assert 'Interrupted subtasks' in prompt and 'dev-1' in prompt
    assert 'unverified_finish' in prompt and 'changed: report.md' in prompt and 'verify sources' in prompt


@pytest.mark.parametrize('size', [53, 14378])
def test_traces_measure_raw_arguments_and_distinguish_short_cutoffs(size):
    cut = call('write_file', 'x' * size, text='go')
    cut.finish_reason = 'length'
    cut.usage['reasoning_tokens'] = 3
    valid = call('read_file', {'path': 'a'})
    raw = '{ "path" : "a" }'
    valid.message = {'tool_calls': [{'function': {'arguments': raw}}]}
    valid.usage['reasoning_tokens'] = 2
    rt = FakeRuntime([cut, valid, say('end')])
    events = []
    result = Agent(AgentSpec('dev', 'p'), rt, on_trace=events.append).run('g', 'write')
    assert result.ok and result.usage['reasoning_tokens'] == 5
    traces = [e for e in events if e['event'] == 'model_response']
    assert [e['visible_chars'] for e in traces] == [size + 2, len(raw), 3]
    assert traces[0]['reasoning_tokens'] == 3 and 'reasoning_tokens' not in traces[-1]
    assert traces[0]['usage']['reasoning_tokens'] == 3 and 'reasoning_tokens' not in traces[-1]['usage']
    assert ('Skip long deliberation' in rt.chat_calls[1]['messages'][-1]['content']) == (size < 500)
    assert rt.tool_calls == [('read_file', {'path': 'a'}, False)]


def test_partial_read_counts_start_line_zero_and_workspace_paths_as_the_same_file():
    rt = FakeRuntime([call('read_file', {'path': '/workspace/report', 'start_line': 0}),
                      call('update_file', {'path': './report'}), call('finish', {'summary': 'done'})],
                     tools=ALL_TOOLS, results={'read_file': ok(page(1, 54))})
    assert Agent(AgentSpec('lead', 'p', completion='finish'), rt).run('g', 'go').ok
    notes = [turn['messages'][-1]['content'] for turn in rt.chat_calls]
    assert 'start_line=55' in notes[1] and 'Partial reads' not in notes[2]


def test_last_call_names_unread_tails_as_open_issues_instead_of_paging():
    rt = FakeRuntime([call('read_file', {'path': 'report'}), call('finish', {'summary': 'done'})],
                     results={'read_file': ok(page(1, 54))})
    assert Agent(AgentSpec('lead', 'p', completion='finish', finalize_steps=1, max_steps=2), rt).run('g', 'go').ok
    last = rt.chat_calls[-1]
    assert names(last) == ['finish']
    note = last['messages'][-1]['content']
    assert 'read only to line 54 of 104' in note and 'open_issues' in note and 'start_line' not in note
