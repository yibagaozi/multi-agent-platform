"""Custom-team contracts and execution through the existing worker, without API calls."""
import copy
import json

import pytest
import requests

from evaluation.config import validate_suite
from evaluation.profiles import apply_profile
from evaluation.team_templates import TeamTemplates, template_scene, isolate_session
from evaluation.web import Application, Session
from evaluation.worker import run_scenario
from memory import MemoryStore
from tests.fakes import call, say
from tests.test_goal_delivery import FileRuntime
from tests.test_team import delegate
from tests.test_web import server, PROJECT


def template_data():
    return {'name': '旅行 "计划" 团队', 'members': [
        {'title': title, 'prompt': f'职责 {i}：{title}\n保留原文与 <b>标签</b>。'}
        for i, title in enumerate(('规划师', '交通研究员', '住宿研究员', '预算审核员'))]}


def request_for(template, **kwargs):
    return {'team_source': 'custom', 'team_template_id': template['template_id'],
            'text': '规划五天旅行', **kwargs}


def test_template_persistence_unicode_and_immutable_edit(tmp_path):
    store = TeamTemplates(tmp_path / 'templates')
    data = template_data()
    first = store.create(data)
    assert TeamTemplates(store.root).get(first['template_id']) == first
    assert first['members'][0]['prompt'] == data['members'][0]['prompt']
    data['members'][1]['prompt'] = 'New duties'
    second = store.create(data)
    assert first['template_id'] != second['template_id']
    assert store.get(first['template_id']) == first
    assert len(store.list()) == 2
    scene = template_scene(first, 'Task', ['交付预算依据'])
    assert validate_suite({'version': 1, 'scenarios': [scene]})
    assert scene['members'][0]['delegates_to'] == ['member1', 'member2', 'member3']
    assert all(not m['delegates_to'] for m in scene['members'][1:])
    assert scene['tasks'][0]['criteria'][0]['description'] == '交付预算依据'


@pytest.mark.parametrize('change', [
    lambda d: d.update(members=d['members'][:3]),
    lambda d: d['members'].append(d['members'][0]),
    lambda d: d['members'][0].update(prompt=' '),
    lambda d: d['members'][0].update(title=''),
    lambda d: d['members'][0].update(prompt='x' * 2001),
    lambda d: d['members'][0].update(title='x' * 61),
    lambda d: d.update(name='x' * 81),
    lambda d: d.update(template_id='../outside'),
    lambda d: d['members'][0].update(id='../../bad'),
    lambda d: d['members'][0].update(tools=['run_python']),
    lambda d: d.update(sandbox='/host'),
])
def test_invalid_templates_are_rejected_without_writing(tmp_path, change):
    data = template_data()
    change(data)
    with pytest.raises(ValueError):
        TeamTemplates(tmp_path).create(data)
    assert not list(tmp_path.glob('*.json'))


def test_template_listing_skips_corrupt_and_outside_records(tmp_path):
    store = TeamTemplates(tmp_path)
    t = store.create(template_data())
    (tmp_path / 'custom-corrupt.json').write_text('{}')
    path = tmp_path / (t['template_id'] + '.json')
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload['members'][1]['delegates_to'] = ['lead']
    path.write_text(json.dumps(payload), encoding='utf-8')
    assert store.list() == []
    for tid in ('../../.env', 'custom-../bad', 'custom-' + 'a' * 32):
        with pytest.raises(ValueError):
            store.get(tid)


@pytest.mark.parametrize('extra', [
    {'scenario': 'demo'}, {'task': 'all'}, {'mode': 'offline'}, {'text': ''},
    {'team_template_id': '../bad'}, {'network': 'invalid'}, {'network': ''},
    {'goal_calls': True}, {'agent_steps': 301}, {'goal_calls': 1},
    {'acceptance_criteria': 'not a list'}, {'acceptance_criteria': None}, {'acceptance_criteria': ['']},
    {'acceptance_criteria': ['x'] * 21}, {'unknown_option': True},
    {'team_source': 'unknown'}, {'text': None},
])
def test_custom_invalid_http_request_never_starts_worker(server, monkeypatch, extra):
    app, base = server
    started = []
    monkeypatch.setattr(Session, 'run', lambda self: started.append(self.id))
    template = app.templates.create(template_data())
    response = requests.post(base + '/api/sessions', json=request_for(template, **extra), timeout=5)
    assert response.status_code == 400, response.text
    assert response.json()['error']
    assert not app.sessions and not started and not list(app.root.glob('chat-*'))


