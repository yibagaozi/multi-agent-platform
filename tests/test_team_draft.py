"""Tool-free role drafting, subprocess isolation and HTTP failures, all offline."""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from evaluation.team_draft import DraftError, FAILURE, generate_draft, parse_draft, validate_request
from tests.test_team_templates import template_data
from tests.test_web import server


@pytest.mark.parametrize('prompt', ['四个人分别负责统筹、交通、住宿和预算', '我要研究新能源汽车行业，请安排分工'])
def test_one_tool_free_call_returns_editable_draft(prompt):
    calls = []
    def chat(messages, **kwargs):
        calls.append((messages, kwargs))
        return SimpleNamespace(content=json.dumps(template_data(), ensure_ascii=False), tool_calls=[])
    draft = generate_draft({'prompt': '  ' + prompt + '\n'}, chat=chat)
    assert draft == template_data()
    assert len(calls) == 1
    messages, options = calls[0]
    assert messages[1] == {'role': 'user', 'content': prompt}
    assert len(messages) == 2 and messages[0]['role'] == 'system'
    assert options['tools'] is None and options['agent_id'] == 'team-draft'
    assert options['task_id'].startswith('team-draft-')
    assert all(set(m) == {'title', 'prompt'} for m in draft['members'])


@pytest.mark.parametrize('data', [{}, {'prompt': ''}, {'prompt': '  \n'}, {'prompt': None},
    {'prompt': 3}, {'prompt': 'x' * 4001}, {'prompt': 'valid', 'tools': []}, [], None])
def test_invalid_input_never_calls_model(data):
    def chat(*args, **kwargs):
        pytest.fail('Invalid input must not call model')
    with pytest.raises(ValueError):
        generate_draft(data, chat=chat)
    assert validate_request({'prompt': '  ' + '界' * 4000 + '\n'}) == '界' * 4000


@pytest.mark.parametrize('content', ['', None, 'not json', 'prefix ' + json.dumps(template_data()),
    json.dumps(template_data()) + ' trailing text', '[]', 'null',
    '{"name":"a","name":"b","members":[]}',
    '```json\n```json\n' + json.dumps(template_data()) + '\n```\n```'])
def test_invalid_model_text_is_not_repaired_or_exposed(content):
    with pytest.raises(DraftError) as error:
        parse_draft(content)
    assert str(error.value) == FAILURE


@pytest.mark.parametrize('change', [
    lambda d: d.update(members=d['members'][:3]),
    lambda d: d['members'].append(d['members'][0]),
    lambda d: d['members'][1].update(prompt=''),
    lambda d: d['members'][0].update(title=' '),
    lambda d: d.update(name='a' * 81),
    lambda d: d['members'][0].update(title='a' * 61),
    lambda d: d['members'][0].update(prompt='a' * 2001),
    lambda d: d.update(lead='lead'),
    lambda d: d.update(budget=1000),
    lambda d: d['members'][0].update(id='lead'),
    lambda d: d['members'][0].update(delegates_to=['member1']),
    lambda d: d['members'][0].update(tools=['run_python']),
])
def test_invalid_roster_or_permission_fields_fail_as_a_whole(change):
    data = template_data()
    change(data)
    with pytest.raises(DraftError):
        parse_draft(json.dumps(data))


def test_one_fence_and_literal_html_are_supported():
    data = template_data()
    data['members'][0]['title'] = '<b>负责人</b>'
    assert parse_draft(' \n```json\n' + json.dumps(data) + '\n```\n ') == data


def test_model_error_or_unexpected_tool_is_not_retried():
    calls = []
    def broken(*args, **kwargs):
        calls.append(1)
        raise RuntimeError('Authorization: Bearer not-for-response')
    with pytest.raises(DraftError) as error:
        generate_draft({'prompt': 'team'}, chat=broken)
    assert str(error.value) == FAILURE and calls == [1]
    with pytest.raises(DraftError):
        generate_draft({'prompt': 'team'}, chat=lambda *a, **k: SimpleNamespace(
            content=json.dumps(template_data()), tool_calls=[{'name': 'run_python'}]))
    calls.clear()
    def malformed(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(content='not valid JSON', tool_calls=[])
    with pytest.raises(DraftError):
        generate_draft({'prompt': 'team'}, chat=malformed)
    assert calls == [1]  # No repair request after a malformed model reply.


def process_result(draft=None):
    return SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'draft': draft or template_data()}), stderr='')


@pytest.mark.parametrize('data', [{}, {'prompt': ''}, {'prompt': 'x' * 4001},
                                  {'prompt': ['team']}, {'prompt': 'team', 'network': 'on'}])
def test_invalid_http_does_not_start_child_or_model(server, monkeypatch, data):
    app, base = server
    monkeypatch.setattr('evaluation.web.subprocess.run', lambda *a, **k: pytest.fail('Child must not start'))
    response = requests.post(base + '/api/team-draft', json=data, timeout=5)
    assert response.status_code == 400
    assert not app.sessions and app.templates.list() == []
    assert not (app.root / 'team-draft-events.jsonl').exists()


