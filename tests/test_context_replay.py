import copy
import json

from evaluation.context_replay import WARNING, _intact_tool_indices, pairing_errors, replay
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
        view = compact_messages(messages, 1, {}, {}, max_chars=limit, result_chars=100)
        shown = _intact_tool_indices(messages, view)
        assert [m for m in view if 'Execution-state index' not in m['content']] == expected
        assert shown == ({3, 5, 7} if limit == 80000 else {3, 7})
        assert sum(map(message_size, view)) <= limit
        assert not pairing_errors(view)
    assert messages == original


def test_lazy_excerpts_oversized_last_batch_without_losing_human_reply():
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'task'}]
    messages += exchange('ask_human', 'h', 'yes' * 100)
    messages += exchange('web_fetch', 'w', 'body' * 1000)
    view = compact_messages(messages, 1, {5: 'id'}, {}, max_chars=1800, result_chars=300)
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


def test_progressive_shortens_oldest_before_eviction_and_reports_intact_results():
    messages = [{'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'task'}]
    messages += exchange('web_fetch', 'w', 'A' * 3600)
    messages += exchange('run_python', 'p', 'B' * 2000)
    messages += exchange('read_file', 'r', 'C' * 2000)
    view = compact_messages(messages, 1, {3: 'e1'}, {}, max_chars=7000, result_chars=300)
    shown = _intact_tool_indices(messages, view)
    assert len(view) == len(messages) and view[4:] == messages[4:]
    assert 'Full tool evidence: e1' in view[3]['content'] and shown == {5, 7}
    assert sum(map(message_size, view)) <= 7000 and not pairing_errors(view)


def test_evicted_delegate_still_has_all_facts_and_latest_batch_gets_remaining_space():
    messages = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'goal'}]
    headers = '[runtime_error] [facts] dev | failed edits: 4\n[facts] qa | changed: none'
    messages += exchange('delegate', 'd', headers + '\n\n---\n\n' + 'claimed success' * 500)
    messages[2]['tool_calls'][0]['function']['arguments'] = json.dumps({'task': 'brief' * 3000})
    messages += exchange('ask_human', 'h', 'human answer')
    a, b = exchange('web_fetch', 'w', 'A' * 15000), exchange('run_python', 'p', 'B' * 15000)
    a[0]['tool_calls'] += b[0]['tool_calls']
    messages.extend([*a, b[1]])
    view = compact_messages(messages, 1, {3: 'e1', 7: 'e2', 8: 'e3'}, {},
                            max_chars=15000, result_chars=300)
    shown = _intact_tool_indices(messages, view)
    assert headers in view[1]['content'] and 'claimed success' not in str(view)
    assert not pairing_errors(view) and sum(map(message_size, view)) <= 15000
    assert shown == {5}
    assert all(len(m['content']) > 6000 and 'Full tool evidence:' in m['content'] for m in view[-2:])


def test_replay_matches_prior_content_across_tools_and_expires_resolved_edits(tmp_path):
    directory = tmp_path / 'scenarios' / 's'
    directory.mkdir(parents=True)
    raw = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'goal'}]
    rows = []

    def emit(event, **kwargs):
        rows.append(json.dumps(dict(event=event, attempt_id='a', **kwargs)))

    emit('agent_start', messages=raw)
    for i, (name, path, output, ok) in enumerate([
        ('web_fetch', '', 'source\r\ntext  ', True),
        ('read_evidence', '', 'source\ntext', True),
        ('update_file', '/workspace/./a', 'bad anchor', False),
        ('write_file', 'b', 'wrote b', True),
        ('write_file', 'a', 'wrote a', True),
    ]):
        emit('model_request', messages=raw, raw_messages=raw)
        raw += exchange(name, str(i), output)
        args = {'id': 'a:3'} if name == 'read_evidence' else {'path': path}
        if name == 'update_file':
            args['edits'] = [{'old': 'a', 'new': 'b'}]
        emit('tool_result', name=name, args=args, ok=ok, message=raw[-1])
    emit('model_request', messages=raw, raw_messages=raw)
    emit('agent_finish')
    (directory / 'trace.jsonl').write_text('\n'.join(rows))
    for metric in replay(tmp_path).values():
        c = metric.counts
        assert c['reads_total'] == c['reads'] == 1 and c['range_total'] == 0
        assert c['edit_total'] == c['edit'] == 2
        assert c['edit_facts_total'] == c['edit_facts'] == 1


def test_batch_edit_compaction_preserves_structure_and_path():
    from orchestrator.context import _compact_arguments
    from orchestrator.progress import edit_path

    args = {'path': '/workspace/./doc', 'edits': [{'old': 'a' * 4000, 'new': 'b' * 5000, 'count': 2},
                                                 {'old': 'small', 'new': ''}]}
    fn = {'name': 'update_file', 'arguments': json.dumps(args)}
    _compact_arguments(fn, 800)
    view = json.loads(fn['arguments'])
    assert edit_path(view) == 'doc' and view['edits'][1] == args['edits'][1]
    assert view['edits'][0]['count'] == 2
    assert all('sha256' in view['edits'][0][key] for key in ('old', 'new'))