def test_http_templates_snapshots_and_preset_compatibility(server, monkeypatch):
    app, base = server
    monkeypatch.setattr(Session, 'run', lambda self: None)
    original = copy.deepcopy(app.suite)
    template = requests.post(base + '/api/team-templates', json=template_data(), timeout=5).json()
    assert requests.get(base + '/api/team-templates', timeout=5).json() == [template]
    restored = Application(PROJECT / 'evaluation/examples/offline-suite.json', app.root)
    assert restored.templates.list() == [template]
    response = requests.post(base + '/api/sessions', json=request_for(template, acceptance_criteria=['预算明确']), timeout=5)
    assert response.status_code == 200, response.text
    session = app.sessions[response.json()['id']]
    snap = json.loads((session.root / 'team.json').read_text(encoding='utf-8'))
    assert snap['template_id'] == template['template_id']
    assert snap['members'] == template['members']
    assert snap['memory_policy'] == 'session_namespace' and not snap['cross_session_memory']
    assert snap['network'] == 'off' and snap['sandbox'] == 'docker'
    assert snap['goal_policy']['max_model_calls'] == 160
    assert snap['tasks'][0]['criteria'][0]['description'] == '预算明确'
    events = session.events
    assert events[0]['team'] == snap
    assert session.job['scene']['team_snapshot'] == snap
    assert session.job['scene']['id'].endswith(session.id)
    session.status = 'finished'
    # Legacy requests still select original tasks; new daily presets only reuse roles.
    sid = app.create({'scenario': original['scenarios'][0]['id'], 'task': 'all'})
    assert app.sessions[sid].job['scene']['tasks'] == original['scenarios'][0]['tasks']
    app.sessions[sid].status = 'finished'
    sid = app.create({'team_source': 'preset', 'scenario': original['scenarios'][0]['id'], 'text': 'A new task'})
    daily = app.sessions[sid].job['scene']
    assert daily['tasks'][0]['prompt'] == 'A new task' and daily['tasks'][0]['criteria'] == []
    assert daily['id'].endswith(sid)
    assert app.suite == original


@pytest.mark.parametrize('replacement', ['replace task', None, False, 0, [], {}])
def test_midtest_rejects_nonempty_or_nontext_replacement_before_start(server, monkeypatch, replacement):
    app, base = server
    monkeypatch.setattr(Session, 'run', lambda self: pytest.fail('Worker must not start'))
    response = requests.post(base + '/api/sessions', json={'team_source': 'midtest',
        'scenario': app.suite['scenarios'][0]['id'], 'text': replacement}, timeout=5)
    assert response.status_code == 400
    assert not app.sessions


@pytest.mark.parametrize('payload', [
    {'members': []},
    {'members': template_data()['members'][:3]},
    {'members': template_data()['members'] + [template_data()['members'][0]]},
    {'members': [{'title': 'a', 'prompt': ''}] * 4},
    {'members': [{'title': 'a' * 61, 'prompt': 'b'}] * 4},
    {'members': [{'title': 'a', 'prompt': 'b', 'id': 'lead'}] * 4},
    {'name': 'a' * 81, 'members': template_data()['members']},
])
def test_invalid_template_http_returns_400_without_worker(server, monkeypatch, payload):
    app, base = server
    monkeypatch.setattr(Session, 'run', lambda self: pytest.fail('Worker must not start'))
    response = requests.post(base + '/api/team-templates', json=payload, timeout=5)
    assert response.status_code == 400
    assert not app.sessions and app.templates.list() == []


def test_midtest_uses_original_criteria_and_all_six_tasks(tmp_path, monkeypatch):
    app = Application(PROJECT / 'evaluation/suites/midtest/suite.json', tmp_path)
    original = copy.deepcopy(app.suite)
    monkeypatch.setattr(Session, 'run', lambda self: None)
    assert sum(len(s['tasks']) for s in original['scenarios']) == 6
    for scene in original['scenarios']:
        sid = app.create({'team_source': 'midtest', 'scenario': scene['id'], 'task': 'all'})
        actual = app.sessions[sid].job['scene']
        assert actual['members'] == scene['members'] and actual['tasks'] == scene['tasks']
        app.sessions[sid].status = 'finished'
    assert app.suite == original


