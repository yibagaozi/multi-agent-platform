"""Offline replay of recorded requests. No model, sandbox or evaluation services.

Run with python -m evaluation.context_replay <run_dir> ...
Keep the actual tool outputs, control messages and attempt boundaries fixed. This
measures what the model could see, not how it would have acted in another run.
"""
import argparse
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path

from orchestrator.agent import READ_TOOLS, STALLED_NOTICE, WORKSPACE_MUTATORS, _evidence_detail, read_range
from orchestrator.context import compact_messages, message_size

STRATEGIES = {'S16': (16000, False), 'S80': (80000, False), 'S80L': (80000, True)}
WARNING = 'No visible deliverable files changed'


def pairing_errors(messages):
    """Count orphan replies, duplicate simultaneous IDs and missing replies."""
    pending = set()
    errors = 0
    for message in messages:
        if message['role'] == 'tool':
            key = message.get('tool_call_id')
            if key not in pending:
                errors += 1
            else:
                pending.remove(key)
        else:
            errors += len(pending)
            pending.clear()
            for call in message.get('tool_calls', []):
                key = call.get('id')
                if not key or key in pending:
                    errors += 1
                else:
                    pending.add(key)
    return errors + len(pending)


@dataclass
class Metrics:
    counts: Counter = field(default_factory=Counter)
    sizes: list = field(default_factory=list)

    def row(self, run, name):
        def ratio(key):
            n, d = self.counts[key], self.counts[key + '_total']
            return f'{n}/{d} ({n/d:.1%})' if d else '—'

        sizes = sorted(self.sizes)
        distribution = ' / '.join(str(sizes[ceil(len(sizes)*q)-1]) for q in (.5, .95, 1))
        return (f'| {run} | {name} | {len(sizes)} | {ratio("reads")} | {ratio("notes")} | '
                f'{ratio("edit")} | {distribution} | {self.counts["errors"]} |')


def read_key(event):
    return read_range(event['name'], event['args']), event['message']['content']


