import hashlib
import json
from pathlib import Path

import pytest

from orchestrator import TaskProgress, Team, ToolOutcome
from orchestrator.budget import GoalPolicy
from orchestrator.delivery import workspace_digest
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, ok, say


def test_observations_preserve_errors_and_distinguish_unknown_from_no_change():
    facts = TaskProgress.from_outcomes([
        ToolOutcome('write_file', {'path': './a'}, True, None),
        ToolOutcome('update_file', {'path': 'a'}, True, None),
        ToolOutcome('write_file', {}, False, 'invalid_args', output_excerpt='Bad JSON'),
        ToolOutcome('update_file', {}, False, 'invalid_args', output_excerpt='Snippet not found'),
        ToolOutcome('run_tests', {}, False, 'runtime_error', output_excerpt='2 failed'),
        ToolOutcome('web_search', {}, True, None),
        ToolOutcome('web_fetch', {}, False, 'network_error'),
        ToolOutcome('web_fetch', {}, False, 'research_budget'),
    ])
    assert facts.successful_writes == ['a']
    assert facts.failed_edits == 2 and facts.last_edit_error == 'Snippet not found'
    assert (facts.web_ok, facts.web_failed, facts.web_budget_rejected) == (1, 1, 1)
    assert 'last check: run_tests failed' in facts.header('qa')
    facts.compare_workspace({}, None)
    assert 'changed: unknown' in facts.header('qa')
    facts.compare_workspace({'a': b'old', 'b': b'gone'}, {'a': b'new', 'c': b'new'})
    assert facts.changed_paths == ['a', 'c'] and facts.deleted_paths == ['b']
    assert 'changed: a, c | deleted: b' in facts.header('qa')
    later = TaskProgress.from_outcomes([ToolOutcome('run_tests', {}, True, None),
                                       ToolOutcome('run_python', {}, True, None)])
    merged = TaskProgress.combine([facts, later])
    assert merged.checks['run_tests'].count == 2 and merged.checks['run_tests'].last_ok
    assert merged.checks['run_tests'].last_failure == '2 failed'
    assert 'last check: run_python ok' in merged.header('qa')
    assert not facts.checks['run_tests'].last_ok


def test_unavailable_sandbox_after_inventory_keeps_digest_unknown(tmp_path, monkeypatch):
    runtime = FakeRuntime([], root=tmp_path)
    lookup = runtime.create_sandbox

    def inventory_only(agent):
        monkeypatch.setattr(runtime, 'create_sandbox', unavailable)
        return lookup(agent)

    def unavailable(agent):
        raise RuntimeError('sandbox stopped')

    monkeypatch.setattr(runtime, 'create_sandbox', inventory_only)
    assert workspace_digest(runtime, 'dev') is None


def test_parallel_facts_precede_worker_claims_even_in_an_excerpt(tmp_path):
    traces = []
    jobs = [{'agent': f'dev-{i}', 'task': 'change the file'} for i in range(1, 4)]
    scripts = {j['agent']: [call('update_file', {'path': 'a'}), say('verified ' * 400)] for j in jobs}
    runtime = FakeRuntime([call('delegate', {'assignments': jobs}), say('done')], tools=ALL_TOOLS,
                          scripts=scripts, root=tmp_path, results={
                              'update_file': fail('invalid_args', 'Snippet not found\n' * 200),
                              'git_submit': fail('runtime_error', 'cannot save')})
    result = Team(runtime, goal_policy=GoalPolicy(), on_trace=traces.append,
                  spec_overrides={'context_chars': 16000, 'tool_result_chars': 300}).assign('update')
    assert result.ok and not result.progress.branch_saved
    assert result.progress.branch_error == 'cannot save'
    assert result.progress.failed_edits == 0  # independent of workers
    messages = runtime.chat_calls[-1]['messages']
    assert messages[-1]['role'] == 'user' and messages[-2]['role'] == 'tool'
    text = messages[-2]['content']
    for job, line in zip(jobs, text.splitlines()[:3], strict=True):
        assert len(line) < 300 and line.startswith('[facts] ' + job['agent'])
        assert 'changed: none | failed edits: 1 (last: Snippet not found' in line
        assert 'saved to branch: no' in line
    events = [e for e in traces if e['event'] == 'task_progress']
    assert len(events) == 4 and events[-1]['kind'] == 'goal'
    assert all(e['progress']['failed_edits'] == 1 for e in events[:-1])
    json.dumps(events)


def test_goal_digest_and_outcomes_span_recovery_and_are_actor_local(tmp_path):
    def write(args):
        (runtime.create_sandbox('pm').workspace_dir / args['path']).write_text('ok')
        return ok()

    runtime = FakeRuntime([call('write_file', {'path': 'a'}), call('write_file', {'path': 'b'}),
                           say('done')], tools=ALL_TOOLS, root=tmp_path, results={'write_file': write})
    team = Team(runtime, goal_policy=GoalPolicy(recovery_rounds=1, recovery_calls=2),
                spec_overrides={'max_steps': 1})
    result = team.assign('build')
    assert result.ok and len(result.attempts) == 2
    assert result.progress.changed_paths == result.progress.successful_writes == ['a', 'b']
    assert result.progress.branch_saved


R3 = (Path(__file__).resolve().parents[1] / '.evaluation/midtest-1797559386000/runs'
      / 'run-c7dc5bf385da4a37/scenarios/scenario_1_software_engineering')


