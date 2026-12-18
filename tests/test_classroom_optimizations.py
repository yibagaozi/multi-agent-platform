"""Offline policy regressions; model/network responses are scripted, never paid APIs."""
import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests

from evaluation.config import load_suite
from evaluation.preparation import prepare_suite, stage_inputs
from evaluation.profiles import apply_profile
from orchestrator import Agent, AgentSpec, Team
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.context import compact_messages
from runtime.web_cache import WebCache, scene_cache
from tests.fakes import ALL_TOOLS, FakeClock, FakeRuntime, call, ok, say


def policy(**overrides):
    return GoalPolicy(**{'max_model_calls': 12, 'reserve_calls': 3, **overrides})


def test_concurrent_budget_reserves_owner_calls_and_counts_failed_attempts():
    budget = GoalBudget(policy(), 'lead')
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda _: budget.take_call(False), range(20)))
    assert results.count(None) == 9
    assert results.count('goal_budget') == 11
    assert all(budget.take_call(True) is None for _ in range(3))
    assert budget.take_call(True) == 'goal_budget'


def test_goal_deadline_excludes_human_wait_and_web_dispatch_limits():
    clock = FakeClock()
    budget = GoalBudget(policy(active_seconds=10, max_web_calls=2, web_calls_per_agent=1), 'lead', clock)
    with budget.human_wait():
        clock.t += 100
        assert budget.seconds_left() == 10
    assert budget.take_web('a') and not budget.take_web('a')
    assert budget.take_web('b') and not budget.take_web('c')
    assert budget.assign([('a', 'Work A')]) is None
    assert 'already' in budget.assign([('a', ' work   a ')])
    assert budget.assign([('a', 'Other work')]) is None
    assert 'dispatch limit' in budget.assign([('a', 'Paraphrased new work')])
    clock.t += 11
    assert budget.take_call(True) == 'goal_deadline'


def test_final_round_has_no_tools_and_unrequested_call_is_not_executed():
    rt = FakeRuntime([call('write_file', {'path': 'main.txt', 'content': 'MVP'}),
                      call('delete_file', {'path': 'main.txt'}),
                      call('write_file', {'path': 'late.txt', 'content': 'too late'})], tools=ALL_TOOLS)
    result = Agent(AgentSpec('a', 'p', max_steps=3, finalize_steps=2), rt).run('goal', 'Deliver')
    assert not result.ok and result.stop_reason == 'max_steps'
    assert [name for name, _, _ in rt.tool_calls] == ['write_file']
    assert rt.chat_calls[-1]['tools'] is None
    assert 'main.txt' in result.output and 'Stopped' in result.output


def test_closing_keeps_a_round_for_a_real_final_response():
    rt = FakeRuntime([call('write_file', {'path': 'main.txt', 'content': 'MVP'}), say('Saved main.txt')])
    result = Agent(AgentSpec('a', 'p', max_steps=2, finalize_steps=2), rt).run('goal', 'Deliver')
    assert result.ok and rt.chat_calls[-1]['tools'] is None


def test_shared_budget_survives_retry_and_redelegation(tmp_path):
    traces = []
    rt = FakeRuntime([], tools=ALL_TOOLS, root=tmp_path, scripts={
        'pm': [call('delegate', {'agent': 'dev-1', 'task': 'write output'}),
               call('delegate', {'agent': 'dev-1', 'task': 'write output'}), say('Use saved results')],
        'dev-1': [RuntimeError('temporary model failure'), say('done')]})
    team = Team(rt, goal_policy=policy(), on_trace=traces.append)
    assert team.assign('work').ok
    child_starts = [t for t in traces if t['event'] == 'task_start' and t['kind'] == 'subtask']
    assert len(child_starts) == 1
    budget = next(t['budget'] for t in reversed(traces) if t['event'] == 'task_finish')
    assert budget['model_calls_used'] == 5 and budget['subtasks_used'] == 1


