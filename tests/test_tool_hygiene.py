"""Stage 3 regressions using scripted calls, with no live model or web requests."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from evaluation.context_replay import pairing_errors
from evaluation.metrics import token_totals
from evaluation.report import generate_report
from orchestrator import Agent, AgentSpec, Team
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.contracts import LLMResponse
from orchestrator.evidence import EvidenceStore
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, ok, say


CONTEXT = {'context_chars': 80000, 'context_mode': 'lazy'}


def names(request):
    return {tool['function']['name'] for tool in request['tools'] or []}


def replies(result):
    return [message['content'] for message in result.new_messages if message['role'] == 'tool']


@pytest.mark.parametrize('goal_limit,agent_limit', [(1, 3), (3, 1)])
def test_web_schema_exhaustion_and_stale_batch_backstop(goal_limit, agent_limit):
    budget = GoalBudget(GoalPolicy(max_web_calls=goal_limit, web_calls_per_agent=agent_limit), 'lead')
    rt = FakeRuntime([call('web_search', {'query': 'one'}), call('web_fetch', {'url': 'two'}),
                      say('done')], tools=ALL_TOOLS)
    result = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget).run('g', 'search')
    assert {'web_search', 'web_fetch'} <= names(rt.chat_calls[0])
    assert all(not {'web_search', 'web_fetch'} & names(r) for r in rt.chat_calls[1:])
    assert len(rt.tool_calls) == 1 and '[research_budget]' in replies(result)[1]
    assert budget.can_web('peer') == (goal_limit > 1)


@pytest.mark.parametrize('origin', ['cache-hit', 'shared-cache-hit'])
@pytest.mark.parametrize('positive', [True, False])
def test_only_cache_status_refunds_both_counters(origin, positive):
    budget = GoalBudget(GoalPolicy(max_web_calls=1, web_calls_per_agent=1), 'a')
    cached = (ok(f'[source-status: available; {origin}]\nbody') if positive
              else fail('network_error', f'[unavailable; {origin}] connection refused'))
    rt = FakeRuntime([call('web_fetch', {'url': 'one'}), call('web_search', {'query': 'two'}),
                      say('done')], tools=ALL_TOOLS,
                     results={'web_fetch': cached,
                              'web_search': fail('network_error', '[unavailable; remote] [unavailable; cache-hit]')})
    result = Agent(AgentSpec('a', 'p'), rt, budget_provider=lambda _: budget).run('g', 'task')
    assert result.ok and len(rt.tool_calls) == 2
    assert 'web_search' in names(rt.chat_calls[1]) and 'web_fetch' not in names(rt.chat_calls[2])
    assert budget.web_calls == budget.targets['web:a'] == 1
    budget.refund_web('peer')
    assert budget.web_calls == 1


@pytest.mark.parametrize('limits', [{'max_subtasks': 0}, {'max_dispatches_per_agent': 0}])
def test_delegate_hidden_only_when_no_target_available(tmp_path, limits):
    rt = FakeRuntime([call('delegate', {'agent': 'dev-1', 'task': 'fix'}), say('done')],
                     tools=ALL_TOOLS, root=tmp_path)
    result = Team(rt, goal_policy=GoalPolicy(**limits)).assign('build')
    assert 'delegate' not in names(rt.chat_calls[0]) and '[goal_budget]' in replies(result)[0]
    budget = GoalBudget(GoalPolicy(max_dispatches_per_agent=1), 'lead')
    assert not budget.assign([('one', 'do it')])
    assert not budget.can_delegate(['one']) and budget.can_delegate(['one', 'two'])
    budget.note_interruption('one')
    assert budget.can_delegate(['one'])


def test_evidence_passes_to_children_siblings_and_owner_within_goal(tmp_path):
    rt = FakeRuntime([
        call('read_file', {'path': 'source'}),
        call('delegate', {'agent': 'dev-1', 'task': 'inspect e1'}),
        call('read_evidence', {'id': 'e1'}), call('read_file', {'path': 'other'}), say('see e2'),
        call('delegate', {'agent': 'dev-2', 'task': 'inspect e2'}),
        call('read_evidence', {'id': 'e2'}), say('reviewed'),
        call('read_evidence', {'id': 'e2'}), say('done'),
    ], tools=ALL_TOOLS, results={'read_file': lambda a: ok('text-' + a['path'])}, root=tmp_path)
    traces = []
    team = Team(rt, goal_policy=GoalPolicy(), spec_overrides=CONTEXT, on_trace=traces.append)
    result = team.assign('inspect')
    assert result.ok and replies(result)[-1] == 'text-other'
    reads = [e for e in traces if e['event'] == 'tool_result' and e['name'] == 'read_evidence']
    assert [(e['agent_id'], e['message']['content']) for e in reads] == [
        ('dev-1', 'text-source'), ('dev-2', 'text-other'), ('pm', 'text-other')]
    assert [e['evidence_id'] for e in traces if e['event'] == 'tool_result'
            and e['name'] != 'read_evidence'] == ['e1', 'e2', 'e3', 'e4']
    assert '"id": "e1"' in rt.chat_calls[1]['messages'][-1]['content']


def test_private_and_new_goals_never_inherit_evidence_even_from_same_agent(tmp_path):
    rt = FakeRuntime([call('read_file', {'path': 'one'}), say('done'),
                      call('read_evidence', {'id': 'e1'}), call('read_file', {'path': 'two'}),
                      call('read_evidence', {'id': 'old-attempt:7'}), say('done'),
                      call('read_evidence', {'id': 'e1'}), say('done')],
                     tools=ALL_TOOLS, results={'read_file': lambda a: ok('secret-' + a['path'])}, root=tmp_path)
    team = Team(rt, spec_overrides=CONTEXT)
    assert team.direct_message('pm', 'private').ok
    result = team.assign('public')
    err, _, old = replies(result)
    assert 'Unknown evidence ID' in err and 'secret-one' not in str(rt.chat_calls[2:])
    assert 'Unknown evidence ID' in old and 'e1' in old and 'read_file' in old and 'two' in old
    assert 'Unknown evidence ID' in replies(team.direct_message('pm', 'new task'))[0]
    assert 'secret-two' not in str(rt.chat_calls[-2:])


def test_evidence_survives_human_resume_and_legacy_ids_are_harmless():
    rt = FakeRuntime([call('read_file', {'path': 'a'}), call('ask_human', {'question': 'ok?'}),
                      call('read_evidence', {'id': 'e1'}), say('done')])
    agent = Agent(AgentSpec('dev', 'p', **CONTEXT), rt)
    suspended = agent.run('t', 'inspect', history=[{'role': 'user', 'content': 'old id attempt:3'}])
    result = agent.resume(suspended.suspension, answer='yes')
    assert result.ok and replies(result)[-1] == 'read_file ok'
    assert suspended.suspension.state.evidence.serial == 1


def test_recovery_keeps_evidence_and_optional_cached_usage(tmp_path):
    first = call('read_file', {'path': 'doc'})
    first.usage['cached_tokens'] = 3
    last = say('delivered')
    last.usage['cached_tokens'] = 4
    rt = FakeRuntime([first, call('read_evidence', {'id': 'e1'}), last], tools=ALL_TOOLS, root=tmp_path)
    team = Team(rt, goal_policy=GoalPolicy(recovery_rounds=1, recovery_calls=2),
                spec_overrides={**CONTEXT, 'max_steps': 1})
    result = team.assign('inspect')
    assert result.ok and replies(result)[-1] == 'read_file ok'
    assert not names(rt.chat_calls[1]) & {'delegate', 'web_search', 'web_fetch'}
    assert result.usage == {'prompt_tokens': 30, 'completion_tokens': 15, 'cached_tokens': 7}
    assert rt.events[-1]['tokens'] == result.usage


def test_evidence_concurrency_and_fifo_count_and_byte_caps(monkeypatch):
    store = EvidenceStore()
    with ThreadPoolExecutor(8) as pool:
        ids = list(pool.map(lambda i: store.add({'text': str(i)}), range(100)))
    assert set(ids) == {f'e{i}' for i in range(1, 101)}
    monkeypatch.setattr(EvidenceStore, 'MAX_ITEMS', 2)
    monkeypatch.setattr(EvidenceStore, 'MAX_BYTES', 6)
    assert store.add({'text': '好'}) == 'e101'
    assert list(store.snapshot()) == ['e100', 'e101']
    assert store.add({'text': '世界'}) == 'e102'
    assert list(store.snapshot()) == ['e102']
    assert store.add({'text': 'too long'}) is None and list(store.snapshot()) == ['e102']


def test_length_cutoff_keeps_valid_sibling_and_reports_safe_write_steps():
    batch = LLMResponse(None, tool_calls=[
        {'id': 'r', 'name': 'read_file', 'args': {'path': 'a'}},
        {'id': 'w', 'name': 'write_file', 'args': '{"content":"cut'},
    ], finish_reason='length')
    rt = FakeRuntime([batch, say('done')], tools=ALL_TOOLS)
    result = Agent(AgentSpec('a', 'p'), rt).run('t', 'write')
    assert result.ok and [c[0] for c in rt.tool_calls] == ['read_file']
    assert not pairing_errors(rt.chat_calls[-1]['messages'])
    text = replies(result)[-1]
    assert all(t in text for t in ['finish_reason=length', 'Nothing ran', 'skeleton', 'update_file', 'NEXT_2'])


def test_cached_usage_subset_survives_stage_and_report_aggregation(tmp_path):
    run = {'run_id': 'r', 'mode': 'offline', 'human': 'off', 'memory': 'off', 'scenario_ids': ['a', 'b']}
    (tmp_path / 'run.json').write_text(json.dumps(run))
    (tmp_path / 'suite.json').write_text('{}')
    for sid in run['scenario_ids']:
        directory = tmp_path / 'scenarios' / sid
        directory.mkdir(parents=True)
        usage = token_totals([{'kind': 'llm', 'tokens': {'prompt_tokens': 12, 'cached_tokens': 4}},
                              {'kind': 'llm', 'tokens': {'prompt_tokens': 5, 'completion_tokens': 3}},
                              {'kind': 'llm', 'stage': 'review', 'tokens': {'prompt_tokens': 2}},
                              {'kind': 'task', 'tokens': {'cached_tokens': 4}}])
        (directory / 'result.json').write_text(json.dumps({'scenario_id': sid, 'status': 'ok', 'tokens': usage}))
    report = generate_report(tmp_path)
    assert report['tokens']['execution'] == {'prompt_tokens': 34, 'completion_tokens': 6, 'cached_tokens': 8}
    assert 'cached_tokens' not in report['tokens']['review']
    assert '"cached_tokens": 8' in (tmp_path / 'report.md').read_text()


def test_manual_goal_continuation_keeps_ids_after_an_unrelated_goal(tmp_path):
    rt = FakeRuntime([call('read_file', {'path': 'first'}), RuntimeError('disconnect'),
                      call('read_file', {'path': 'second'}), say('finished'),
                      call('read_evidence', {'id': 'e1'}), say('recovered')],
                     tools=ALL_TOOLS, results={'read_file': lambda a: ok('body-' + a['path'])}, root=tmp_path)
    team = Team(rt, goal_policy=GoalPolicy(recovery_rounds=1), spec_overrides=CONTEXT, id_prefix='t')
    assert team.assign('goal one').stop_reason == 'llm_error'
    assert team.assign('goal two').ok
    result = team.continue_goal('t-1')
    assert result.ok and replies(result)[-1] == 'body-first'
    assert 'body-second' not in str(rt.chat_calls[-2:])


def test_evicted_ids_disappear_from_markers_and_unknown_id_advice(monkeypatch):
    monkeypatch.setattr(EvidenceStore, 'MAX_ITEMS', 1)
    rt = FakeRuntime([call('web_fetch', {'url': 'one'}), call('web_fetch', {'url': 'two'}),
                      call('read_evidence', {'id': 'e1'}), say('done')],
                     tools=ALL_TOOLS, results={'web_fetch': ok('body' * 4000)})
    result = Agent(AgentSpec('a', 'p', context_chars=8000, tool_result_chars=400), rt).run('g', 'task')
    assert 'Full tool evidence: e1' in str(rt.chat_calls[1]['messages'])
    second = str(rt.chat_calls[2]['messages'])
    assert 'Full tool evidence: e1' not in second and 'Full tool evidence: e2' in second
    error = replies(result)[-1]
    assert 'Unknown evidence ID' in error and 'e1' not in error and 'e2' in error and 'two' in error


def test_web_approval_reserves_only_at_execution_and_refunds_cache():
    budget = GoalBudget(GoalPolicy(web_calls_per_agent=1), 'a')
    rt = FakeRuntime([call('web_fetch', {'url': 'a'}), say('done')], tools=ALL_TOOLS,
                     results={'web_fetch': ok('[source-status: available; cache-hit]\nsource')})
    agent = Agent(AgentSpec('a', 'p', approval_tools=frozenset({'web_fetch'})), rt, budget_provider=lambda _: budget)
    pause = agent.run('g', 'task')
    assert pause.waiting_for_human and budget.web_calls == 0
    assert agent.resume(pause.suspension, approved=True).ok
    assert len(rt.tool_calls) == 1 and budget.web_calls == 0 and budget.can_web('a')


def test_delegate_hidden_on_consultation_max_depth_and_wait_cycle(tmp_path):
    # pm -> qa (depth 1) -> dev-1 (depth 2, max_depth=2); dev-1 also has only qa as target (cycle)
    # and during ask_pm consultation pm cannot delegate either.
    rt = FakeRuntime([
        call('delegate', {'agent': 'qa', 'task': 'check'}),
        call('delegate', {'agent': 'dev-1', 'task': 'fix'}),
        call('ask_pm', {'question': 'how?'}),
        say('use approach A'),  # pm consultation
        say('fixed'),  # dev-1
        say('verified'),  # qa
        say('done'),  # pm
    ], tools=ALL_TOOLS, root=tmp_path)
    team = Team(rt, max_depth=2, spec_overrides=CONTEXT)
    assert team.assign('ship').ok
    # chat_calls: 0=pm, 1=qa (depth 1, can delegate to dev-1), 2=dev-1 (depth 2 + cycle), 3=pm consult
    assert 'delegate' in names(rt.chat_calls[0])
    assert 'delegate' in names(rt.chat_calls[1])
    assert 'delegate' not in names(rt.chat_calls[2])
    assert 'delegate' not in names(rt.chat_calls[3])

    # Cycle alone hides delegate even with ample max_depth (qa waits on dev-1, dev-1 only targets qa).
    rt2 = FakeRuntime([
        call('delegate', {'agent': 'qa', 'task': 'check'}),
        call('delegate', {'agent': 'dev-1', 'task': 'fix'}),
        say('fixed'), say('verified'), say('done'),
    ], tools=ALL_TOOLS, root=tmp_path)
    assert Team(rt2, max_depth=5).assign('ship').ok
    assert 'delegate' not in names(rt2.chat_calls[2])


def test_direct_member_run_falls_back_when_task_id_unknown_to_team(tmp_path):
    rt = FakeRuntime([call('read_file', {'path': 'a'}), call('read_evidence', {'id': 'e1'}), say('ok')],
                     tools=ALL_TOOLS, root=tmp_path)
    team = Team(rt, spec_overrides=CONTEXT)
    res = team.members['pm'].agent.run('adhoc-1', 'inspect')
    assert res.ok and replies(res)[-1] == 'read_file ok'


def test_length_cutoff_handles_non_object_json_args():
    batch = LLMResponse(None, tool_calls=[{'id': 'w', 'name': 'write_file', 'args': None}], finish_reason='length')
    rt = FakeRuntime([batch, say('done')], tools=ALL_TOOLS)
    res = Agent(AgentSpec('a', 'p'), rt).run('t', 'write')
    assert res.ok and 'finish_reason=length' in replies(res)[0] and 'NEXT_2' in replies(res)[0]
