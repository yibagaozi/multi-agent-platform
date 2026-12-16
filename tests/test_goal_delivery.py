"""Bounded automatic delivery and linked continuations, entirely offline."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator import Agent, AgentSpec, Team
from orchestrator.budget import GoalBudget, GoalPolicy
from tests.fakes import ALL_TOOLS, FakeClock, FakeRuntime, call, say


class FileRuntime(FakeRuntime):
    def __init__(self, responses, root):
        super().__init__(responses, root=root, tools=ALL_TOOLS)
        self.config = SimpleNamespace(SANDBOX_ROOT=root, SANDBOX_MODE='local', LLM_MODEL='fake',
                                      LLM_API_KEY='', LLM_MAX_TOKENS=64, LLM_TIMEOUT_S=1)
        self.subscribe = lambda callback: None

    def execute_tool(self, aid, tid, name, args, **kwargs):
        result = super().execute_tool(aid, tid, name, args, **kwargs)
        if result.ok and name == 'write_file':
            path = self.create_sandbox(aid).workspace_dir / args['path']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(args['content'], encoding='utf-8')
        return result


def budget(**overrides):
    return GoalPolicy(**{'max_model_calls': 2, 'reserve_calls': 0, 'recovery_rounds': 1,
                         'recovery_calls': 4, **overrides})


def empty():
    response = say('')
    response.finish_reason = 'stop'
    return response


def test_one_user_message_automatically_finishes_existing_files_under_one_goal(tmp_path):
    rt = FileRuntime([call('write_file', {'path': 'draft.md', 'content': 'initial'}),
                      call('write_file', {'path': 'analysis.md', 'content': 'analysis'}),
                      call('write_file', {'path': 'report.html', 'content': '<h1>Ready</h1>'}),
                      say('Delivered report.html')], tmp_path / 'work')
    traces = []
    team = Team(rt, id_prefix='delivery', goal_policy=budget(), on_trace=traces.append,
                spec_overrides={'max_steps': 2})
    result = team.group_message('Create analysis and report.html')
    assert result.ok and len(rt.chat_calls) == 4
    assert len({c['task_id'] for c in rt.chat_calls}) == 1
    assert len([t for t in traces if t['event'] == 'task_start' and t['kind'] == 'goal']) == 1
    assert len([t for t in traces if t['event'] == 'task_finish' and t['kind'] == 'goal']) == 1
    assert [a['ok'] for a in result.attempts] == [False, True]
    assert '程序交付摘要' in result.output and 'report.html' in result.output
    assert result.delivery['acceptance'] == 'not_assessed'
    assert (tmp_path / 'work/pm/workspace/draft.md').read_text() == 'initial'
    recovery = next(t for t in traces if t['event'] == 'goal_recovery')
    assert recovery['budget']['recovery_rounds_used'] == 1
    assert traces[-2]['event'] != 'task_start'


@pytest.mark.parametrize('content', ['', '  \n'])
def test_empty_last_response_gets_one_extra_tool_free_answer_after_budget_is_empty(content):
    response = empty()
    response.content = content
    rt = FakeRuntime([response, say('Saved result; validation remains pending')])
    shared = GoalBudget(budget(max_model_calls=1, recovery_rounds=0, final_response_calls=1), 'lead')
    spec = AgentSpec('lead', 'p', max_steps=1, finalize_steps=1, final_response_retries=1)
    result = Agent(spec, rt, budget_provider=lambda _: shared).run('goal', 'deliver')
    assert result.ok and result.steps == 2
    assert all(c['tools'] is None for c in rt.chat_calls)
    assert shared.snapshot()['base_model_calls'] == 1
    assert shared.snapshot()['final_response_calls_used'] == 1
    assert shared.snapshot()['model_calls_used'] == 2


def test_two_empty_final_responses_generate_real_file_handoff_without_false_success(tmp_path):
    rt = FileRuntime([empty(), empty()], tmp_path / 'work')
    team = Team(rt, goal_policy=budget(max_model_calls=1, recovery_rounds=0, final_response_calls=1),
                spec_overrides={'max_steps': 1, 'finalize_steps': 1, 'final_response_retries': 1})
    (rt.create_sandbox('pm').workspace_dir / 'actual.md').write_text('real artifact')
    result = team.assign('Deliver artifact')
    assert not result.ok and result.stop_reason == 'empty_final'
    assert len(rt.chat_calls) == 2
    assert 'actual.md' in result.output and '未记录到代码或测试工具结果' in result.output
    assert result.delivery['files'][0]['path'] == 'actual.md'
    assert result.delivery['source'] == 'program' and result.delivery['acceptance'] == 'not_assessed'


def test_supplementary_summary_does_not_skip_actual_automatic_integration(tmp_path):
    rt = FileRuntime([empty(), say('Existing files still need integration.'),
                      call('write_file', {'path': 'report.md', 'content': 'integrated'}), say('Delivered')], tmp_path / 'work')
    team = Team(rt, goal_policy=budget(max_model_calls=1, final_response_calls=1),
                spec_overrides={'max_steps': 1, 'finalize_steps': 1, 'final_response_retries': 1})
    result = team.assign('Deliver report.md')
    assert result.ok and len(rt.chat_calls) == 4 and len(result.attempts) == 2
    assert (tmp_path / 'work/pm/workspace/report.md').read_text() == 'integrated'
    assert result.attempts[0]['supplementary_final']


def test_extra_final_answer_cannot_execute_a_hallucinated_tool(tmp_path):
    rt = FileRuntime([empty(), call('write_file', {'path': 'forbidden.txt', 'content': 'no'})], tmp_path / 'work')
    team = Team(rt, goal_policy=budget(max_model_calls=1, recovery_rounds=0, final_response_calls=1),
                spec_overrides={'max_steps': 1, 'finalize_steps': 1, 'final_response_retries': 1})
    result = team.assign('Deliver')
    assert not result.ok
    assert not any(name == 'write_file' for name, _, _ in rt.tool_calls)
    assert not (tmp_path / 'work/pm/workspace/forbidden.txt').exists()


def test_recovery_is_bounded_and_blocks_research_and_new_delegation(tmp_path):
    rt = FileRuntime([call('write_file', {'path': 'draft.md', 'content': 'draft'}),
                      call('web_search', {'query': 'do not browse'}),
                      call('delegate', {'agent': 'dev-1', 'task': 'do not re-dispatch'}),
                      call('write_file', {'path': 'report.md', 'content': 'partial'})], tmp_path / 'work')
    team = Team(rt, goal_policy=budget(max_model_calls=1, recovery_calls=3),
                spec_overrides={'max_steps': 1})
    result = team.assign('Deliver')
    assert not result.ok and len(rt.chat_calls) == 4
    assert all(name not in {'web_search', 'web_fetch'} for name, _, _ in rt.tool_calls)
    assert not any(c['agent_id'] != 'pm' for c in rt.chat_calls)
    before = len(rt.chat_calls)
    with pytest.raises(ValueError, match='补做额度'):
        team.group_message('continue your work')
    assert len(rt.chat_calls) == before
    assert team._goals == 1


def test_manual_continue_reuses_goal_requirements_budget_and_cumulative_usage(tmp_path):
    rt = FileRuntime([RuntimeError('temporary outage'),
                      call('write_file', {'path': 'result.md', 'content': 'finished'}), say('done')], tmp_path / 'work')
    traces = []
    team = Team(rt, id_prefix='original', goal_policy=budget(), on_trace=traces.append)
    assert not team.group_message('ORIGINAL REQUIREMENTS').ok
    result = team.group_message('continue your work')
    assert result.ok and team._goals == 1
    assert {c['task_id'] for c in rt.chat_calls} == {'original-1'}
    assert 'ORIGINAL REQUIREMENTS' in str(rt.chat_calls[1]['messages'])
    assert result.steps == 3 and result.usage['prompt_tokens'] == 20
    assert len([e for e in rt.events if e['kind'] == 'task' and e['name'] == 'goal']) == 1
    assert len([e for e in rt.events if e['kind'] == 'task_update']) == 1
    assert len([e for e in traces if e['event'] == 'task_resume']) == 1
    with pytest.raises(ValueError, match='already'):
        team.group_message('继续')
    assert len(rt.chat_calls) == 3


def test_recovery_pauses_manual_idle_without_erasing_prior_active_time():
    clock = FakeClock()
    shared = GoalBudget(budget(active_seconds=5, recovery_seconds=3), 'lead', clock)
    clock.t = 5
    assert shared.take_call(True) == 'goal_deadline'
    shared.freeze()
    clock.t = 100
    assert shared.begin_recovery()
    assert shared.snapshot()['continuation_wait_seconds'] == 95
    assert shared.seconds_left() == 3
    clock.t += 3
    assert shared.take_call(True) == 'goal_deadline'
    assert not shared.begin_recovery()


def make_scene():
    from evaluation.config import validate_suite
    return validate_suite({'version': 1, 'scenarios': [{
        'id': 'delivery', 'lead': 'lead', 'members': [{'id': 'lead', 'prompt': 'Deliver'}],
        'goal_policy': {'max_model_calls': 2, 'reserve_calls': 0, 'recovery_rounds': 1, 'recovery_calls': 4},
        'spec_overrides': {'max_steps': 2},
        'tasks': [{'id': 'original', 'prompt': 'Create result.md',
                   'checks': [{'type': 'file_exists', 'path': 'result.md'}], 'criteria': []}]}]})['scenarios'][0]


def test_worker_upserts_continuation_without_inflating_completion_denominator(tmp_path):
    from evaluation.worker import run_scenario
    scene = make_scene()
    rt = FileRuntime([RuntimeError('outage'),
                      call('write_file', {'path': 'result.md', 'content': 'finished'}), say('done')], tmp_path / 'work')
    commands = iter([{'id': 'must-not-be-a-new-goal', 'prompt': 'continue your work'}, None])
    directory = tmp_path / 'run'
    result = run_scenario(scene, rt, directory, run_id='linked', memory_root=tmp_path / 'memory',
                          next_task=lambda: next(commands), judge_enabled=False, consolidate_enabled=False,
                          mode='offline', human_mode='unattended')
    assert result['summary']['goal']['assigned'] == 1
    assert result['summary']['goal']['confirmed_completed'] == 1
    row = result['records'][0]
    assert row['task_key'] == 'original' and row['execution_ok']
    assert len(row['revisions']) == 1 and row['revisions'][0]['acceptance_status'] == 'failed'
    assert len(scene['tasks']) == 1
    assert (directory / 'artifacts/original/manifest.json').exists()
    assert not (directory / 'artifacts/original/lead/result.md').exists()
    assert (directory / row['artifacts'] / 'lead/result.md').read_text() == 'finished'
    assert (directory / row['delivery_report']).exists()


def test_worker_automatically_delivers_without_a_second_user_message(tmp_path):
    from evaluation.worker import run_scenario
    scene = make_scene()
    rt = FileRuntime([call('write_file', {'path': 'draft.md', 'content': 'draft'}),
                      call('read_file', {'path': 'draft.md'}),
                      call('write_file', {'path': 'result.md', 'content': 'done'}), say('Delivered')], tmp_path / 'work')
    result = run_scenario(scene, rt, tmp_path / 'run', run_id='automatic', memory_root=tmp_path / 'memory',
                          judge_enabled=False, consolidate_enabled=False, mode='offline', human_mode='unattended')
    assert len(result['records']) == 1 and result['records'][0]['execution_ok']
    assert result['summary']['goal']['assigned'] == 1
    assert len(result['records'][0]['attempts']) == 2
    assert result['records'][0]['budget']['model_calls_used'] == 4


def test_profile_defaults_increase_single_message_allowance_but_respect_explicit_caps():
    from evaluation.profiles import apply_profile
    from evaluation.config import validate_suite
    suite = validate_suite({'version': 1, 'scenarios': [{'id': 'new', 'lead': 'lead',
        'members': [{'id': 'lead', 'prompt': 'p'}], 'tasks': [{'id': 'one', 'prompt': 'task'}]}]})
    scene = apply_profile(suite, 'classroom')['scenarios'][0]
    assert scene['goal_policy']['max_model_calls'] == 160
    assert scene['spec_overrides']['max_steps'] == 60
    assert scene['goal_policy']['recovery_rounds'] == 2 and scene['goal_policy']['recovery_calls'] == 20
    assert scene['spec_overrides']['final_response_retries'] == 1
    suite['scenarios'][0]['goal_policy'] = {'max_model_calls': 12, 'reserve_calls': 0, 'recovery_rounds': 0}
    assert apply_profile(suite, 'classroom')['scenarios'][0]['goal_policy']['max_model_calls'] == 12


def test_short_handoff_deduplicates_files_and_keeps_full_evidence():
    from orchestrator.delivery import handoff
    files = [{'agent_id': aid, 'path': f'file-{i}.md', 'size': 100, 'owner_workspace': aid == 'lead'}
             for aid in ('lead', 'worker') for i in range(30)]
    checks = [{'tool': 'run_tests', 'ok': i != 0, 'output': 'long output ' * 200} for i in range(50)]
    result = SimpleNamespace(ok=True, stop_reason='final_answer', tool_checks=checks)
    data, summary = handoff('very-long-task-id', result, {'files': files, 'errors': [], 'truncated': False})
    assert len(summary) < 900
    assert len([line for line in summary.splitlines() if line.startswith('- ')]) == 5
    assert 'worker/file-' not in summary and '失败 1 次' in summary
    assert '另有 25 个文件' in summary
    assert data['files'] == files and data['checks'] == checks


def test_short_group_context_keeps_new_request_and_recent_entries(tmp_path):
    rt = FakeRuntime([say('done')], tools=ALL_TOOLS, root=tmp_path)
    team = Team(rt)
    team.group = [('lead', f'OLD-{i}: ' + 'x' * 1000) for i in range(25)]
    team.group_message('CURRENT REQUIREMENTS MUST REMAIN IN FULL')
    prompt = rt.chat_calls[0]['messages'][-1]['content']
    assert len(prompt) < 2700 and 'OLD-0:' not in prompt and 'OLD-24:' in prompt
    assert 'CURRENT REQUIREMENTS MUST REMAIN IN FULL' in prompt