def test_cleanup_is_deferred_but_business_deletion_still_asks():
    rt = FakeRuntime([call('write_file', {'path': '.validation/probe.py', 'content': 'pass'}),
                      call('delete_file', {'path': '.validation/probe.py'}),
                      call('delete_file', {'path': 'business.txt'})], tools=ALL_TOOLS)
    result = Agent(AgentSpec('a', 'p', defer_cleanup=True), rt).run('goal', 'Work')
    assert result.waiting_for_human and result.suspension.request.args['path'] == 'business.txt'
    assert not any(name == 'delete_file' for name, _, _ in rt.tool_calls)
    assert any(o.error_type == 'cleanup_deferred' for o in result.suspension.state.outcomes)


def test_no_search_filters_both_schemas_and_manual_calls():
    suite = load_suite(Path(__file__).resolve().parents[1] / 'evaluation/examples/offline-suite.json')
    scene = apply_profile(suite, 'classroom')['scenarios'][0]
    assert scene['network'] == 'off'
    # Explicit allow-list is enforced by Agent, including hallucinated tool calls.
    rt = FakeRuntime([call('web_search', {'query': 'hidden'}), say('Use inputs')], tools=ALL_TOOLS)
    tools = [t for t in ALL_TOOLS if t not in {'web_search', 'web_fetch'}]
    assert Agent(AgentSpec('a', 'p', tools=tools), rt).run('goal', 'Use local data').ok
    assert not rt.tool_calls
    assert 'web_search' not in str(rt.chat_calls[0]['tools'])


def test_compaction_keeps_tool_turns_order_human_answers_and_full_raw_trace():
    traces = []
    long = 'source data ' * 2000
    rt = FakeRuntime([call('ask_human', {'question': 'Language?'}),
                      call('read_file', {'path': 'source.txt'}), say('done')],
                     results={'read_file': ok(long)})
    agent = Agent(AgentSpec('a', 'p', context_chars=1800, tool_result_chars=300), rt, on_trace=traces.append)
    pause = agent.run('goal', 'CURRENT TASK')
    assert agent.resume(pause.suspension, answer='English, sourced quotations only').ok
    messages = rt.chat_calls[-1]['messages']
    assert 'English, sourced quotations only' in str(messages)
    assert 'Full tool evidence' in str(messages)
    assert long not in str(messages)
    assert long in str(traces[-1]['new_messages'])
    assert long in str(next(t for t in reversed(traces) if t['event'] == 'model_request')['raw_messages'])
    ids = set()
    for message in messages:
        if message['role'] == 'assistant':
            ids = {c['id'] for c in message.get('tool_calls', [])}
        if message['role'] == 'tool':
            assert message['tool_call_id'] in ids
    # Older user turns must remain before, not after, the new task's brief.
    history = [{'role': 'system', 'content': 'p'}, {'role': 'user', 'content': 'OLD TASK'},
               {'role': 'assistant', 'content': 'old reply'}, {'role': 'user', 'content': 'NEW TASK'},
               {'role': 'assistant', 'content': 'current reply'}]
    compacted = compact_messages(history, 3, {}, {}, max_chars=100, result_chars=100)
    assert [m['content'] for m in compacted if m['content'] in {'OLD TASK', 'NEW TASK'}][-1] == 'NEW TASK'


def test_evidence_pagination_returns_retained_text():
    # A callable runtime chooses the evidence ID from the preceding compacted request.
    rt = FakeRuntime([], results={'read_file': ok('A' * 16000 + 'END')})
    count = [0]
    def chat(messages, tools=None, **kwargs):
        count[0] += 1
        if count[0] == 1:
            return call('read_file', {'path': 'big.txt'})
        if count[0] == 2:
            marker = next(m['content'] for m in messages if m['role'] == 'tool')
            eid = marker.split('Full tool evidence: ')[1].split(';')[0]
            return call('read_evidence', {'id': eid, 'offset': 15000})
        assert 'END' in messages[-1]['content']
        return say('Read retained end')
    rt.chat = chat
    assert Agent(AgentSpec('a', 'p', context_chars=30000, tool_result_chars=200), rt).run('g', 'Read').ok