@pytest.mark.skipif(not R3.exists(), reason='local R3 Mid Test recording unavailable')
def test_r3_dev_handoff():
    """The worker fast-forwarded to the prior lead snapshot at events-230."""
    task = 'run-c7dc5bf385da4a37-scenario_1_software_engineering-2.1'

    def records(filename):
        with (R3 / filename).open(encoding='utf-8') as stream:
            for line in stream:
                row = json.loads(line)
                if row.get('task_id') == task and row.get('agent_id') == 'dev':
                    yield row

    def digest(directory, actor):
        files = json.loads((directory / 'manifest.json').read_text())
        recorded = {f['path']: f['sha256'] for f in files if f['agent_id'] == actor}
        actual = {path: hashlib.sha256((directory / actor / path).read_bytes()).hexdigest()
                  for path in recorded}
        assert actual == recorded
        return actual

    git = [e for e in records('events.jsonl') if e['kind'] == 'tool' and e['name'].startswith('git_')]
    assert git[1]['name'] == 'git_merge' and 'Fast-forward' in git[1]['output_summary']
    assert git[-1]['name'] == 'git_submit' and 'No changes to commit' in git[-1]['output_summary']
    outcomes = []
    for e in records('trace.jsonl'):
        if e['event'] == 'tool_result':
            output = e['message']['content'].removeprefix(f"[{e['error_type']}] ")
            outcomes.append(ToolOutcome(e['name'], e['args'] if isinstance(e['args'], dict) else {},
                                        e['ok'], e['error_type'], output_excerpt=output[:1000]))
    facts = TaskProgress.from_outcomes(outcomes)
    before = digest(R3 / 'artifacts/task-1', 'lead')
    assert len(before) == 4
    facts.compare_workspace(before, digest(R3 / 'subtask-artifacts' / task, 'dev'))
    facts.branch_saved = git[-1]['ok']
    print(facts.header('dev'))
    assert facts.changed_paths == [] and facts.successful_writes == []
    assert facts.failed_edits == 4 and 'Snippet not found' in facts.last_edit_error
    assert sum(o.name == 'update_file' and not o.ok for o in outcomes) == 4


def test_unprofiled_team_skips_digests(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError('raw tasks should not scan the workspace')

    monkeypatch.setattr('orchestrator.team.workspace_digest', forbidden)
    rt = FakeRuntime([say('done')], tools=ALL_TOOLS, root=tmp_path)
    assert Team(rt).assign('test').progress.changed_paths is None


def test_dot_directory_write_is_an_edit_and_vcs_files_are_not(tmp_path):
    def write(args):
        root = rt.create_sandbox('dev-1').workspace_dir
        (root / '.validation').mkdir()
        (root / args['path']).write_text('checks')
        (root / '.git').mkdir()
        (root / '.git/HEAD').write_text('internal')
        return ok()

    path = '.validation/fact_check_report.md'
    rt = FakeRuntime([call('delegate', {'agent': 'dev-1', 'task': 'write'}),
                      call('write_file', {'path': path}), say('saved'), say('done')],
                     tools=ALL_TOOLS, root=tmp_path, results={'write_file': write})
    result = Team(rt, goal_policy=GoalPolicy()).assign('write')
    assert result.ok and 'changed: ' + path in str(result.new_messages)
    assert 'No visible deliverable' not in str(result.new_messages)
    assert not result.delivery['files']
    assert list(workspace_digest(rt, 'dev-1')) == [path]


def test_consultation_facts_belong_to_the_goal_once(tmp_path):
    rt = FakeRuntime([call('write_file', {'path': 'before'}),
                      call('delegate', {'agent': 'dev-1', 'task': 'ask'}),
                      call('ask_pm', {'question': 'which?'}), call('web_fetch', {'url': 'x'}),
                      call('write_file', {'path': 'during'}), say('A'), say('done'),
                      call('write_file', {'path': 'after'}), say('integrated')], tools=ALL_TOOLS, root=tmp_path)
    events = []
    result = Team(rt, goal_policy=GoalPolicy(), on_trace=events.append).assign('choose')
    assert result.ok and result.progress.web_ok == 1
    assert result.progress.successful_writes == ['before', 'during', 'after']
    assert [e['progress']['web_ok'] for e in events if e['event'] == 'task_progress'] == [0, 1]


def test_cache_only_subtask_with_many_inputs_keeps_no_change_warning(tmp_path):
    def run_tests(args):
        for name in ('__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'):
            (root / name).mkdir()
            (root / name / 'cache').write_text('generated')
        return ok()

    rt = FakeRuntime([call('delegate', {'agent': 'dev-1', 'task': 'fix'}),
                      call('update_file', {'path': 'a'}), call('run_tests', {}), say('done'), say('ok')],
                     tools=ALL_TOOLS, root=tmp_path,
                     results={'update_file': fail('invalid_args', 'missing'), 'run_tests': run_tests})
    root = rt.create_sandbox('dev-1').workspace_dir
    (root / 'input-manifest.json').write_text('{}')
    (root / 'inputs').mkdir()
    for i in range(201):
        (root / 'inputs' / str(i)).touch()
    result = Team(rt, goal_policy=GoalPolicy()).assign('fix')
    assert result.ok and workspace_digest(rt, 'dev-1') == {}
    assert 'changed: none | failed edits: 1' in str(result.new_messages)
    assert 'No visible deliverable files changed' in str(result.new_messages)
