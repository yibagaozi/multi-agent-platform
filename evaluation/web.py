"""Local chat UI: python -m evaluation web. No additional dependencies."""
from __future__ import annotations

import argparse
import copy
import json
import mimetypes
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .config import load_suite, validate_suite
from .environment import read_env_file
from .profiles import apply_profile
from .recording import write_json
from .team_templates import TeamTemplates, template_scene, isolate_session, fields, text, criteria
from .team_draft import DraftBusy, DraftError, validate_request, normalize_draft, FAILURE

PROJECT = Path(__file__).resolve().parents[1]
STATIC = Path(__file__).parent / 'web_static'
SCENE_NAMES = {'scenario_1_software_engineering': '软件开发团队',
               'scenario_2_newsroom': '新闻编辑团队',
               'scenario_3_securities_fund': '基金研究团队'}


def artifact_files(root):
    """Only expose completed snapshots and reports, never jobs, memory or .env."""
    paths = []
    for name in ('report.md', 'report.json', 'team.json'):
        if (root / name).is_file():
            paths.append(root / name)
    for scene in (root / 'scenarios').glob('*'):
        for name in ('artifacts', 'subtask-artifacts', 'deliveries'):
            for path in (scene / name).rglob('*'):
                relative = path.relative_to(root)
                if (path.is_file() and not any(p.startswith('.') or p == '__pycache__' for p in relative.parts)
                        and path.resolve().is_relative_to(root.resolve())
                        and not path.name.lower().endswith(('.pem', '.key'))):
                    paths.append(path)
    return sorted(paths)