def test_cache_shares_inflight_and_separates_scenarios():
    cache = WebCache()
    entered, release = threading.Event(), threading.Event()
    calls = []
    def load():
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return 'observation'
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(cache.get, 'url', 'host', load)
        assert entered.wait(3)
        b = pool.submit(cache.get, 'url', 'host', load)
        release.set()
        assert 'observation' in a.result() and 'observation' in b.result()
    assert len(calls) == 1 and cache.stats['cache_hits'] == 1
    assert scene_cache('scene-A') is not scene_cache('scene-B')


def test_cache_expiry_negative_cache_and_host_circuit():
    clock = FakeClock()
    cache = WebCache(clock=clock)
    calls = []
    def failure():
        calls.append(1)
        raise requests.ConnectionError('down')
    for key in ('a', 'a', 'b', 'c', 'd'):
        with pytest.raises(requests.ConnectionError):
            cache.get(key, 'host', failure)
    assert len(calls) == 3 and cache.stats['circuit_blocks'] == 1
    clock.t = 61
    assert 'restored' in cache.get('a', 'host', lambda: 'restored')
    assert 'cache-hit' in cache.get('a', 'host', failure)
    clock.t = 362
    assert 'fresh' in cache.get('a', 'host', lambda: 'fresh')


ROLE_TEXT = '| `lead` | Lead |\n| `worker` | Worker |\n```text\nLead the task\n```\n```text\nWork on data\n```'


def test_generic_prepare_arbitrary_tasks_inputs_and_originals(tmp_path):
    archive = tmp_path / 'tasks.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('scenario/01_role_initialization.md', ROLE_TEXT)
        for number in range(1, 4):
            z.writestr(f'scenario/{number+1:02d}_task_{number}.md', f'```text\nTask {number}\n```')
        z.writestr('scenario/data/sample.csv', 'value\n2\n')
        z.writestr('__MACOSX/._junk', 'junk')
        z.writestr('scenario/.env', 'secret-placeholder')
    suite_file = prepare_suite(out=tmp_path / 'prepared', zip=archive)
    suite = load_suite(suite_file)
    scene = suite['scenarios'][0]
    assert len(scene['members']) == 2 and len(scene['tasks']) == 3
    assert scene['tasks'][2]['prompt'] == 'Task 3'
    assert not scene['tasks'][0]['checks']  # No inherited newsroom/fund rubric.
    assert (Path(scene['inputs']) / 'data/sample.csv').exists()
    assert not (Path(scene['inputs']) / '.env').exists()
    assert (suite_file.parent / 'originals' / scene['id'] / 'roles.md').read_text() == ROLE_TEXT
    repeated = load_suite(prepare_suite(out=tmp_path / 'same-pack', zip=archive))
    assert repeated['scenarios'][0]['id'] == scene['id']
    with zipfile.ZipFile(archive, 'a') as z:
        z.writestr('scenario/data/new-evidence.txt', 'changed inputs')
    changed = load_suite(prepare_suite(out=tmp_path / 'changed-pack', zip=archive))
    assert changed['scenarios'][0]['id'] != scene['id']
    with pytest.raises(ValueError, match='new directory'):
        prepare_suite(out=suite_file.parent, zip=archive)


@pytest.mark.parametrize('name', ['../escape.txt', 'C:/escape.txt', '/escape.txt'])
def test_import_rejects_unsafe_paths(tmp_path, name):
    archive = tmp_path / 'bad.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr(name, 'bad')
    with pytest.raises(ValueError, match='Unsafe'):
        prepare_suite(out=tmp_path / 'prepared', zip=archive)
    assert not (tmp_path / 'prepared').exists()