def test_same_template_and_changed_roles_do_not_retrieve_another_projects_state(server, monkeypatch):
    app, _ = server
    monkeypatch.setattr(Session, 'run', lambda self: None)
    t = app.templates.create(template_data())
    first = app.create(request_for(t))
    a = app.sessions[first]
    store = MemoryStore(a.job['memory_root'], a.job['scene']['id'])
    store.add('lead', '旅行预算 Japan budget 5000', category='requirement', source_task='old-project',
              evidence=[{'id': 'h1', 'kind': 'human', 'text': 'Japan budget 5000'}])
    assert MemoryStore(a.job['memory_root'], a.job['scene']['id']).retrieve('lead', 'Japan budget')
    assert not store.retrieve('member1', 'Japan budget')
    a.status = 'finished'
    second = app.create(request_for(t))
    b = app.sessions[second]
    assert b.job['directory'] != a.job['directory']
    assert not MemoryStore(b.job['memory_root'], b.job['scene']['id']).retrieve('lead', 'Japan budget')
    b.status = 'finished'
    changed = app.templates.create(template_data())
    third = app.create(request_for(changed))
    c = app.sessions[third]
    assert not MemoryStore(c.job['memory_root'], c.job['scene']['id']).retrieve('lead', 'Japan budget')


def test_roles_delegation_continuity_and_unjudged_goal_use_existing_worker(tmp_path):
    template = TeamTemplates(tmp_path / 'templates').create(template_data())
    scene = isolate_session(template_scene(template, 'Create itinerary'), 'chat-' + 'a' * 12)
    scene = apply_profile({'scenarios': [scene]}, 'classroom', 'off')['scenarios'][0]
    scene['team_snapshot'] = {'team_source': 'custom', 'template_id': template['template_id'],
                              'name': template['name'], 'memory_policy': 'session_namespace',
                              'members': copy.deepcopy(template['members'])}
    runtime = FileRuntime([], tmp_path / 'workspace')
    runtime._scripts = {
        'lead': [delegate(('member1', 'Transport'), ('member2', 'Lodging'), ('member3', 'Budget')),
                 call('write_file', {'path': 'plan.md', 'content': 'FIRST-PLAN'}),
                 call('finish', {'summary': 'Initial plan saved.', 'artifacts': ['plan.md']}),
                 call('read_file', {'path': 'plan.md'}), call('finish', {'summary': 'Follow-up complete.'})],
        **{aid: [call('finish', {'summary': 'Research complete.'})] for aid in ('member1', 'member2', 'member3')}}
    # The fake read supplies only what was actually written in the same local workspace.
    from tests.fakes import ok
    runtime._results['read_file'] = lambda args: ok((tmp_path / 'workspace/lead/workspace' / args['path']).read_text())
    followups = iter([{'id': 'second', 'prompt': 'Use the first plan', 'checks': [], 'criteria': []}, None])
    result = run_scenario(scene, runtime, tmp_path / 'scene', run_id='test-custom',
                          memory_root=tmp_path / 'memory', mode='offline', human_mode='unattended',
                          next_task=lambda: next(followups), judge_enabled=False, consolidate_enabled=False)
    assert result['status'] == 'completed'
    assert {c['agent_id'] for c in runtime.chat_calls} == {'lead', 'member1', 'member2', 'member3'}
    for member in template['members']:
        calls = [c for c in runtime.chat_calls if c['agent_id'] == member['id']]
        assert member['prompt'] in calls[0]['messages'][0]['content']
        names = {t['function']['name'] for t in (calls[0]['tools'] or [])}
        assert 'web_search' not in names and 'web_fetch' not in names
        if member['id'] != 'lead':
            assert 'delegate' not in names
    last = [c for c in runtime.chat_calls if c['agent_id'] == 'lead'][-1]
    assert 'FIRST-PLAN' in json.dumps(last['messages'])
    assert 'Initial plan saved.' in json.dumps(last['messages'])
    goals = [r for r in result['records'] if r['kind'] == 'goal']
    assert len(goals) == 2 and all(r['acceptance_status'] == 'unjudged' for r in goals)
    assert (tmp_path / 'scene/artifacts/second/lead/plan.md').read_text() == 'FIRST-PLAN'
    assert result['team_snapshot'] == scene['team_snapshot']
    # The normal reporter keeps team provenance and does not label custom tasks as Mid Test.
    from evaluation.recording import write_json
    from evaluation.report import generate_report
    report_dir = tmp_path / 'report-run'
    write_json(report_dir / 'scenarios' / scene['id'] / 'result.json', result)
    write_json(report_dir / 'suite.json', {'version': 1, 'scenarios': [scene]})
    write_json(report_dir / 'run.json', {'run_id': 'test-custom', 'mode': 'offline',
               'human': 'unattended', 'memory': 'on', 'scenario_ids': [scene['id']]})
    report = generate_report(report_dir)
    assert report['scenarios'][0]['team_snapshot'] == scene['team_snapshot']
    assert 'source: custom' in (report_dir / 'report.md').read_text(encoding='utf-8')
    assert 'Cross-session experience reuse is disabled' in (report_dir / 'report.md').read_text(encoding='utf-8')