class Session:
    def __init__(self, app, job, root):
        self.app, self.job, self.root = app, job, root
        self.id = job['id']
        self.events = []
        self.condition = threading.Condition(threading.RLock())
        self.status, self.question, self.process = 'running', None, None
        self.turn_started = time.monotonic()

    def emit(self, event):
        with self.condition:
            if (event['type'] == 'trace' and event.get('event') == 'task_start'
                    and event.get('kind') == 'goal' and self.turn_started is None):
                # Sequential preset goals have no separate HTTP submission.
                self.turn_started = time.monotonic()
            if event['type'] in {'task_complete', 'error'}:
                if self.turn_started is not None:
                    event = {**event, 'total_elapsed_ms': max(0, int(
                        (time.monotonic() - self.turn_started) * 1000))}
                self.turn_started = None
            event = {**event, 'id': len(self.events) + 1}
            self.events.append(event)
            with (self.root / 'chat-events.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            if event['type'] == 'question':
                self.status, self.question = 'waiting', event
            elif event['type'] == 'idle':
                self.status = 'idle'
            elif event['type'] in {'error', 'finished'}:
                self.status = 'error' if event['type'] == 'error' or event.get('status') == 'blocked' else 'finished'
            self.condition.notify_all()

    def command(self, data):
        with self.condition:
            if not self.process or self.process.poll() is not None:
                raise ValueError('会话已经结束，请新建会话')
            kind = data.get('type')
            if kind == 'answer':
                if self.status != 'waiting' or data.get('request_id') != self.question['request_id']:
                    raise ValueError('这条问题已被回答或已失效')
                if self.question['kind'] == 'approval' and not isinstance(data.get('approved'), bool):
                    raise ValueError('请选择允许或拒绝')
            elif kind in {'task', 'continue', 'finish'}:
                if self.status != 'idle':
                    raise ValueError('请等当前任务完成后再发送')
            else:
                raise ValueError('Unknown command')
            if kind == 'continue':
                latest = next((e for e in reversed(self.events) if e['type'] == 'task_complete'), None)
                goals = [r for r in latest.get('records', []) if r.get('kind') == 'goal'] if latest else []
                if not goals or goals[-1]['execution_ok'] or data.get('task_id') not in {None, goals[-1]['task_id']}:
                    raise ValueError('没有匹配的未完成原任务')
                data = {**data, 'task_id': goals[-1]['task_id']}
            if kind not in {'finish', 'answer', 'continue'} and not str(data.get('text', '')).strip():
                raise ValueError('请输入任务内容')
            if kind in {'task', 'continue'}:
                # Answers remain part of the original turn, including human waiting time.
                self.turn_started = time.monotonic()
            self.process.stdin.write(json.dumps(data, ensure_ascii=False) + '\n')
            self.process.stdin.flush()
            self.status, self.question = 'running', None
            self.emit({'type': 'submitted', 'text': data.get('text', ''), 'command': kind})

    def run(self):
        job_path = self.root / 'ui-job.json'
        write_json(job_path, self.job)
        env = {**os.environ, **self.app.environment, 'SANDBOX_ROOT': str(self.root / 'workspace'),
               'SANDBOX_MODE': self.job['sandbox'], 'EVENT_LOG': str(self.root / 'runtime-events.jsonl'),
               'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}
        env['PYTHONPATH'] = str(PROJECT) + os.pathsep + env.get('PYTHONPATH', '')
        if os.name == 'nt':
            count = int(env.get('GIT_CONFIG_COUNT', '0'))
            env[f'GIT_CONFIG_KEY_{count}'] = 'core.longpaths'
            env[f'GIT_CONFIG_VALUE_{count}'] = 'true'
            env['GIT_CONFIG_COUNT'] = str(count + 1)
        try:
            self.process = subprocess.Popen([sys.executable, '-u', '-m', 'evaluation.web_worker', str(job_path)],
                                            cwd=PROJECT, env=env, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            encoding='utf-8', errors='replace', bufsize=1)
            with (self.root / 'worker.log').open('w', encoding='utf-8') as log:
                for line in self.process.stdout:
                    if line.startswith('MIDTEST_EVENT '):
                        self.emit(json.loads(line[len('MIDTEST_EVENT '):]))
                    else:
                        log.write(line)
                        log.flush()
            code = self.process.wait()
            if self.status not in {'finished', 'error'}:
                self.emit({'type': 'error', 'text': f'执行进程退出（{code}），可查看本地 worker.log'})
        except Exception as error:
            self.emit({'type': 'error', 'text': str(error)})


class Application:
    def __init__(self, suite, root, env_file=None):
        self.suite = load_suite(suite)
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.environment = read_env_file(env_file) if env_file else {}
        self.sessions, self.lock = {}, threading.Lock()
        self.templates = TeamTemplates(self.root / 'team-templates')
        self.draft_lock = threading.Lock()

    def team_draft(self, data):
        prompt = validate_request(data)
        if not self.draft_lock.acquire(blocking=False):
            raise DraftBusy('正在生成角色，请等待当前请求完成')
        start = time.time()
        error_code = None
        log_path = self.root / 'team-draft-events.jsonl'
        try:
            env = {**os.environ, **self.environment, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1',
                   'LLM_MAX_TOKENS': '8192', 'EVENT_LOG': str(log_path)}
            env['PYTHONPATH'] = str(PROJECT) + os.pathsep + env.get('PYTHONPATH', '')
            try:
                response = subprocess.run([sys.executable, '-u', '-m', 'evaluation.team_draft'],
                    input=json.dumps({'prompt': prompt}, ensure_ascii=False), cwd=PROJECT, env=env,
                    capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=200)
            except subprocess.TimeoutExpired:
                raise DraftError('timeout') from None
            except OSError:
                raise DraftError('worker_unavailable') from None
            try:
                if response.returncode != 0 or len(response.stdout) > 100000:
                    raise DraftError('worker_error')
                result = json.loads(response.stdout)
                if not isinstance(result, dict) or result.get('ok') is not True:
                    known = {'timeout', 'model_error', 'missing_model_key', 'empty_or_oversized_output',
                             'invalid_output', 'unexpected_tool_calls', 'worker_error'}
                    code = result.get('code') if isinstance(result, dict) else None
                    raise DraftError(code if isinstance(code, str) and code in known else 'worker_error')
                return normalize_draft(result['draft'])
            except (ValueError, TypeError, KeyError, RecursionError):
                raise DraftError('invalid_output') from None
        except DraftError as error:
            error_code = error.code
            raise
        finally:
            try:
                # Supplement the existing LLM event with a text-free request outcome.
                # This is not an execution LLM event and carries no duplicate token usage.
                event = {'ts': datetime.now(timezone.utc).isoformat(), 'kind': 'team-draft',
                         'name': 'generation', 'stage': 'team-draft', 'agent_id': 'team-draft',
                         'ok': error_code is None, 'error_type': error_code,
                         'duration_ms': int((time.time() - start) * 1000), 'tokens': None}
                with log_path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            except OSError:
                pass
            finally:
                self.draft_lock.release()

    def create(self, data):
        fields(data, {'team_source', 'team_template_id', 'scenario', 'task', 'mode', 'text',
                      'network', 'goal_calls', 'agent_steps', 'acceptance_criteria', 'profile'}, '会话请求')
        mode = data.get('mode', 'live')
        if mode not in {'live', 'offline'}:
            raise ValueError('Unknown mode')
        source = data.get('team_source')
        if source not in {None, 'custom', 'preset', 'midtest'}:
            raise ValueError('Unknown team_source')
        if 'acceptance_criteria' in data:
            criteria(data['acceptance_criteria'])
        if mode == 'offline' and source is not None:
            raise ValueError('离线演示仅执行内置流程，不接受自定义团队、日常任务或 Mid Test 启动请求')
        if source == 'custom':
            if 'scenario' in data or 'task' in data:
                raise ValueError('自定义团队不能同时选择预设 scenario/task')
            template = self.templates.get(data.get('team_template_id'))
            scene = template_scene(template, data.get('text'), data.get('acceptance_criteria', []))
        else:
            if 'team_template_id' in data:
                raise ValueError('team_template_id 仅用于自定义团队')
            suite = self.suite if mode != 'offline' else load_suite(PROJECT / 'evaluation/examples/offline-suite.json')
            selected = next((s for s in suite['scenarios'] if s['id'] == data.get('scenario')), None)
            if selected is None and mode == 'offline':
                selected = suite['scenarios'][0]
            if selected is None:
                raise ValueError('请选择团队或测试场景')
            scene = copy.deepcopy(selected)
            if source == 'preset':
                if 'task' in data:
                    raise ValueError('日常任务不接受预设 task')
                prompt = text(data.get('text'), '任务正文', 20000)
                scene['tasks'] = [{'id': 'chat-initial', 'prompt': prompt, 'checks': [],
                                   'criteria': criteria(data.get('acceptance_criteria', []))}]
            else:
                if 'acceptance_criteria' in data:
                    raise ValueError('验收要求仅用于日常任务或自定义团队')
                if source == 'midtest' and 'text' in data and data['text'] != '':
                    raise ValueError('Mid Test 使用原任务，不能替换任务正文')
                task_id = data.get('task', 'all')
                if task_id != 'all' and mode != 'offline':
                    scene['tasks'] = [t for t in scene['tasks'] if t['id'] == task_id]
                    if not scene['tasks']:
                        raise ValueError('Unknown task')
                prompt = str(data.get('text', '')).strip()
                if prompt and mode != 'offline':
                    scene['tasks'] = [{'id': 'chat-initial', 'prompt': prompt, 'checks': [], 'criteria': []}]
        scene = validate_suite({'version': 1, 'scenarios': [scene]})['scenarios'][0]
        profile = data.get('profile', 'standard')
        if profile not in {'standard', 'classroom'}:
            raise ValueError('profile must be standard or classroom')
        # standard keeps 80k characters of context before compaction; classroom (24k) is the economy option.
        scene = apply_profile({'scenarios': [scene]}, profile, data.get('network', 'off'))['scenarios'][0]
        if 'network' in data and data['network'] not in {'on', 'off'}:
            raise ValueError('network must be on or off')
        for field, target, maximum in [('goal_calls', 'max_model_calls', 1000), ('agent_steps', 'max_steps', 300)]:
            if field not in data:
                continue
            value = data[field]
            if isinstance(value, bool) or not isinstance(value, int) or not 2 <= value <= maximum:
                raise ValueError(f'{field} 必须是 2–{maximum} 的整数')
            if field == 'goal_calls':
                scene['goal_policy'][target] = value
                scene['goal_policy']['reserve_calls'] = min(scene['goal_policy'].get('reserve_calls', 8), value - 1)
            else:
                scene['spec_overrides'][target] = value
        with self.lock:
            if any(s.status not in {'finished', 'error'} for s in self.sessions.values()):
                raise ValueError('已有进行中的会话，请先结束它再新建')
            sid = 'chat-' + uuid.uuid4().hex[:12]
            base_id = scene['id']
            display_name = scene.get('name') or SCENE_NAMES.get(base_id, base_id)
            # New daily entry points isolate project state; legacy/Mid Test semantics stay intact.
            isolated = source in {'custom', 'preset'}
            if isolated:
                scene = isolate_session(scene, sid)
            snapshot = {'team_source': source or ('offline_demo' if mode == 'offline' else 'legacy'),
                        'template_id': data.get('team_template_id'), 'name': display_name,
                        'scene_id': scene['id'], 'base_scene_id': base_id, 'lead': scene['lead'],
                        'members': copy.deepcopy(scene['members']), 'tasks': copy.deepcopy(scene['tasks']),
                        'memory_policy': 'session_namespace' if isolated else 'scenario_namespace',
                        'cross_session_memory': not isolated, 'mode': mode,
                        'sandbox': 'local' if mode == 'offline' else 'docker',
                        'network': scene['network'], 'profile': scene['profile'],
                        'goal_policy': copy.deepcopy(scene['goal_policy']),
                        'spec_overrides': copy.deepcopy(scene['spec_overrides'])}
            scene['team_snapshot'] = copy.deepcopy(snapshot)
            root = self.root / sid
            directory = root / 'scenarios' / scene['id']
            directory.mkdir(parents=True)
            job = {'id': sid, 'scene': scene, 'directory': str(directory), 'mode': mode,
                   'sandbox': 'local' if mode == 'offline' else 'docker',
                   'memory_root': str(self.root / 'memory'), 'team_snapshot': snapshot}
            write_json(root / 'team.json', snapshot)
            write_json(root / 'ui-job.json', job)
            session = self.sessions[sid] = Session(self, job, root)
            session.emit({'type': 'created', 'scenario': scene['id'], 'mode': mode,
                          'tasks': scene['tasks'], 'team': snapshot})
            threading.Thread(target=session.run, daemon=True).start()
            return sid


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def respond(self, body, content_type='application/json; charset=utf-8', status=200, headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            host = self.headers.get('Host', '')
            if (host != f'127.0.0.1:{self.server.server_port}' and host != f'localhost:{self.server.server_port}'):
                return self.respond({'error': 'Invalid host'}, status=403)
            origin = self.headers.get('Origin')
            if origin and origin != 'http://' + host:
                return self.respond({'error': 'Invalid origin'}, status=403)
            length = int(self.headers.get('Content-Length', '0'))
            if not self.headers.get('Content-Type', '').startswith('application/json') or not 0 < length <= 100000:
                return self.respond({'error': 'Expected JSON (max 100 KB)'}, status=400)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Expected a JSON object')
            if self.path == '/api/sessions':
                return self.respond({'id': self.app.create(data)})
            if self.path == '/api/team-templates':
                return self.respond(self.app.templates.create(data))
            if self.path == '/api/team-draft':
                return self.respond(self.app.team_draft(data))
            parts = self.path.strip('/').split('/')
            if len(parts) == 4 and parts[:2] == ['api', 'sessions'] and parts[3] == 'command':
                self.app.sessions[parts[2]].command(data)
                return self.respond({'ok': True})
            self.respond({'error': 'Not found'}, status=404)
        except DraftBusy as error:
            self.respond({'error': str(error)}, status=409)
        except DraftError:
            self.respond({'error': FAILURE}, status=502)
        except (ValueError, KeyError, TypeError, OSError) as error:
            self.respond({'error': str(error)}, status=400)

    def do_GET(self):
        try:
            if self.headers.get('Host') not in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}:
                return self.respond({'error': 'Invalid host'}, status=403)
            url = urlsplit(self.path)
            if url.path in {'/', '/app.js', '/markdown.js', '/style.css'}:
                name = {'/': 'index.html'}.get(url.path, url.path[1:])
                return self.respond((STATIC / name).read_bytes(), mimetypes.guess_type(name)[0] + '; charset=utf-8')
            if url.path == '/api/config':
                return self.respond({'scenarios': [{'id': s['id'], 'lead': s['lead'], 'members':
                    [{'id': m['id'], 'title': m['title'], 'prompt': m['prompt']} for m in s['members']], 'tasks': s['tasks'],
                    'name': s.get('name') or SCENE_NAMES.get(s['id'], s['id'])}
                    for s in self.app.suite['scenarios']]})
            if url.path == '/api/team-templates':
                return self.respond(self.app.templates.list())
            if url.path == '/api/sessions':
                return self.respond([{'id': p.name, 'status': self.app.sessions[p.name].status
                    if p.name in self.app.sessions else 'history'} for p in sorted(self.app.root.glob('chat-*'), reverse=True)
                    if p.is_dir()])
            parts = url.path.strip('/').split('/')
            if len(parts) >= 4 and parts[:2] == ['api', 'sessions']:
                sid = parts[2]
                if not sid.startswith('chat-') or not sid[5:].isalnum():
                    raise ValueError('Invalid session')
                root = self.app.root / sid
                action = parts[3]
                if action == 'events':
                    return self.events(sid)
                if action == 'files':
                    return self.respond([{'name': p.name, 'path': p.relative_to(root).as_posix(),
                        'size': p.stat().st_size, 'url': f'/api/sessions/{sid}/file/' + quote(p.relative_to(root).as_posix())}
                        for p in artifact_files(root)])
                if action == 'file':
                    relative = unquote('/'.join(parts[4:]))
                    candidate = root / relative
                    # Compare lexical paths and resolved boundaries; traversal/symlinks cannot escape.
                    if relative not in {p.relative_to(root).as_posix() for p in artifact_files(root)}:
                        return self.respond({'error': 'File not found'}, status=404)
                    headers = {'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:; connect-src 'none'"}
                    if 'download' in parse_qs(url.query, keep_blank_values=True):
                        headers['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(candidate.name)
                    mime = mimetypes.guess_type(candidate.name)[0] or 'application/octet-stream'
                    if candidate.suffix.lower() in {'.md', '.txt', '.py', '.csv', '.json'}:
                        mime = 'text/plain'
                    return self.respond(candidate.read_bytes(), mime + '; charset=utf-8', headers=headers)
            self.respond({'error': 'Not found'}, status=404)
        except (ValueError, KeyError, OSError) as error:
            self.respond({'error': str(error)}, status=400)

    def events(self, sid):
        session = self.app.sessions.get(sid)
        cursor = int(self.headers.get('Last-Event-ID', '0'))
        if cursor < 0:
            raise ValueError('Invalid cursor')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                if session:
                    with session.condition:
                        events = session.events[cursor:]
                        done = session.status in {'finished', 'error'}
                        if not events and not done:
                            session.condition.wait(timeout=10)
                else:
                    path = self.app.root / sid / 'chat-events.jsonl'
                    events = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()][cursor:] if path.exists() else []
                    done = True
                for event in events:
                    self.wfile.write(f"id: {event['id']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode('utf-8'))
                    cursor = event['id']
                if done and not events:
                    self.wfile.write(b'event: closed\ndata: {}\n\n')
                    self.wfile.flush()
                    return
                self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def main(argv=None):
    parser = argparse.ArgumentParser(description='Mid Test local chat UI')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--open', action='store_true', help='Open the UI in the default browser')
    parser.add_argument('--suite', default=str(PROJECT / 'evaluation/suites/midtest/suite.json'))
    parser.add_argument('--out', default=str(PROJECT / '.evaluation/ui'))
    parser.add_argument('--env-file', default=str(PROJECT / '.env'))
    args = parser.parse_args(argv)
    app = Application(args.suite, args.out, args.env_file if Path(args.env_file).exists() else None)
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.app = app
    print(f'Mid Test chat: http://127.0.0.1:{server.server_port}', flush=True)
    if args.open:
        import webbrowser
        webbrowser.open(f'http://127.0.0.1:{server.server_port}')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        for session in app.sessions.values():
            if session.process and session.process.poll() is None:
                session.process.terminate()


if __name__ == '__main__':
    main()