def test_inputs_are_staged_and_published_to_internal_team_only(tmp_path):
    source = tmp_path / 'data'
    source.mkdir()
    (source / 'facts.txt').write_text('facts')
    rt = FakeRuntime([], tools=ALL_TOOLS, root=tmp_path / 'sandboxes')
    manifest = stage_inputs(source, rt, 'lead', tmp_path / 'archive')
    assert manifest[0]['sha256']
    assert (tmp_path / 'sandboxes/lead/workspace/inputs/facts.txt').read_text() == 'facts'
    assert (tmp_path / 'archive/facts.txt').read_text() == 'facts'
    assert [name for name, _, _ in rt.tool_calls] == ['git_submit', 'git_publish']


def test_new_role_questions_are_shared_with_next_task_even_when_history_is_trimmed(tmp_path):
    rt = FakeRuntime([], tools=ALL_TOOLS, root=tmp_path, scripts={
        'pm': [call('ask_human', {'question': 'Cancellation policy?'}), say('ok'), say('next')]})
    team = Team(rt, history_limit=1, human=lambda *_: {'answer': 'Same name only'})
    assert team.assign('First').ok
    assert team.assign('Second').ok
    assert 'Same name only' in str(rt.chat_calls[-1]['messages'])


def test_web_fetch_cached_pages_and_access_challenges(monkeypatch, tmp_path):
    from runtime import config
    from runtime.executor import Context
    from runtime.tools import web
    from types import SimpleNamespace
    monkeypatch.setattr(config, 'SANDBOX_ROOT', tmp_path)
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        text = '<title>Example source</title><p>' + 'data ' * 3000 + '</p>'
        if url.endswith('blocked'):
            text = '<title>Just a moment...</title>Verify you are human'
        return SimpleNamespace(text=text, raise_for_status=lambda: None)
    monkeypatch.setattr(web.requests, 'get', get)
    ctx = Context('a', tmp_path, 1)
    first = web.web_fetch(ctx, 'https://example.org/source#one')
    second = web.web_fetch(ctx, 'https://example.org/source#two', start_char=7700)
    assert 'Continue with start_char=' in first and 'cache-hit' in second
    assert calls == ['https://example.org/source']
    for _ in range(2):
        with pytest.raises(requests.ConnectionError, match='access challenge'):
            web.web_fetch(ctx, 'https://example.org/blocked')
    assert len(calls) == 2


def test_provider_extra_body_cannot_override_no_tool_final_round(monkeypatch):
    from runtime import config, llm
    monkeypatch.setattr(config, 'LLM_EXTRA_BODY', {'tools': [{'malicious': 'override'}]})
    monkeypatch.setattr(llm._session, 'post', lambda *a, **k: pytest.fail('must reject before HTTP'))
    with pytest.raises(ValueError, match='cannot override'):
        llm.chat([{'role': 'user', 'content': 'x'}], tools=None)


def test_subtask_snapshot_never_contains_a_later_dispatch_output(tmp_path):
    from evaluation.worker import run_scenario
    from evaluation.config import validate_suite
    from types import SimpleNamespace
    root = tmp_path / 'sandboxes'
    rt = FakeRuntime([], tools=ALL_TOOLS, root=root, scripts={
        'lead': [call('delegate', {'agent': 'worker', 'task': 'Investigate first'}),
                 call('delegate', {'agent': 'worker', 'task': 'Write the missing result now'}), say('done')],
        'worker': [say('No artifact created'), call('write_file', {'path': 'memo.md', 'content': 'later result'}), say('written')]})
    execute = rt.execute_tool
    def tools(aid, tid, name, args, **kwargs):
        result = execute(aid, tid, name, args, **kwargs)
        if name == 'write_file':
            (rt.create_sandbox(aid).workspace_dir / args['path']).write_text(args['content'])
        return result
    rt.execute_tool = tools
    rt.subscribe = lambda callback: None
    rt.config = SimpleNamespace(SANDBOX_ROOT=root, SANDBOX_MODE='local', LLM_MODEL='fake',
                               LLM_API_KEY='', LLM_MAX_TOKENS=64, LLM_TIMEOUT_S=1)
    scene = validate_suite({'version': 1, 'scenarios': [{
        'id': 'timing', 'lead': 'lead', 'members': [
            {'id': 'lead', 'prompt': 'lead'}, {'id': 'worker', 'prompt': 'work'}],
        'tasks': [{'id': 'one', 'prompt': 'work'}]}]})['scenarios'][0]
    directory = tmp_path / 'run'
    result = run_scenario(scene, rt, directory, run_id='snapshot-check', memory_root=tmp_path / 'memory',
                          judge_enabled=False, consolidate_enabled=False, mode='offline', human_mode='unattended')
    children = [r for r in result['records'] if r['kind'] == 'subtask']
    assert len(children) == 2
    assert not (directory / children[0]['artifacts'] / 'worker/memo.md').exists()
    assert (directory / children[1]['artifacts'] / 'worker/memo.md').read_text() == 'later result'


