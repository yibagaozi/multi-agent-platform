"""Chat transport, real offline worker continuity and confined artifact delivery."""
import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from evaluation.web import Application, Handler, Session, artifact_files

PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def server(tmp_path):
    app = Application(PROJECT / 'evaluation/examples/offline-suite.json', tmp_path / 'ui')
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    http.app = app
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield app, f'http://127.0.0.1:{http.server_port}'
    for session in app.sessions.values():
        if session.process and session.process.poll() is None:
            session.process.terminate()
            session.process.wait(timeout=10)
    http.shutdown()
    http.server_close()


def until(predicate):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    pytest.fail('Timed out waiting for chat worker')


def test_markdown_renderer_is_served_locally(server):
    _, base = server
    index = requests.get(base, timeout=5)
    renderer = requests.get(base + '/markdown.js', timeout=5)
    assert index.status_code == renderer.status_code == 200
    assert index.text.index('src="/markdown.js"') < index.text.index('src="/app.js"')
    assert 'window.ChatMarkdown' in renderer.text
    assert 'javascript' in renderer.headers['Content-Type']
    assert '>归档会话</button>' in index.text
    assert '运行 Mid Test' not in index.text
    assert all(f'id="{field}"' not in index.text for field in
               ('midtest-entry', 'midtest-panel', 'daily-entry', 'scenario', 'task'))
    assert all(f'id="{field}"' in index.text for field in
               ('team', 'role-cards', 'generate-team', 'advanced', 'acceptance', 'input'))


def test_http_offline_chat_artifacts_reports_and_replay(server):
    app, base = server
    assert requests.get(base, timeout=5).status_code == 200
    response = requests.post(base + '/api/sessions', json={'mode': 'offline'}, timeout=5)
    assert response.status_code == 200, response.text
    sid = response.json()['id']
    session = app.sessions[sid]
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    assert len([e for e in session.events if e['type'] == 'task_complete']) == 2
    files = requests.get(base + f'/api/sessions/{sid}/files', timeout=5).json()
    notes = [f for f in files if f['name'] == 'notes.txt']
    assert len(notes) == 2
    assert requests.get(base + notes[-1]['url'], timeout=5).text.replace('\r\n', '\n') == 'first task\nsecond task'
    download = requests.get(base + notes[-1]['url'] + '?download=1', timeout=5)
    assert download.headers['Content-Disposition'].startswith('attachment;')
    assert 'sandbox allow-scripts' in download.headers['Content-Security-Policy']
    assert not any('ui-job' in f['path'] or 'memory/' in f['path'] for f in files)
    requests.post(base + f'/api/sessions/{sid}/command', json={'type': 'finish'}, timeout=5).raise_for_status()
    until(lambda: session.process.poll() is not None)
    assert session.status == 'finished', session.events
    assert (session.root / 'report.md').exists()
    events_url = base + f'/api/sessions/{sid}/events'
    stream = requests.get(events_url, timeout=5).text
    assert 'event: closed' in stream and 'task_complete' in stream
    last = session.events[-1]['id']
    assert 'task_complete' not in requests.get(events_url, headers={'Last-Event-ID': str(last)}, timeout=5).text
    # The same journal remains readable after a server restart.
    del app.sessions[sid]
    assert 'task_complete' in requests.get(events_url, timeout=5).text


def test_file_boundary_and_post_origin(server):
    app, base = server
    root = app.root / 'chat-test'
    artifact = root / 'scenarios/demo/artifacts/t/lead/result.html'
    artifact.parent.mkdir(parents=True)
    artifact.write_text('<script>document.body.textContent="slides"</script>', encoding='utf-8')
    (root / '.env').write_text('SECRET=hidden', encoding='utf-8')
    (artifact.parent / '.env').write_text('SECRET=hidden', encoding='utf-8')
    assert [p.name for p in artifact_files(root)] == ['result.html']
    url = base + '/api/sessions/chat-test/file/'
    assert requests.get(url + 'scenarios/demo/artifacts/t/lead/result.html', timeout=5).status_code == 200
    assert requests.get(url + '%2eenv', timeout=5).status_code == 404
    assert requests.get(url + 'scenarios/demo/artifacts/t/lead/.env', timeout=5).status_code == 404
    assert requests.get(url + '%2e%2e%2f.env', timeout=5).status_code == 404
    assert requests.post(base + '/api/sessions', json={'mode': 'offline'}, headers={'Origin': 'https://evil.example'}, timeout=5).status_code == 403
    assert requests.get(base + '/api/config', headers={'Host': 'evil.example'}, timeout=5).status_code == 403