class Attempt:
    """Track positions in this attempt's append-only transcript, never a sibling's."""

    def __init__(self, start):
        self.first_new = len(start['messages']) - 1
        self.cursor = len(start['messages'])
        self.pending = []
        self.refs = {}
        self.evidence = {}
        self.pages = defaultdict(set)
        self.notes = Counter()
        self.failed_edit = None
        self.shown = {}
        self.reads = {}
        self.read_count = 0
        self.ever_shown = defaultdict(set)

    def tool(self, event, stats):
        # Delay indexing the whole batch until the next request. Two identical
        # calls in a single batch cannot have seen one another's output.
        self.pending.append(event)
        if event['ok'] and event['name'] in READ_TOOLS:
            previous = self.pages.get(read_key(event))
            if previous:
                for name, metric in stats.items():
                    metric.counts['reads_total'] += 1
                    metric.counts['reads'] += bool(previous & self.shown[name])

    def request(self, event, stats):
        raw = event['raw_messages']
        added = [i for i in range(self.cursor, len(raw)) if raw[i]['role'] == 'tool']
        if len(added) != len(self.pending):
            raise ValueError(f"Missing tool observations in attempt {event['attempt_id']}")
        previous_reads = self.reads.copy()
        read_turn = any(tool['name'] in READ_TOOLS for tool in self.pending)
        for i, tool in zip(added, self.pending):
            message = raw[i]
            if message != tool['message']:
                raise ValueError(f"Transcript mismatch at {event['attempt_id']}:{i}")
            name, args, ok = tool['name'], tool['args'], tool['ok']
            if name == 'read_evidence':
                if ok:
                    self.refs[i] = (args['id'], args.get('offset', 0))
            else:
                eid = f"{event['attempt_id']}:{i}"
                self.refs[i] = eid
                self.evidence[eid] = dict(name=name, ok=ok, detail=_evidence_detail(name, args))
            if ok and name in WORKSPACE_MUTATORS:
                self.reads.clear()
            if ok and name in READ_TOOLS:
                self.read_count += 1
                self.pages[read_key(tool)].add(i)
                self.reads[i] = read_range(name, args)
            if name == 'delegate':
                self.notes[message['tool_call_id']] += message['content'].count(WARNING)
            if not ok and name in ('write_file', 'update_file'):
                self.failed_edit = i
        self.pending.clear()
        self.cursor = len(raw)
        for label, (limit, lazy) in STRATEGIES.items():
            seen = self.ever_shown[label]
            abbreviated = {v for k, v in previous_reads.items() if k not in seen}
            abbreviated -= {v for k, v in previous_reads.items() if k in seen}
            priority = {i for i in added if self.reads.get(i) in abbreviated}
            shown = set()
            messages = self._view(event, limit, lazy, priority, shown, read_turn)
            self.shown[label] = shown
            seen.update(shown)
            seen.update(i for i in added if i in self.reads and self.reads[i][0] == 'read_file'
                        and len(raw[i]['content']) > limit // 2)
            metric = stats[label]
            metric.sizes.append(sum(map(message_size, messages)))
            c = metric.counts
            c['errors'] += pairing_errors(messages)
            # Count each warning separately, including multiple workers per batch.
            visible = Counter()
            for m in messages:
                if m['role'] == 'tool' and m['tool_call_id'] in self.notes:
                    visible[m['tool_call_id']] += m['content'].count(WARNING)
            c['notes_total'] += sum(self.notes.values())
            c['notes'] += sum((visible & self.notes).values())
            if self.failed_edit is not None:
                c['edit_total'] += 1
                c['edit'] += self.failed_edit in shown

    def _view(self, event, limit, lazy, priority, shown, read_turn):
        raw, actual = event['raw_messages'], event['messages']
        retry = event.get('final_response_retry', False)
        # Keep the independent supplementary handoff cap in all arms.
        tail = []
        if not retry and actual[-1]['role'] == 'user' and actual[-1] != raw[-1]:
            tail = [actual[-1]]
        # The standard loop reserves room even on a read turn that does not
        # end up needing a warning. Keep the recorded warning decision fixed.
        reserve = sum(map(message_size, tail))
        if read_turn and self.read_count >= 3 and event.get('tools'):
            reserve = max(reserve, message_size({'role': 'user', 'content': STALLED_NOTICE}))
        extra = message_size(actual[0]) - message_size(raw[0]) + reserve
        messages = compact_messages(
            raw, self.first_new, self.refs, self.evidence, lazy=lazy, shown=shown,
            max_chars=6000 if retry else max(1, limit - extra),
            result_chars=350 if retry else 1000, priority=priority,
            page_chars=None if retry else limit // 2)
        messages[0] = actual[0]
        if retry:
            messages[-1] = actual[-1]  # recorded successful-write list
        return messages + tail


def replay(run):
    stats = {key: Metrics() for key in STRATEGIES}
    for path in sorted((run / 'scenarios').glob('*/trace.jsonl')):
        attempts = {}
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                event = json.loads(line)
                aid = event.get('attempt_id')
                kind = event['event']
                if kind == 'agent_start':
                    attempts[aid] = Attempt(event)
                elif kind == 'model_request':
                    attempts[aid].request(event, stats)
                elif kind == 'tool_result':
                    attempts[aid].tool(event, stats)
                elif kind == 'agent_finish':
                    attempts.pop(aid, None)
    if not stats['S16'].sizes:
        raise ValueError(f'No recorded model requests under {run}')
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs', nargs='+', type=Path)
    runs = parser.parse_args().runs
    total = {key: Metrics() for key in STRATEGIES}
    print('| Run | Strategy | Requests | Repeated reads visible | Delegate warnings | Latest failed edit '
          '| Message chars p50 / p95 / max | Pair errors |')
    print('|---|---|---:|---:|---:|---:|---:|---:|')
    for run in runs:
        for key, metric in replay(run).items():
            print(metric.row(run.name, key))
            total[key].counts.update(metric.counts)
            total[key].sizes.extend(metric.sizes)
    if len(runs) > 1:
        for key, metric in total.items():
            print(metric.row('Total', key))
    print('\nWarnings and latest failed edits are measured per subsequent request in the same attempt. '
          'Sizes sum serialized message characters, excluding tool schemas. Supplementary calls keep the 6000-char cap.')


if __name__ == '__main__':
    main()