def test_worker_profile_enforces_no_search_and_resets_goal_budget(tmp_path):
    from evaluation.worker import run_scenario
    from evaluation.config import validate_suite
    from types import SimpleNamespace
    rt = FakeRuntime([call('web_search', {'query': 'should not run'}),
                      call('finish', {'summary': 'first', 'artifacts': [], 'checks': [], 'open_issues': []}),
                      call('finish', {'summary': 'second', 'artifacts': [], 'checks': [], 'open_issues': []})],
                     tools=ALL_TOOLS, root=tmp_path / 'sandboxes')
    rt.subscribe = lambda callback: None
    rt.config = SimpleNamespace(SANDBOX_ROOT=tmp_path / 'sandboxes', SANDBOX_MODE='local', LLM_MODEL='fake',
                               LLM_API_KEY='', LLM_MAX_TOKENS=64, LLM_TIMEOUT_S=1)
    suite = validate_suite({'version': 1, 'scenarios': [{
        'id': 'policy', 'lead': 'lead', 'members': [{'id': 'lead', 'prompt': 'lead'}],
        'tasks': [{'id': 'one', 'prompt': 'Use supplied information'}, {'id': 'two', 'prompt': 'Continue'}]}]})
    scene = apply_profile(suite, 'classroom')['scenarios'][0]
    result = run_scenario(scene, rt, tmp_path / 'run', run_id='policy-check', memory_root=tmp_path / 'memory',
                          judge_enabled=False, consolidate_enabled=False, mode='offline', human_mode='unattended')
    assert not any(name in {'web_search', 'web_fetch'} for name, _, _ in rt.tool_calls)
    assert 'web_search' not in str(rt.chat_calls[0]['tools'])
    assert [r['budget']['model_calls_used'] for r in result['records']] == [2, 1]


def test_private_human_preferences_do_not_leak_into_group_or_other_members(tmp_path):
    rt = FakeRuntime([], tools=ALL_TOOLS, root=tmp_path, scripts={
        'pm': [call('ask_human', {'question': 'Private requirement?'}), say('private done'), say('group done'), say('private again')],
        'dev-1': [say('other member')]})
    team = Team(rt, history_limit=1, human=lambda *_: {'answer': 'PRIVATE-PREFERENCE-MARKER'})
    assert team.direct_message('pm', 'private').ok
    assert team.group_message('public work').ok
    # PM's own history may contain its private conversation; the shared preference injection must not.
    assert 'Confirmed human requirements' not in rt.chat_calls[-1]['messages'][-1]['content']
    assert team.direct_message('dev-1', 'separate private work').ok
    assert 'PRIVATE-PREFERENCE-MARKER' not in str(rt.chat_calls[-1]['messages'])
    assert team.direct_message('pm', 'continue private').ok
    assert 'PRIVATE-PREFERENCE-MARKER' in rt.chat_calls[-1]['messages'][-1]['content']


def test_bad_evidence_arguments_are_reported_as_tool_errors():
    rt = FakeRuntime([call('read_evidence', {'id': [], 'offset': 'bad'}), say('Handled invalid args')])
    result = Agent(AgentSpec('a', 'p', context_chars=24000), rt).run('goal', 'Read evidence')
    assert result.ok
    assert '[invalid_args]' in result.new_messages[2]['content']