def test_worker_human_reply_and_followup_keep_the_team_workspace(server):
    from evaluation.config import load_suite
    app, base = server
    scene = load_suite(PROJECT / 'evaluation/examples/offline-suite.json')['scenarios'][0]
    scene['tasks'] = [{'id': 'initial', 'prompt': 'Ask my name and create report.md.', 'checks': [], 'criteria': []}]
    def call(name, args):
        return {'tool_calls': [{'id': name, 'name': name, 'args': args}]}
    scene['offline_responses']['lead'] = [
        call('ask_human', {'question': 'What is your name?'}),
        call('write_file', {'path': 'report.md', 'content': '# Ada'}),
        {'content': 'Created report.md.'},
        call('read_file', {'path': 'report.md'}),
        call('write_file', {'path': 'slides.html', 'content': '<h1>Ada</h1>'}),
        {'content': 'Created slides.html from report.md.'}]
    sid = 'chat-followup'
    root = app.root / sid
    directory = root / 'scenarios' / scene['id']
    directory.mkdir(parents=True)
    job = {'id': sid, 'scene': scene, 'directory': str(directory), 'mode': 'offline',
           'sandbox': 'local', 'memory_root': str(app.root / 'memory')}
    scene['network'] = 'off'
    session = app.sessions[sid] = Session(app, job, root)
    thread = threading.Thread(target=session.run, daemon=True)
    thread.start()
    until(lambda: session.status in {'waiting', 'error'})
    assert session.status == 'waiting', session.events
    requests.post(base + f'/api/sessions/{sid}/command', json={
        'type': 'answer', 'request_id': session.question['request_id'], 'text': 'Ada'}, timeout=5).raise_for_status()
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    requests.post(base + f'/api/sessions/{sid}/command', json={
        'type': 'task', 'text': 'Turn the existing report into HTML slides.'}, timeout=5).raise_for_status()
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    files = requests.get(base + f'/api/sessions/{sid}/files', timeout=5).json()
    assert any(f['name'] == 'slides.html' for f in files)
    assert any(e.get('event') == 'human_reply' and e.get('answer') == 'Ada' for e in session.events)
    assert len([e for e in session.events if e['type'] == 'task_complete']) == 2
    session.command({'type': 'finish'})
    until(lambda: session.process.poll() is not None)
    assert session.status == 'finished'


def test_live_sse_arrives_before_worker_finishes_and_reconnects(server):
    app, base = server
    root = app.root / 'chat-stream'
    root.mkdir()
    session = app.sessions['chat-stream'] = Session(app, {'id': 'chat-stream'}, root)
    session.emit({'type': 'delta', 'text': '实时'})
    with requests.get(base + '/api/sessions/chat-stream/events', stream=True, timeout=5) as response:
        lines = response.iter_lines(chunk_size=1, decode_unicode=True)
        assert next(lines) == 'id: 1'
        assert json.loads(next(lines)[6:])['text'] == '实时'
        assert session.status == 'running'
        session.emit({'type': 'finished', 'status': 'completed'})


def test_questions_require_matching_id_and_explicit_approval(tmp_path):
    from io import StringIO
    from types import SimpleNamespace
    session = Session(None, {'id': 'chat-q'}, tmp_path)
    session.process = SimpleNamespace(poll=lambda: None, stdin=StringIO())
    session.emit({'type': 'question', 'request_id': 'q1', 'kind': 'approval'})
    with pytest.raises(ValueError):
        session.command({'type': 'answer', 'request_id': 'old', 'approved': True})
    with pytest.raises(ValueError):
        session.command({'type': 'answer', 'request_id': 'q1'})
    session.command({'type': 'answer', 'request_id': 'q1', 'approved': False, 'text': '取消'})
    assert json.loads(session.process.stdin.getvalue())['approved'] is False
    assert session.status == 'running'


