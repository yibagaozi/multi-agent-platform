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

from orchestrator.agent import READ_TOOLS, STALLED_NOTICE, WORKSPACE_MUTATORS, _evidence_detail, _norm_path, read_range
from orchestrator.context import merge_user_messages, _select_turns, compact_messages, handoff_chars, message_size

STRATEGIES = {'S16': (16000, 'excerpt'), 'S80': (80000, 'excerpt'),
              'S80L': (80000, 'evict'), 'S80P': (80000, 'lazy')}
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
        return (f'| {run} | {name} | {len(sizes)} | {ratio("reads")} | {ratio("range")} | '
                f'{ratio("notes")} | {ratio("edit")} | {ratio("note_facts")} | {ratio("edit_facts")} | '
                f'{distribution} | {self.counts["errors"]} |')


def read_key(event):
    return event['message']['content'].replace('\r\n', '\n').strip()


class Attempt:
    """Track positions in this attempt's append-only transcript, never a sibling's."""

    def __init__(self, start):
        self.first_new = len(start['messages']) - 1
        self.cursor = len(start['messages'])
        self.pending = []
        self.refs = {}
        self.evidence = {}
        self.pages = defaultdict(set)
        self.ranges = defaultdict(set)
        self.notes = Counter()
        self.failed_edits = {}
        self.last_visible = defaultdict(dict)
        self.shown = {}
        self.reads = {}
        self.read_count = 0
        self.ever_shown = defaultdict(set)

    def tool(self, event, stats):
        # Delay indexing the whole batch until the next request. Two identical
        # calls in a single batch cannot have seen one another's output.
        self.pending.append(event)
        if event['ok'] and event['name'] in READ_TOOLS:
            original = (read_range(event['name'], event['args']), event['message']['content'])
            for key, previous in [('reads', self.pages.get(read_key(event))), ('range', self.ranges.get(original))]:
                if previous:
                    for name, metric in stats.items():
                        metric.counts[key + '_total'] += 1
                        metric.counts[key] += bool(previous & self.shown[name])
                        if key == 'reads':
                            metric.counts[event['name'] + '_repeats'] += 1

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
                eid = tool.get('evidence_id', f"{event['attempt_id']}:{i}")
                if eid:
                    self.refs[i] = eid
                    self.evidence[eid] = dict(name=name, ok=ok, detail=_evidence_detail(name, args))
            if ok and name in WORKSPACE_MUTATORS:
                self.reads.clear()
            if ok and read_key(tool):
                self.pages[read_key(tool)].add(i)
            if ok and name in READ_TOOLS:
                self.read_count += 1
                self.reads[i] = read_range(name, args)
                self.ranges[self.reads[i], message['content']].add(i)
            if name == 'delegate':
                self.notes[message['tool_call_id']] += message['content'].count(WARNING)
            if name in ('write_file', 'update_file'):
                path = _norm_path(args['path']) if isinstance(args, dict) and args.get('path') else None
                if eid:
                    self.evidence[eid]['edit_path'] = path
                if ok and path:
                    self.failed_edits = {j: p for j, p in self.failed_edits.items() if p != path}
                elif not ok:
                    self.failed_edits[i] = path
        self.pending.clear()
        self.cursor = len(raw)
        for label, (limit, mode) in STRATEGIES.items():
            seen = self.ever_shown[label]
            abbreviated = {v for k, v in previous_reads.items() if k not in seen}
            abbreviated -= {v for k, v in previous_reads.items() if k in seen}
            priority = {i for i in added if self.reads.get(i) in abbreviated}
            shown = set()
            messages = self._view(event, limit, mode, priority, shown, read_turn)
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
            if self.failed_edits:
                c['edit_total'] += 1
                c['edit'] += max(self.failed_edits) in shown
            # Freeze each fact's last observation when its path is fixed or
            # the attempt ends. Long attempts then carry no extra weight.
            for key, count in self.notes.items():
                for n in range(count):
                    self.last_visible[label]['note_facts', key, n] = n < visible[key]
            for i in self.failed_edits:
                self.last_visible[label]['edit_facts', i] = i in shown

    def finish(self, stats):
        for label, facts in self.last_visible.items():
            for key, visible in facts.items():
                stats[label].counts[key[0] + '_total'] += 1
                stats[label].counts[key[0]] += visible

    def _view(self, event, limit, mode, priority, shown, read_turn):
        raw, actual = event['raw_messages'], event['messages']
        retry = event.get('final_response_retry', False)
        tail = event.get('request_notes', [])
        if 'request_notes' not in event and not retry and actual[-1]['role'] == 'user' and actual[-1] != raw[-1]:
            tail = [actual[-1]]
            if actual[-2].get('content') == STALLED_NOTICE:
                tail.insert(0, actual[-2])
        # The standard loop reserves room even on a read turn that does not
        # end up needing a warning. Keep the recorded warning decision fixed.
        reserve = sum(map(message_size, tail))
        if (read_turn and self.read_count >= 3 and event.get('tools')
                and not any(m.get('content') == STALLED_NOTICE for m in tail)):
            reserve += message_size({'role': 'user', 'content': STALLED_NOTICE})
        extra = message_size(actual[0]) - message_size(raw[0]) + reserve
        max_chars = handoff_chars(raw, self.first_new, limit, mode == 'lazy') if retry else max(1, limit - extra)
        if mode == 'evict':
            # Freeze the stage-0 eviction-only baseline for comparison.
            selected = dict(enumerate(raw))
            note = None
            if sum(map(message_size, raw)) > max_chars:
                selected, note = _select_turns(raw, self.first_new, self.evidence, max_chars)
            if sum(map(message_size, selected.values())) <= max_chars:
                shown.update(i for i, m in selected.items() if m['role'] == 'tool')
                messages = [selected[i] for i in sorted(selected)]
                if note and len(messages) < len(raw):
                    messages.insert(1, note)
                messages[0] = actual[0]
                if retry and 'Paths observed in successful writes:' not in raw[-1]['content']:
                    messages[-1] = actual[-1]
                return merge_user_messages(messages + tail)
        messages = compact_messages(
            raw, self.first_new, self.refs, self.evidence, lazy=mode == 'lazy', shown=shown,
            max_chars=max_chars,
            result_chars=350 if retry else 1000, priority=priority,
            page_chars=None if retry else limit // 2)
        messages[0] = actual[0]
        if retry and 'Paths observed in successful writes:' not in raw[-1]['content']:
            messages[-1] = actual[-1]  # older traces added successful writes after compaction
        return merge_user_messages(messages + tail)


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
                    attempts.pop(aid).finish(stats)
        for attempt in attempts.values():
            attempt.finish(stats)
    if not stats['S16'].sizes:
        raise ValueError(f'No recorded model requests under {run}')
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs', nargs='+', type=Path)
    runs = parser.parse_args().runs
    total = {key: Metrics() for key in STRATEGIES}
    print('| Run | Strategy | Requests | Content repeats | Same range | Warnings/request | Latest failed edit/request '
          '| Warnings/fact | Failed edits/fact | Message chars p50 / p95 / max | Pair errors |')
    print('|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    for run in runs:
        for key, metric in replay(run).items():
            print(metric.row(run.name, key))
            total[key].counts.update(metric.counts)
            total[key].sizes.extend(metric.sizes)
    if len(runs) > 1:
        for key, metric in total.items():
            print(metric.row('Total', key))
    print('\nContent repeats compare nonempty successful outputs across tools on earlier turns (trimmed, CRLF normalized). '
          'Facts are scored at their last request before a successful edit of that path or attempt end. '
          'Sizes sum serialized message characters, excluding tool schemas. S80P reserves 6000 characters '
          'for supplementary history in addition to the fixed prompt, within the context limit.')


if __name__ == '__main__':
    main()
