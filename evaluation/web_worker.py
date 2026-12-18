"""Isolated chat worker. JSON lines on stdin; prefixed events on stdout."""
import json
import sys
import subprocess
import threading
import uuid
from pathlib import Path

PREFIX = 'MIDTEST_EVENT '
_lock = threading.Lock()


def emit(event):
    with _lock:
        print(PREFIX + json.dumps(event, ensure_ascii=False), flush=True)


def receive():
    line = sys.stdin.readline()
    if not line:
        raise EOFError('Chat server disconnected')
    return json.loads(line)


def human(agent_id, request):
    request_id = uuid.uuid4().hex
    emit({'type': 'question', 'request_id': request_id, 'agent_id': agent_id,
          'kind': request.kind, 'text': request.prompt})
    command = receive()
    if command.get('type') != 'answer' or command.get('request_id') != request_id:
        raise ValueError('Unexpected human response')
    return {'answer': command.get('text', ''), 'approved': command.get('approved') is True}


def main():
    job = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    import runtime
    from runtime.sandbox import remove_containers_on_terminate
    remove_containers_on_terminate()  # ending a session stops this worker with SIGTERM
    from runtime.llm import set_stream_observer
    from .worker import run_scenario
    from .recording import write_json
    from .report import generate_report
    directory = Path(job['directory'])
    scene = job['scene']
    if job['mode'] == 'live' and runtime.config.LLM_API_KEY:
        for command, message in [(['docker', 'info', '--format', '{{.ServerVersion}}'], 'Docker 未启动'),
                                 (['docker', 'image', 'inspect', runtime.config.SANDBOX_IMAGE],
                                  '沙箱镜像不存在，请先执行 docker build -t multi-agent-sandbox -f runtime/Dockerfile .'),
                                 (['docker', 'compose', 'version'], 'Docker Compose 不可用，沙箱需要它启动')]:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            if result.returncode:
                raise RuntimeError(message)
    if job['mode'] == 'offline':
        from .offline import ScriptedRuntime
        runtime = ScriptedRuntime(runtime, scene.get('offline_responses', {}))
    member_ids = {member['id'] for member in scene['members']}
    set_stream_observer(lambda event: emit(event) if event.get('agent_id') in member_ids else None)
    runtime.subscribe(lambda e: emit({'type': 'runtime', **e}))

    def next_task():
        emit({'type': 'idle'})
        command = receive()
        if command.get('type') == 'finish':
            return None
        if command.get('type') == 'continue':
            return {'id': 'continue', 'action': 'continue', 'target_task_id': command.get('task_id'),
                    'prompt': command.get('text') or 'Continue the unfinished work.'}
        if command.get('type') != 'task' or not command.get('text', '').strip():
            raise ValueError('Expected a task')
        return {'id': 'chat-' + uuid.uuid4().hex[:10], 'prompt': command['text'],
                'checks': [], 'criteria': []}

    result = run_scenario(scene, runtime, directory, run_id=job['id'],
                          memory_root=Path(job['memory_root']), human=human,
                          mode=job['mode'], human_mode='interactive', observer=emit,
                          next_task=next_task, judge_enabled=job['mode'] == 'live',
                          consolidate_enabled=job['mode'] == 'live')
    # Match the report format used by the terminal evaluator.
    write_json(directory.parent.parent / 'run.json', {'run_id': job['id'], 'mode': job['mode'],
               'scenario_ids': [scene['id']], 'human': 'interactive', 'memory': 'on',
               'profile': scene.get('profile', 'standard'), 'network': scene['network'],
               'team_source': job.get('team_snapshot', {}).get('team_source', 'legacy')})
    write_json(directory.parent.parent / 'suite.json', {'version': 1, 'scenarios': [scene]})
    generate_report(directory.parent.parent)
    if result['status'] == 'blocked':
        emit({'type': 'error', 'text': result.get('error', '运行未能启动')})
    emit({'type': 'finished', 'status': result['status']})


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        emit({'type': 'error', 'text': str(error)})
        raise SystemExit(1)