def test_turn_timing_includes_human_and_postprocessing_but_excludes_idle(tmp_path, monkeypatch):
    from io import StringIO
    from types import SimpleNamespace
    from evaluation import web

    clock = SimpleNamespace(now=10)
    monkeypatch.setattr(web, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    session = Session(None, {'id': 'chat-timing'}, tmp_path)
    session.process = SimpleNamespace(poll=lambda: None, stdin=StringIO())
    clock.now = 20
    session.emit({'type': 'question', 'request_id': 'q', 'kind': 'question'})
    clock.now = 50
    session.command({'type': 'answer', 'request_id': 'q', 'text': 'Proceed'})
    clock.now = 75
    session.emit({'type': 'trace', 'event': 'task_finish', 'kind': 'goal'})
    # Review and consolidation after execution must also be included.
    clock.now = 90
    session.emit({'type': 'task_complete', 'records': []})
    assert session.events[-1]['total_elapsed_ms'] == 80000
    session.emit({'type': 'idle'})
    clock.now = 500
    session.command({'type': 'task', 'text': 'Next task'})
    clock.now = 505
    session.emit({'type': 'task_complete', 'records': []})
    assert session.events[-1]['total_elapsed_ms'] == 5000
    # A sequential preset goal starts without a new browser submission.
    clock.now = 600
    session.emit({'type': 'trace', 'event': 'task_start', 'kind': 'goal'})
    clock.now = 602
    session.emit({'type': 'task_complete', 'records': []})
    assert session.events[-1]['total_elapsed_ms'] == 2000
    saved = [json.loads(line) for line in (tmp_path / 'chat-events.jsonl').read_text(encoding='utf-8').splitlines()]
    assert [e['total_elapsed_ms'] for e in saved if e['type'] == 'task_complete'] == [80000, 5000, 2000]


def test_early_worker_failure_still_records_elapsed_time(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from evaluation import web

    clock = SimpleNamespace(now=10)
    monkeypatch.setattr(web, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    session = Session(None, {'id': 'chat-failed'}, tmp_path)
    clock.now = 15
    session.emit({'type': 'error', 'text': 'Worker failed before returning a task'})
    assert session.events[-1]['total_elapsed_ms'] == 5000
    assert session.status == 'error'


def test_stream_collector_emits_text_before_completion_without_reasoning():
    from runtime.llm import _collect
    deltas = []
    class Response:
        def iter_lines(self, **kwargs):
            yield 'data: ' + json.dumps({'choices': [{'delta': {'content': '你', 'reasoning': 'private'}}]})
            assert deltas == ['你']
            yield 'data: ' + json.dumps({'choices': [{'delta': {'content': '好'}, 'finish_reason': 'stop'}]})
            yield 'data: [DONE]'
    message, _, finish = _collect(Response(), deltas.append)
    assert deltas == ['你', '好'] and message['content'] == '你好' and finish == 'stop'


def delivery_session(app, sid, scripts):
    from evaluation.config import load_suite
    scene = load_suite(PROJECT / 'evaluation/examples/offline-suite.json')['scenarios'][0]
    scene.update(network='off', spec_overrides={'max_steps': 2},
                 goal_policy={'max_model_calls': 2, 'reserve_calls': 0, 'recovery_rounds': 1, 'recovery_calls': 4})
    scene['tasks'] = [{'id': 'original', 'prompt': 'Create report.html, retaining draft.md.',
                      'checks': [{'type': 'file_exists', 'path': 'report.html'}], 'criteria': []}]
    scene['offline_responses']['lead'] = scripts
    root = app.root / sid
    directory = root / 'scenarios' / scene['id']
    directory.mkdir(parents=True)
    job = {'id': sid, 'scene': scene, 'directory': str(directory), 'mode': 'offline',
           'sandbox': 'local', 'memory_root': str(app.root / 'memory')}
    session = app.sessions[sid] = Session(app, job, root)
    threading.Thread(target=session.run, daemon=True).start()
    return session


def tool_reply(name, args):
    return {'tool_calls': [{'id': name, 'name': name, 'args': args}]}


def test_http_one_message_automatically_delivers_without_continue(server):
    app, base = server
    session = delivery_session(app, 'chat-autodelivery', [
        tool_reply('write_file', {'path': 'draft.md', 'content': 'initial work'}),
        tool_reply('read_file', {'path': 'draft.md'}),
        tool_reply('write_file', {'path': 'report.html', 'content': '<h1>Delivered</h1>'}),
        {'content': 'Saved report.html.'}])
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    completed = [e for e in session.events if e['type'] == 'task_complete']
    assert len(completed) == 1
    row = next(r for r in completed[0]['records'] if r['kind'] == 'goal')
    assert row['execution_ok'] and len(row['attempts']) == 2
    assert row['budget']['model_calls_used'] == 4
    assert any(e.get('event') == 'goal_recovery' for e in session.events)
    assert not any(e['type'] == 'submitted' for e in session.events)
    files = requests.get(base + '/api/sessions/chat-autodelivery/files', timeout=5).json()
    assert any(f['name'] == 'report.html' for f in files)
    report = next(f for f in files if f['name'] == 'delivery.md')
    assert '程序交付摘要' in requests.get(base + report['url'], timeout=5).text
    # Explicit continuation of a finished goal is rejected without new model calls.
    assert requests.post(base + '/api/sessions/chat-autodelivery/command',
                         json={'type': 'continue', 'task_id': row['task_id']}, timeout=5).status_code == 400
    session.command({'type': 'finish'})
    until(lambda: session.process.poll() is not None)


def test_http_explicit_continue_updates_original_goal_and_preserves_old_snapshot(server):
    app, base = server
    session = delivery_session(app, 'chat-linkedrepair', [
        {'error': 'temporary model outage'},
        tool_reply('write_file', {'path': 'report.html', 'content': '<h1>Recovered</h1>'}),
        {'content': 'Saved report.html.'}])
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    before = next(e for e in session.events if e['type'] == 'task_complete')
    original = next(r for r in before['records'] if r['kind'] == 'goal')
    assert not original['execution_ok']
    requests.post(base + '/api/sessions/chat-linkedrepair/command', json={
        'type': 'continue', 'task_id': original['task_id'], 'text': 'continue your work'}, timeout=5).raise_for_status()
    until(lambda: session.status in {'idle', 'error'})
    assert session.status == 'idle', session.events
    after = [e for e in session.events if e['type'] == 'task_complete'][-1]
    recovered = next(r for r in after['records'] if r['kind'] == 'goal')
    assert recovered['task_id'] == original['task_id'] and recovered['task_key'] == 'original'
    assert recovered['execution_ok'] and len(recovered['revisions']) == 1
    scene = session.root / 'scenarios/continuity-demo'
    assert not (scene / 'artifacts/original/lead/report.html').exists()
    assert (scene / recovered['artifacts'] / 'lead/report.html').exists()
    session.command({'type': 'finish'})
    until(lambda: session.process.poll() is not None)
    report = json.loads((session.root / 'report.json').read_text(encoding='utf-8'))
    assert report['summary']['goal']['assigned'] == 1
    assert report['summary']['goal']['confirmed_completed'] == 1
    assert report['tokens']['execution']['prompt_tokens'] == 2


@pytest.mark.parametrize('field,value', [('goal_calls', 0), ('agent_steps', True), ('goal_calls', 1001)])
def test_chat_rejects_invalid_single_turn_budget_before_starting_worker(server, field, value):
    _, base = server
    response = requests.post(base + '/api/sessions', json={'mode': 'offline', field: value}, timeout=5)
    assert response.status_code == 400


@pytest.mark.parametrize('profile,context', [(None, 80000), ('classroom', 24000)])
def test_sessions_default_to_the_standard_context_and_keep_classroom_as_an_option(server, profile, context):
    app, base = server
    body = {'mode': 'offline'} | ({'profile': profile} if profile else {})
    response = requests.post(base + '/api/sessions', json=body, timeout=5)
    assert response.status_code == 200, response.text
    sid = response.json()['id']
    session = app.sessions[sid]
    job = json.loads((session.root / 'ui-job.json').read_text(encoding='utf-8'))
    assert job['scene']['spec_overrides']['context_chars'] == context
    assert job['team_snapshot']['profile'] == (profile or 'standard')
    until(lambda: session.status in {'idle', 'error'})
    requests.post(base + f'/api/sessions/{sid}/command', json={'type': 'finish'}, timeout=5).raise_for_status()
    until(lambda: session.process.poll() is not None)
    run = json.loads((session.root / 'run.json').read_text(encoding='utf-8'))
    assert run['profile'] == (profile or 'standard')


def test_sessions_reject_unknown_profiles(server):
    _, base = server
    response = requests.post(base + '/api/sessions', json={'mode': 'offline', 'profile': 'turbo'}, timeout=5)
    assert response.status_code == 400
