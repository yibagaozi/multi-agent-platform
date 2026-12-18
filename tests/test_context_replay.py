import copy
import json

from evaluation.context_replay import WARNING, pairing_errors, replay
from orchestrator.context import compact_messages, message_size


def exchange(name, key, output):
    return [{'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': key, 'function': {'name': name, 'arguments': '{}'}}]},
            {'role': 'tool', 'content': output, 'tool_call_id': key}]


def test_lazy_keeps_arguments_results_and_whole_pinned_turns():
    messages = [{'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'task'}]
    messages += exchange('ask_human', 'h', 'answer' * 100)
    messages += exchange('run_python', 'p', 'old' * 2000)
    messages[4]['tool_calls'][0]['function']['arguments'] = json.dumps({'code': 'z' * 5000})
    messages += exchange('web_fetch', 'w', 'latest' * 400)
    original = copy.deepcopy(messages)
    for limit, expected in [(80000, messages), (4000, messages[:4] + messages[-2:])]:
        shown = set()
        view = compact_messages(messages, 1, {}, {}, max_chars=limit, result_chars=100,
                                lazy=True, shown=shown)
        assert [m for m in view if 'Execution-state index' not in m['content']] == expected
        assert shown == ({3, 5, 7} if limit == 80000 else {3, 7})
        assert sum(map(message_size, view)) <= limit
        assert not pairing_errors(view)
    assert messages == original


def test_lazy_excerpts_oversized_last_batch_without_losing_human_reply():
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'task'}]
    messages += exchange('ask_human', 'h', 'yes' * 100)
    messages += exchange('web_fetch', 'w', 'body' * 1000)
    view = compact_messages(messages, 1, {5: 'id'}, {}, max_chars=1800, result_chars=300, lazy=True)
    assert view[3] == messages[3] and 'Full tool evidence: id' in view[5]['content']
    assert not pairing_errors(view)
    assert pairing_errors(view[:-1]) == pairing_errors([view[-1]]) == 1


def test_replay_counts_prior_turns_only_and_separates_attempts(tmp_path):
    directory = tmp_path / 'scenarios' / 'scene'
    directory.mkdir(parents=True)
    records = []
    for aid in ('a', 'b'):
        raw = [{'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'task'}]

        def emit(kind, **data):
            records.append(json.dumps(dict(event=kind, attempt_id=aid, **data)))

        emit('agent_start', messages=raw)
        emit('model_request', messages=raw, raw_messages=raw)
        calls = [('read_file', 'r', 'page' * 1000), ('read_file', 's', 'page' * 1000),
                 ('delegate', 'd', 'x' * 800 + WARNING + 'y' * 800),
                 ('update_file', 'u', '[invalid_args] missing')]
        pairs = [exchange(*c) for c in calls]
        raw.append({'role': 'assistant', 'content': '',
                    'tool_calls': [a['tool_calls'][0] for a, _ in pairs]})
        for (name, _, _), (_, reply) in zip(calls, pairs):
            raw.append(reply)
            emit('tool_result', name=name, message=reply, args={'path': 'file'}, ok=name != 'update_file')
        emit('model_request', messages=raw, raw_messages=raw)
        emit('tool_result', name='read_file', message=pairs[0][1], args={'path': 'file'}, ok=True)
    (directory / 'trace.jsonl').write_text('\n'.join(records))
    stats = replay(tmp_path)
    assert stats['S16'].counts['notes'] == 0
    for key in stats:
        c = stats[key].counts
        assert c['reads'] == c['reads_total'] == c['notes_total'] == c['edit'] == 2
        assert not c['errors']
    assert stats['S80L'].counts['notes'] == 2