def test_http_success_uses_private_environment_and_no_template_or_session(server, monkeypatch):
    app, base = server
    app.environment = {'LLM_API_KEY': 'test-private-value', 'LLM_MODEL': 'test-model',
                       'LLM_TRUST_ENV': 'false', 'LLM_MAX_TOKENS': '9999'}
    original = dict(os.environ)
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return process_result()
    monkeypatch.setattr('evaluation.web.subprocess.run', run)
    response = requests.post(base + '/api/team-draft', json={'prompt': ' team '}, timeout=5)
    assert response.status_code == 200 and response.json() == template_data()
    args, options = calls[0]
    assert args[-1] == 'evaluation.team_draft' and 'test-private-value' not in str(args)
    assert json.loads(options['input']) == {'prompt': 'team'}
    assert options['timeout'] == 120 and options['env']['LLM_MAX_TOKENS'] == '4096'
    assert options['env']['LLM_API_KEY'] == 'test-private-value'
    assert options['env']['LLM_TRUST_ENV'] == 'false'
    assert dict(os.environ) == original
    assert app.environment['LLM_MAX_TOKENS'] == '9999'
    assert not app.sessions and app.templates.list() == []
    assert not list(app.root.glob('chat-*')) and not (app.root / 'memory').exists()


@pytest.mark.parametrize('failure', ['timeout', 'network', 'blank', 'bad-json', 'invalid-roster'])
def test_failures_are_sanitized_and_generation_lock_is_released(server, monkeypatch, failure):
    app, base = server
    def run(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('private-command', 120, output='private-secret')
        if failure == 'network':
            raise OSError('Authorization: Bearer private-secret')
        if failure == 'blank':
            return SimpleNamespace(returncode=0, stdout='', stderr='private-secret')
        if failure == 'bad-json':
            return SimpleNamespace(returncode=0, stdout='private-secret', stderr='private-secret')
        data = template_data()
        data['members'].pop()
        return process_result(data)
    monkeypatch.setattr('evaluation.web.subprocess.run', run)
    response = requests.post(base + '/api/team-draft', json={'prompt': 'team'}, timeout=5)
    assert response.status_code == 502 and response.json() == {'error': FAILURE}
    assert 'private-secret' not in response.text
    assert 'private-secret' not in (app.root / 'team-draft-events.jsonl').read_text()
    assert not app.draft_lock.locked()
    assert not app.sessions and not app.templates.list()
    monkeypatch.setattr('evaluation.web.subprocess.run', lambda *a, **k: process_result())
    assert requests.post(base + '/api/team-draft', json={'prompt': 'team'}, timeout=5).status_code == 200


def test_concurrent_generation_returns_409_without_second_call(server, monkeypatch):
    app, base = server
    entered, release = threading.Event(), threading.Event()
    calls, replies = [], []
    def run(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return process_result()
    monkeypatch.setattr('evaluation.web.subprocess.run', run)
    thread = threading.Thread(target=lambda: replies.append(requests.post(
        base + '/api/team-draft', json={'prompt': 'team'}, timeout=10)))
    thread.start()
    try:
        assert entered.wait(5)
        response = requests.post(base + '/api/team-draft', json={'prompt': 'team'}, timeout=5)
        assert response.status_code == 409 and calls == [1]
    finally:
        release.set()
        thread.join(10)
    assert replies[0].status_code == 200 and not app.draft_lock.locked()


def test_child_uses_runtime_stream_client_and_separate_token_log(server):
    app, base = server
    calls = []
    class ModelHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunk = {'choices': [{'delta': {'content': json.dumps(template_data(), ensure_ascii=False)}, 'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 24, 'completion_tokens': 42}}
            body = ('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    mock = ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler)
    threading.Thread(target=mock.serve_forever, daemon=True).start()
    app.environment = {'LLM_API_KEY': 'offline-test-credential', 'LLM_MODEL': 'offline-draft-model',
        'LLM_BASE_URL': f'http://127.0.0.1:{mock.server_port}/v1', 'LLM_TRUST_ENV': 'false', 'LLM_EXTRA_BODY': '{}'}
    try:
        response = requests.post(base + '/api/team-draft', json={'prompt': '旅行团队'}, timeout=15)
        assert response.status_code == 200, response.text
    finally:
        mock.shutdown()
        mock.server_close()
    assert len(calls) == 1
    assert calls[0]['max_tokens'] == 4096 and 'tools' not in calls[0]
    assert calls[0]['model'] == 'offline-draft-model'
    log = (app.root / 'team-draft-events.jsonl').read_text(encoding='utf-8')
    events = [json.loads(line) for line in log.splitlines()]
    model_events = [e for e in events if e['kind'] == 'llm']
    assert len(model_events) == 1 and model_events[0]['agent_id'] == 'team-draft'
    assert model_events[0]['tokens'] == {'prompt_tokens': 24, 'completion_tokens': 42}
    assert not model_events[0]['output_summary']
    assert 'offline-test-credential' not in log and '职责' not in log
    assert not app.sessions and app.templates.list() == []
    assert not (app.root / 'memory').exists()


def test_draft_endpoint_keeps_host_and_origin_checks(server):
    _, base = server
    assert requests.post(base + '/api/team-draft', json={'prompt': 'team'},
        headers={'Origin': 'https://example.com'}, timeout=5).status_code == 403
    assert requests.post(base + '/api/team-draft', json={'prompt': 'team'},
        headers={'Host': 'example.com'}, timeout=5).status_code == 403
