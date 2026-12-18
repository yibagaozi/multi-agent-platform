import json
import pytest

from orchestrator import Agent, AgentSpec, Team
from orchestrator.agent import _is_intent_only, _needs_human_redirect, repeated_reads
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.context import message_size
from orchestrator.contracts import LLMResponse
from orchestrator.delivery import workspace_digest
from tests.fakes import ALL_TOOLS, FakeRuntime, say, ok, call, fail


def _batch(*specs):
    return LLMResponse(
        content="",
        tool_calls=[{"id": f"c{i}", "name": name, "args": args} for i, (name, args) in enumerate(specs, 1)],
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def test_retrieved_middle_is_visible_and_pagination_uses_original_id():
    rt = FakeRuntime([], results={'read_file': ok('a' * 2000 + 'NEEDLE' + 'z' * 5000)})
    def respond(messages, tools=None, **kwargs):
        if messages[-1]['role'] == 'user':
            return call('read_file', {'path': 'doc'})
        text = messages[-1]['content']
        if 'Full tool evidence:' in text:
            eid = text.split('Full tool evidence: ')[1].split(';')[0]
            assert not hasattr(rt, 'eid')
            rt.eid = eid
            return call('read_evidence', {'id': eid})
        assert 'NEEDLE' in text and f'id={rt.eid} offset=4000' in text
        return say('done')
    rt.chat = respond
    assert Agent(AgentSpec('a', 'p', context_chars=8000, tool_result_chars=300), rt).run('g', 'inspect').ok


def test_alternating_read_loop_breaks_and_write_reenables_reads():
    reads = [call('read_file', {'path': 'f', 'start_line': line}) for line in (1, 20, 1, 20, 1)]
    rt = FakeRuntime(reads + [call('write_file', {'path': 'f', 'content': 'fixed'}), say('ok')],
                     results={'read_file': lambda a: ok(str(a['start_line']))})
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'edit').ok
    tools = [[s['function']['name'] for s in c['tools']] for c in rt.chat_calls]
    assert 'read_file' in tools[4] and 'read_file' in tools[5] and 'read_file' in tools[6]
    assert 'write_file' in tools[5]
    assert 'repeated page scan' in rt.chat_calls[5]['messages'][-1]['content']
    assert 'repeated page scan' not in rt.chat_calls[6]['messages'][-1]['content']


def test_worker_supplement_uses_only_unreserved_calls():
    for total, expected in [(2, False), (3, True)]:
        budget = GoalBudget(GoalPolicy(max_model_calls=total, reserve_calls=1, final_response_calls=1), 'lead')
        rt = FakeRuntime([say(''), say('partial')])
        spec = AgentSpec('dev', 'p', max_steps=1, finalize_steps=1, final_response_retries=1)
        result = Agent(spec, rt, budget_provider=lambda _: budget).run('g.1', 'inspect')
        assert result.supplementary_final == expected
        assert budget.remaining() == 1 and budget.final_calls == 0


def test_interruption_allows_only_one_distinct_retry():
    budget = GoalBudget(GoalPolicy(max_dispatches_per_agent=1), 'lead')
    assert not budget.assign([('dev', 'first')])
    budget.note_interruption('dev')
    assert 'already' in budget.assign([('dev', 'first')])
    assert not budget.assign([('dev', 'repair')])
    budget.note_interruption('dev')
    assert 'dispatch limit' in budget.assign([('dev', 'again')])


def test_digest_tracks_dotfiles_and_equal_size_rewrites(tmp_path):
    rt = FakeRuntime([], root=tmp_path)
    root = rt.create_sandbox('dev').workspace_dir
    (root / 'page').write_text('old')
    initial = workspace_digest(rt, 'dev')
    (root / '.scratch').write_text('temp')
    assert initial and initial != workspace_digest(rt, 'dev')
    initial = workspace_digest(rt, 'dev')
    (root / 'page').write_text('new')
    assert initial != workspace_digest(rt, 'dev')


def test_stale_page_is_not_executed_but_new_range_is():
    reads = [call('read_file', {'path': 'f', 'start_line': line}) for line in (1, 20, 1, 20, 1, 0, 40)]
    rt = FakeRuntime(reads + [say('ok')], results={'read_file': lambda a: ok(str(a['start_line']))})
    result = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'review')
    assert result.ok and [args['start_line'] for _, args, _ in rt.tool_calls] == [1, 20, 1, 20, 1, 40]
    assert any('[no_progress]' in str(m.get('content')) for m in result.new_messages)


def test_owner_routes_unfinished_question_once_without_inventing_approval():
    budget = GoalBudget(GoalPolicy(max_model_calls=6, reserve_calls=1), 'lead')
    rt = FakeRuntime([say('Do you agree?'), call('ask_human', {'question': 'Which angle?'}), say('Done')])
    agent = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget)
    result = agent.run('g', 'prepare a report')
    assert result.waiting_for_human and result.suspension.request.kind == 'question'
    assert agent.resume(result.suspension, answer='Economic').output == 'Done'
    assert budget.remaining() == 3
    rt = FakeRuntime([say('More?'), say('More?')])
    agent = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget)
    assert agent.run('g', 'ask a question').steps == 2


def test_invalid_large_write_is_never_executed_and_prompts_small_patch():
    rt = FakeRuntime([call('write_file', 'x' * 5000), say('unable')])
    Agent(AgentSpec('dev', 'p', context_chars=16000), rt).run('g', 'update')
    assert not rt.tool_calls
    assert 'ONE short unique anchor' in rt.chat_calls[-1]['messages'][-1]['content']


@pytest.mark.parametrize('start_line', [-1, None])
def test_stale_read_rejections_stop_across_pages_and_directory_listings(start_line):
    for listing in (False, True):
        replies = [call('read_file', {'path': p}) for p in 'ababa']
        for p in 'bab':
            if listing:
                replies.append(call('list_dir'))
            replies.append(call('read_file', {'path': './' + p, 'start_line': start_line}))
        rt = FakeRuntime(replies, tools=('read_file', 'list_dir'))
        result = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'inspect')
        assert result.stop_reason == 'stuck'
        assert sum(name == 'read_file' for name, _, _ in rt.tool_calls) == 5


def test_new_page_clears_scan_warning():
    rt = FakeRuntime([call('read_file', {'path': p}) for p in 'ababac'] + [say('ok')])
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'inspect').ok
    assert 'read_file' in [s['function']['name'] for s in rt.chat_calls[-1]['tools']]
    assert rt.chat_calls[-1]['messages'][-1]['role'] == 'tool'


def test_owner_needs_room_for_question_and_answer():
    for closing in (0, 4):
        budget = GoalBudget(GoalPolicy(max_model_calls=2, reserve_calls=0), 'lead')
        rt = FakeRuntime([say('Which option?')])
        agent = Agent(AgentSpec('lead', 'p', finalize_steps=closing), rt, budget_provider=lambda _: budget)
        assert agent.run('g', 'choose').output == 'Which option?'
        assert len(rt.chat_calls) == 1


def test_budget_last_empty_reply_without_closing_uses_supplement():
    budget = GoalBudget(GoalPolicy(max_model_calls=1, reserve_calls=0, final_response_calls=1), 'lead')
    rt = FakeRuntime([say(''), say('recovered')])
    agent = Agent(AgentSpec('lead', 'p', final_response_retries=1), rt, budget_provider=lambda _: budget)
    assert agent.run('g', 'deliver').supplementary_final
    assert budget.final_calls == 1


def test_batch_reads_share_space_and_history_does_not_replay_huge_outputs():
    for size in (2000, 3500):
        batch = call('read_file', {'path': 'a'}, 'a')
        batch.tool_calls += call('read_file', {'path': 'b'}, 'b').tool_calls
        rt = FakeRuntime([batch, say('ok')], results={'read_file': ok('x' * size)})
        agent = Agent(AgentSpec('a', 'p', context_chars=10000, tool_result_chars=300), rt)
        assert agent.run('g', 'read').ok
        outputs = [m['content'] for m in rt.chat_calls[-1]['messages'] if m['role'] == 'tool']
        assert outputs.count('x' * size) == (2 if size == 2000 else 1)
    history = [{'role': 'assistant', 'tool_calls': [{'id': 'a', 'function': {'name': 'read_file'}}]},
               {'role': 'tool', 'tool_call_id': 'a', 'content': 'Z' * 25000}]
    rt = FakeRuntime([say('ok')])
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'resume', history).ok
    assert 'Z' * 2000 not in str(rt.chat_calls[0]['messages'])
    assert len(history[-1]['content']) == 25000


def test_completed_handoff_with_optional_followup_does_not_pause():
    for tool in ('run_python', 'delegate'):
        budget = GoalBudget(GoalPolicy(), 'lead')
        rt = FakeRuntime([call(tool), say('已保存 r.md。需要我再补充图表吗？')], tools=(tool,))
        agent = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget)
        assert agent.run('g', 'deliver').ok
        assert len(rt.chat_calls) == 2


def test_rejected_continuation_has_no_chat_or_trace_side_effects():
    traces = []
    rt = FakeRuntime([call('read_file', {'path': 'a'})], tools=ALL_TOOLS)
    team = Team(rt, goal_policy=GoalPolicy(max_model_calls=1, reserve_calls=0), on_trace=traces.append)
    assert not team.group_message('inspect').ok
    before = list(team.group), list(traces)
    with pytest.raises(ValueError, match='没有剩余'):
        team.group_message('继续')
    assert (team.group, traces) == before


def test_worker_supplement_allows_a_distinct_repair_within_shared_budget():
    rt = FakeRuntime([], tools=ALL_TOOLS, scripts={
        'pm': [call('delegate', {'agent': 'dev-1', 'task': task}) for task in ('edit', 'repair', 'again')]
              + [say('done')],
        'dev-1': [say(''), say('partial'), say('fixed')],
    })
    team = Team(rt, goal_policy=GoalPolicy(max_model_calls=10, reserve_calls=1, max_dispatches_per_agent=1),
                spec_overrides={'final_response_retries': 1})
    team.members['dev-1'].agent.spec.max_steps = 1
    result = team.assign('edit')
    assert result.ok and len(rt.chat_calls) == 7
    replies = [m['content'] for m in result.new_messages if m['role'] == 'tool']
    assert 'supplementary summary' in replies[0]
    assert 'fixed' in replies[1] and 'dispatch limit' in replies[2]


def test_recovery_supplement_does_not_skip_remaining_integration():
    rt = FakeRuntime([call('read_file', {'path': 'a'}), call('read_file', {'path': 'b'}),
                      say(''), say('partial'), say('integrated')], tools=ALL_TOOLS)
    team = Team(rt, goal_policy=GoalPolicy(max_model_calls=1, reserve_calls=0, recovery_rounds=2,
                                          recovery_calls=2, final_response_calls=1),
                spec_overrides={'final_response_retries': 1})
    result = team.assign('integrate')
    assert result.ok and len(result.attempts) == 3
    assert result.attempts[1]['supplementary_final'] and result.output.startswith('integrated')


def test_script_inspection_can_still_require_clarification():
    budget = GoalBudget(GoalPolicy(max_model_calls=4, reserve_calls=0), 'lead')
    rt = FakeRuntime([call('run_python'), say('找到两份数据。用哪一份？'),
                      call('ask_human', {'question': '用哪一份？'}), say('done')], tools=('run_python',))
    agent = Agent(AgentSpec('lead', 'p', finalize_steps=4), rt, budget_provider=lambda _: budget)
    result = agent.run('g', 'inspect')
    assert result.waiting_for_human
    assert agent.resume(result.suspension, answer='A').ok


def test_previous_evidence_page_is_compact_and_points_to_original_source():
    rt = FakeRuntime([], results={'read_file': ok('a' * 4000 + 'b' * 4000 + 'end')})
    def respond(messages, tools=None, **kwargs):
        text = messages[-1]['content']
        if messages[-1]['role'] == 'user':
            return call('read_file', {'path': 'big'})
        if 'Full tool evidence:' in text:
            rt.source = text.split('Full tool evidence: ')[1].split(';')[0]
            return call('read_evidence', {'id': rt.source})
        if text.startswith('a'):
            return call('read_evidence', {'id': rt.source, 'offset': 4000})
        assert 'b' * 4000 in text and 'a' * 4000 not in str(messages)
        assert f'id={rt.source} offset=0' in str(messages)
        return say('done')
    rt.chat = respond
    assert Agent(AgentSpec('a', 'p', context_chars=8000, tool_result_chars=300), rt).run('g', 'read').ok


def test_continuation_queue_timeout_preserves_usage_and_recovery_allowance():
    traces = []
    rt = FakeRuntime([RuntimeError('offline'), say('done')], tools=ALL_TOOLS)
    team = Team(rt, queue_timeout_s=0, goal_policy=GoalPolicy(recovery_rounds=1), on_trace=traces.append)
    previous = team.group_message('inspect')
    team._busy.add(team.lead)
    timeout = team.group_message('继续')
    assert timeout.stop_reason == 'queue_timeout' and timeout.steps == previous.steps == 1
    assert [t for t in traces if t['event'] == 'task_finish'][-1]['continuation']
    team._busy.clear()
    assert team.group_message('继续').ok


# --- Bug 2: truncated parallel reads, per-turn no_progress, read_evidence root indexing ---


def test_truncated_parallel_read_is_allowed_and_prioritized_next_turn():
    # Batch 1 reads a (3500) + b (3500) with page_chars=5000: b fits intact, a is truncated.
    # Next turn re-reads a (even alongside b): a is allowed (not no_progress) and prioritized intact.
    a_text, b_text = 'A' * 3500, 'B' * 3500
    rt = FakeRuntime(
        [
            _batch(('read_file', {'path': 'a'}), ('read_file', {'path': 'b'})),
            _batch(('read_file', {'path': 'a'}), ('read_file', {'path': 'b'})),
            say('done'),
        ],
        results={'read_file': lambda args: ok(a_text if args['path'] == 'a' else b_text)},
    )
    res = Agent(AgentSpec('dev', 'p', context_chars=10000, tool_result_chars=300), rt).run('g', 'read both')
    assert res.ok
    turn1_tools = [m['content'] for m in rt.chat_calls[1]['messages'] if m['role'] == 'tool']
    assert b_text in turn1_tools and a_text not in turn1_tools
    turn2_tools = [m['content'] for m in rt.chat_calls[2]['messages'] if m['role'] == 'tool']
    assert a_text in turn2_tools
    assert not any('[no_progress]' in m['content'] for m in rt.chat_calls[2]['messages'] if m['role'] == 'tool')


def test_oversized_single_page_cannot_be_reread_forever():
    # A single read_file larger than page_chars (5000) cannot fit intact; repeating it must stop as stuck.
    rt = FakeRuntime(
        [call('read_file', {'path': 'huge'}) for _ in range(10)],
        results={'read_file': ok('X' * 7000)},
    )
    res = Agent(AgentSpec('dev', 'p', context_chars=10000, tool_result_chars=300), rt).run('g', 'read')
    assert res.stop_reason == 'stuck' and res.error_fingerprint == 'read:no_progress'


def test_truncated_scan_survives_question_and_occasional_new_ranges():
    # Only one page fits. In particular 'a' stays abbreviated on the first retry.
    batch = _batch(*(('read_file', {'path': p}) for p in 'abc'))
    rt = FakeRuntime([batch, batch, call('ask_human', {'question': 'Which part?'})]
                     + [batch, call('read_file', {'path': 'a', 'start_line': 40}), batch,
                        call('read_file', {'path': 'a', 'start_line': 80})] + [batch] * 5,
                     results={'read_file': lambda a: ok(a['path'] * 3500)})
    agent = Agent(AgentSpec('lead', 'p', context_chars=10000, tool_result_chars=300), rt)
    pause = agent.run('g', 'review')
    first, retry = pause.suspension.state.outcomes[::3]
    assert not first.repeat_eligible and retry.repeat_eligible and not retry.seen_full
    assert len(rt.tool_calls) == 6
    result = agent.resume(pause.suspension, answer='All three')
    assert result.stop_reason == 'stuck' and result.error_fingerprint == 'read:no_progress'
    assert [args['start_line'] for _, args, _ in rt.tool_calls if 'start_line' in args] == [40, 80]


def test_same_turn_truncation_is_not_a_retry():
    rt = FakeRuntime([_batch(('read_file', {'path': 'a'}), ('read_file', {'path': 'a'}),
                             ('ask_human', {'question': 'Which part?'}))])
    res = Agent(AgentSpec('a', 'p', context_chars=10000), rt).run('g', 'review')
    assert not any(o.retried_truncated for o in res.suspension.state.outcomes)


def test_intact_pages_repeated_in_crowded_batches_still_count():
    a, b = ('read_file', {'path': 'a'}), ('read_file', {'path': 'b'})
    rt = FakeRuntime([call(*a), call(*b), _batch(a, b), _batch(b, a),
                      call('ask_human', {'question': 'Which page?'})],
                     results={'read_file': lambda args: ok(args['path'] * 3500)})
    agent = Agent(AgentSpec('a', 'p', context_chars=10000, tool_result_chars=300), rt)
    state = agent.run('g', 'review').suspension.state
    assert all(o.seen_full for o in state.outcomes[:2])
    assert not state.outcomes[2].seen_full and not state.outcomes[4].seen_full
    assert repeated_reads(state.outcomes, 3) and state.stall_notices == 1


def test_script_turns_do_not_keep_injecting_scan_notices():
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    rt = FakeRuntime(seed + [call('run_python'), call('run_python'),
                             call('ask_human', {'question': 'Which file?'})],
                     tools=('read_file', 'run_python'))
    state = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'edit').suspension.state
    assert repeated_reads(state.outcomes, 3) and state.stall_notices == 1
    assert [c['messages'][-1]['role'] for c in rt.chat_calls[5:]] == ['user', 'tool', 'tool']


def test_forced_final_at_local_step_cap_without_shared_budget():
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    rt = FakeRuntime(seed + [call('run_python'), say('Checked the files')], tools=('read_file', 'run_python'))
    spec = AgentSpec('a', 'p', context_chars=16000, max_steps=7, finalize_steps=1)
    result = Agent(spec, rt).run('g', 'review')
    assert result.ok and result.forced_final and rt.chat_calls[-1]['tools'] is None


def test_scan_cap_accumulates_across_new_pages_and_ask_human():
    # Three pairs of repeats separated by fresh pages, never three consecutive repeats.
    reads = [call('read_file', {'path': p}) for p in 'ababcabdab']
    rt = FakeRuntime(reads + [call('ask_human', {'question': 'Continue?'}),
                             call('read_file', {'path': 'a'}), say('done')])
    agent = Agent(AgentSpec('lead', 'p', context_chars=16000), rt)
    pause = agent.run('g', 'inspect')
    assert pause.suspension.state.stall_notices == 1
    result = agent.resume(pause.suspension, answer='Yes')
    assert result.ok and len(rt.tool_calls) == len(reads)
    assert '[no_progress]' in result.new_messages[-2]['content']


@pytest.mark.parametrize('changed', [False, True])
def test_script_permits_one_fresh_read_and_compares_its_content(changed):
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    pages = iter(['old'] * 5 + ['new' if changed else 'old', 'new'])
    rt = FakeRuntime(seed + [call('run_python'), call('read_file', {'path': 'a'}),
                             call('read_file', {'path': 'a'}), say('done')],
                     tools=('read_file', 'run_python'), results={'read_file': lambda _: ok(next(pages))})
    result = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'review')
    assert result.ok
    assert sum(n == 'read_file' for n, _, _ in rt.tool_calls) == (7 if changed else 6)
    assert ('[no_progress]' in result.new_messages[-2]['content']) == (not changed)


def test_identical_reads_after_scripts_do_not_erase_stalled_turns():
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    cycle = [call('read_file', {'path': 'a'}), call('run_python'), call('read_file', {'path': 'a'})]
    rt = FakeRuntime(seed + cycle * 2 + [call('read_file', {'path': 'a'})], tools=('read_file', 'run_python'))
    result = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'review')
    assert result.stop_reason == 'stuck' and result.error_fingerprint == 'read:no_progress'
    assert sum(n == 'read_file' for n, _, _ in rt.tool_calls) == 7


PLAN = 'OK, I have the full picture from the evidence. Let me read the key missing parts via the evidence IDs.'


@pytest.mark.parametrize('text', [
    PLAN, 'Let me start by revising the article draft to fix the unverified claim.',
    "The script has different weights. Let me fix the script to use the proposal's actual weights.\n\n",
    "Next, I'll inspect the file.", 'Let me check if the tests pass.', 'Now I will run the tests.',
    '我先检查文件。', '接下来我会修改脚本。',
    '已定位问题。让我先运行测试。', 'I’ll start by writing the file.',
    '**Let me read the source.**', '> Let me check the files.', '- 我接下来会修改代码。',
    '* 我会先运行测试。', 'Status update.\n> **I will edit the file.**', 'Let me check:', '**我接下来会查看文件。**',
])
def test_action_intent_tail(text):
    assert _is_intent_only(text)


@pytest.mark.parametrize('text', [
    "Let me know if you'd like any of these addressed.", "I'll notify the team.", "I'll check again tomorrow.",
    "I'm happy to fix more issues.", "I'll run another test if you want.", 'Let me look. Everything passed.',
    'Files:', '我先检查了文件。测试通过。', 'Done. Anything else?',
    "I'll merge your branch once dev-2 finishes.", "I'll test your code after the reporter finishes.",
    "I'll update the doc once you confirm.", 'I will write a follow-up note once data arrives.',
    "I'll write it when the data arrives.", "I'll check later.", "I'll verify in a follow-up.",
    '我会先检查，等你确认后再修改。', '我先查看，待数据到齐后再决定。',
    'I have finished. Let me check: all 5 requirements met.', 'Let me verify：all tests passed.',
])
def test_normal_handoff_does_not_trigger_intent_retry(text):
    rt = FakeRuntime([say(text)])
    result = Agent(AgentSpec('a', 'p'), rt).run('g', 'report')
    assert result.ok and result.output == text and result.steps == 1


def test_one_intent_nudge_then_delivery_or_failure_with_raw_reply():
    rt = FakeRuntime([say(PLAN), call('write_file', {'path': 'a'}), say('Saved a')])
    result = Agent(AgentSpec('a', 'p'), rt).run('g', 'write')
    assert result.ok and result.steps == 3
    assert 'Execute the next action' in rt.chat_calls[1]['messages'][-1]['content']

    rt = FakeRuntime([say(PLAN), say('Let me fix the script.')])
    result = Agent(AgentSpec('a', 'p', final_response_retries=1), rt).run('g', 'write')
    assert not result.ok and result.stop_reason == 'empty_final' and result.steps == 2
    assert 'plan' in result.output and result.new_messages[-1]['content'] == 'Let me fix the script.'


@pytest.mark.parametrize('finalize_steps', [0, 1])
@pytest.mark.parametrize('local', [True, False])
def test_last_call_intent_is_not_a_delivery_or_supplement(finalize_steps, local):
    budget = GoalBudget(GoalPolicy(max_model_calls=5 if local else 2, reserve_calls=0,
                                   final_response_calls=1), 'lead')
    rt = FakeRuntime([say(PLAN), say(PLAN)])
    spec = AgentSpec('lead', 'p', max_steps=2 if local else 5, finalize_steps=finalize_steps,
                     final_response_retries=1)
    result = Agent(spec, rt, budget_provider=lambda _: budget).run('g', 'write')
    assert not result.ok and result.stop_reason == ('max_steps' if local else 'goal_budget')
    assert result.steps == 2 and budget.final_calls == 0
    assert 'Report the actual delivery' in rt.chat_calls[1]['messages'][-1]['content']
    assert 'Execution control: {' in rt.chat_calls[1]['messages'][-1]['content']
    assert (rt.chat_calls[1]['tools'] is None) == bool(finalize_steps)


def test_supplementary_intent_cannot_be_a_handoff():
    rt = FakeRuntime([say(''), say(PLAN)])
    spec = AgentSpec('a', 'p', max_steps=1, finalize_steps=1, final_response_retries=1)
    result = Agent(spec, rt).run('g', 'deliver')
    assert not result.ok and result.stop_reason == 'empty_final'
    assert not result.supplementary_final and not result.forced_final and result.steps == 2


@pytest.mark.parametrize('text', [
    "My instinct is a broad category. But I'd like your sign-off before I brief the team.",
    'Awaiting your go-ahead.', 'Please confirm the audience before drafting.',
    'It is your call before I start.', 'Which dataset? I recommend the second.',
    '1. Which angle?\n2. How long?\n\nI recommend 1200 words.',
    '等您拍板。', '请确认选题。', '请您确认是否继续。', '确认后再起草。', '批准后再开始。',
])
def test_editorial_questions_redirect_once(text):
    budget = GoalBudget(GoalPolicy(), 'lead')
    rt = FakeRuntime([say(text), call('ask_human', {'question': 'Which scope?'}), say('Delivered')])
    agent = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget)
    pause = agent.run('g', 'investigate')
    assert pause.waiting_for_human and pause.steps == 2
    assert agent.resume(pause.suspension, answer='Broad').ok


@pytest.mark.parametrize('text', [
    'Use GET /api/bookings?date=2026-12-01 and GET /calendar?day=1.',
    "Let me know if you'd like any of these addressed.", 'The board must approve the proposal.',
    'Here is the checklist before I proceed.', 'The reviewer asked “Which date?”\n\nUse today.',
])
def test_handoffs_without_pending_decision(text):
    assert not _needs_human_redirect(text, [])


def test_receipt_acknowledgement_after_delegation_and_merge_is_a_handoff():
    text = '已交付报告，请确认查收。'
    rt = FakeRuntime([call('delegate'), call('git_merge'), say(text)], tools=('delegate', 'git_merge'))
    budget = GoalBudget(GoalPolicy(), 'lead')
    result = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget).run('g', 'deliver')
    assert result.ok and result.output == text and result.steps == 3


@pytest.mark.parametrize('tool, text', [
    ('git_merge', 'Merged. Anything else?'), ('run_python', 'Saved. If you need any changes, tell me?'),
    ('delegate', "Delivered. Let me know if you'd like changes?"), ('git_publish', 'Please confirm receipt.'),
])
def test_work_and_publish_gates(tool, text):
    rt = FakeRuntime([call(tool), say(text)], tools=(tool,))
    budget = GoalBudget(GoalPolicy(), 'lead')
    result = Agent(AgentSpec('lead', 'p'), rt, budget_provider=lambda _: budget).run('g', 'deliver')
    assert result.ok and result.steps == 2


def test_parallel_and_split_read_rejections_do_not_prematurely_stuck():
    # Seed repeated_reads=True (a, b, a, b, a), then:
    # (1) 3 new ok reads + 3 rejected reads in one batch -> must NOT stuck
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    mixed_batch = _batch(
        ('read_file', {'path': 'c'}), ('read_file', {'path': 'd'}), ('read_file', {'path': 'e'}),
        ('read_file', {'path': 'a'}), ('read_file', {'path': 'b'}), ('read_file', {'path': 'a'}),
    )
    rt = FakeRuntime(seed + [mixed_batch, say('digested')],
                     results={'read_file': lambda args: ok(f"content:{args['path']}")})
    res = Agent(AgentSpec('a', 'p', context_chars=16000), rt).run('g', 'inspect')
    assert res.ok and res.output == 'digested'

    # (2) 3 identical rejected reads in one batch -> 1 stalled turn (<3), must NOT stuck
    same_3 = _batch(('read_file', {'path': 'a'}), ('read_file', {'path': 'a'}), ('read_file', {'path': 'a'}))
    rt2 = FakeRuntime(seed + [same_3, say('ok')],
                      results={'read_file': lambda args: ok(f"content:{args['path']}")})
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt2).run('g', 'inspect').ok

    # (3) Cross-turn 1 + 2 rejections -> 2 stalled turns (<3), must NOT stuck
    one_rej = call('read_file', {'path': 'a'})
    two_rej = _batch(('read_file', {'path': 'b'}), ('read_file', {'path': 'a'}))
    rt3 = FakeRuntime(seed + [one_rej, two_rej, say('ok')],
                      results={'read_file': lambda args: ok(f"content:{args['path']}")})
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt3).run('g', 'inspect').ok


def test_read_no_progress_turns_cannot_be_bypassed_and_progress_clears():
    # Interleaving list_dir, research_budget, invalid_args, empty reads, or stale pages must NOT reset
    # the 3-turn no_progress counter.
    seed = [call('read_file', {'path': p}) for p in 'ababa']
    budget = GoalBudget(GoalPolicy(max_web_calls=0, web_calls_per_agent=0), 'a')
    replies = seed + [
        _batch(('read_file', {'path': 'a'}), ('list_dir', {})),                          # stalled turn 1
        _batch(('web_fetch', {'url': 'https://x.test'}), ('read_file', {'path': 'b'})),  # stalled turn 2 (research_budget neutral)
        _batch(('read_evidence', {'id': 'missing'}), ('read_file', {'path': 'a'})),      # stalled turn 3 (invalid_args neutral)
    ]
    rt = FakeRuntime(replies, tools=('read_file', 'list_dir', 'web_fetch'),
                     results={'read_file': lambda args: ok(f"body:{args['path']}")})
    res = Agent(AgentSpec('a', 'p', context_chars=16000), rt, budget_provider=lambda _: budget).run('g', 'inspect')
    assert res.stop_reason == 'stuck' and res.error_fingerprint == 'read:no_progress'

    # Empty read must NOT clear repeated_reads or no_progress streak.
    replies_empty = seed + [
        call('read_file', {'path': 'a'}),          # stalled turn 1
        call('read_file', {'path': 'empty'}),      # empty ok read -> neutral
        call('read_file', {'path': 'b'}),          # stalled turn 2
        call('read_file', {'path': 'a'}),          # stalled turn 3 -> stuck
    ]
    rt_empty = FakeRuntime(replies_empty, tools=('read_file',),
                           results={'read_file': lambda args: ok('' if args['path'] == 'empty' else f"body:{args['path']}")})
    res_empty = Agent(AgentSpec('a', 'p', context_chars=16000), rt_empty).run('g', 'inspect')
    assert res_empty.stop_reason == 'stuck' and res_empty.error_fingerprint == 'read:no_progress'

    # Genuine new page OR write clears the streak so 2 prior stalled turns + new page + 2 stalled turns does NOT stuck.
    replies_clear_read = seed + [
        call('read_file', {'path': 'a'}),   # stalled 1
        call('read_file', {'path': 'b'}),   # stalled 2
        call('read_file', {'path': 'new'}), # clears!
        say('done'),
    ]
    rt_cr = FakeRuntime(replies_clear_read, tools=('read_file', 'write_file'),
                        results={'read_file': lambda args: ok(f"body:{args['path']}")})
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt_cr).run('g', 'inspect').ok

    replies_clear_write = seed + [
        call('read_file', {'path': 'a'}),
        call('read_file', {'path': 'b'}),
        call('write_file', {'path': 'out.txt', 'content': 'v1'}),
        say('done'),
    ]
    rt_cw = FakeRuntime(replies_clear_write, tools=('read_file', 'write_file'),
                        results={'read_file': lambda args: ok(f"body:{args['path']}")})
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt_cw).run('g', 'inspect').ok


def test_read_evidence_no_recursive_ids_and_index_filters_errors():
    # web_search succeeds (large), web_fetch fails (ok=False); consecutive read_evidence calls must not
    # register new evidence IDs and index must only contain ok non-read_evidence entries with detail.
    long_doc = 'P1:' + ('a' * 3997) + 'P2:' + ('b' * 3997) + 'END'
    rt = FakeRuntime([], tools=('web_search', 'web_fetch', 'write_file'),
                     results={'web_search': ok(long_doc), 'web_fetch': fail('network_error', '404')})
    seen_state = {'step': 0}

    def respond(messages, tools=None, **kwargs):
        seen_state['step'] += 1
        step = seen_state['step']
        if step == 1:
            return _batch(('web_search', {'query': 'ai detector reliability study'}),
                          ('web_fetch', {'url': 'https://broken.example/404'}))
        if step == 2:
            # Extract original web_search evidence ID from compacted tool message
            tool_msgs = [m['content'] for m in messages if m['role'] == 'tool']
            eid = tool_msgs[0].split('Full tool evidence: ')[1].split(';')[0]
            seen_state['root_id'] = eid
            return call('read_evidence', {'id': eid, 'offset': 0})
        if step == 3:
            # Page 2 using original root_id
            return call('read_evidence', {'id': seen_state['root_id'], 'offset': 4000})
        if step == 4:
            # Confirm previous read_evidence compacted marker points to root_id+offset=0
            all_text = str(messages)
            assert f"id={seen_state['root_id']} offset=0" in all_text
            # Check Execution-state index has no read_evidence and no ok=False web_fetch
            notes = [m['content'] for m in messages if 'Recent evidence:' in str(m.get('content', ''))]
            assert notes, f'Expected Execution-state index note when earlier turns omitted: {messages}'
            idx_json, _ = json.JSONDecoder().raw_decode(notes[0].split('Recent evidence: ', 1)[1])
            assert all(item['tool'] != 'read_evidence' for item in idx_json)
            assert all(item['tool'] != 'web_fetch' for item in idx_json)
            assert any(item['id'] == seen_state['root_id'] and 'ai detector' in item.get('detail', '')
                       for item in idx_json)
            # Trying to read a derived message-index ID from the first read_evidence must fail as unknown
            attempt, root_idx = seen_state['root_id'].split(':')
            derived_id = f'{attempt}:{int(root_idx) + 3}'
            return call('read_evidence', {'id': derived_id, 'offset': 0})
        assert 'Unknown evidence ID' in messages[-1]['content']
        return say('done')

    rt.chat = respond
    # Pass an older history turn so compaction triggers the Execution-state index note on step 4.
    old_history = [{'role': 'user', 'content': 'old ' + 'Q' * 2500}, {'role': 'assistant', 'content': 'old reply'}]
    res = Agent(AgentSpec('a', 'p', context_chars=8000, tool_result_chars=300), rt).run('g', 'research', old_history)
    assert res.ok


# --- Bug 1: large write argument compaction, written list, budget accounting, overwrite guard ---


def test_large_write_args_compacted_as_valid_json_with_written_list_and_budget():
    big_a = 'def server():\n' + ('x = 1\n' * 2500) + '# END_A'
    big_b = '<html>\n' + ('<div>hello</div>\n' * 1000) + '</html>'
    big_py = 'print(1)\n' + ('y = 2\n' * 1500)
    rt = FakeRuntime(
        [
            call('write_file', {'path': 'server.py', 'content': big_a}),
            call('write_file', {'path': 'index.html', 'content': big_b}),
            call('run_python', {'code': big_py}),
            say('delivered'),
        ],
        tools=('write_file', 'update_file', 'run_python'),
    )
    spec = AgentSpec('dev', 'sys prompt', context_chars=16000, tool_result_chars=400, finalize_steps=4)
    res = Agent(spec, rt).run('g', 'build app')
    assert res.ok

    # On step 3 (after writing server.py and index.html), all tool_call arguments sent to model must be
    # valid JSON, total message_size stays within context_chars, and server.py remains visible!
    req3 = rt.chat_calls[2]['messages']
    assert sum(map(message_size, req3)) <= spec.context_chars
    assert req3[0] == rt.chat_calls[0]['messages'][0]
    assert req3[-1]['role'] == 'user'
    assert 'server.py' in req3[-1]['content'] and 'index.html' in req3[-1]['content']
    assistant_calls = [tc for m in req3 if m['role'] == 'assistant' for tc in m.get('tool_calls', [])]
    assert len(assistant_calls) == 2  # both turns survived instead of evicting server.py!
    for tc in assistant_calls:
        parsed = json.loads(tc['function']['arguments'])
        assert isinstance(parsed, dict) and 'path' in parsed
        assert 'Excerpt only' in parsed['content']

    # No false "Earlier turns were omitted" when nothing was dropped!
    assert not any('Earlier turns were omitted' in str(m.get('content', '')) for m in req3)

    # Raw state.messages (returned in new_messages) must preserve the original uncompacted content.
    raw_args = [json.loads(tc['function']['arguments'])
                for m in res.new_messages if m['role'] == 'assistant'
                for tc in m.get('tool_calls', [])]
    assert raw_args[0]['content'] == big_a
    assert raw_args[1]['content'] == big_b
    assert raw_args[2]['code'] == big_py


def test_full_file_overwrite_guard_stops_alternating_writes_and_resets_after_check():
    # Alternating A/B writes with different content + ./a.py normalization -> 2nd warns, 3rd rejects,
    # 3 rejected turns -> write:no_progress stuck. list_dir does not clear counts.
    rt = FakeRuntime(
        [
            call('write_file', {'path': 'a.py', 'content': 'v1'}),
            call('write_file', {'path': 'b.py', 'content': 'v1'}),
            call('list_dir', {}),
            call('write_file', {'path': './a.py', 'content': 'v2'}),   # 2nd on a.py -> ok + Notice
            call('write_file', {'path': 'b.py', 'content': 'v2'}),     # 2nd on b.py -> ok + Notice
            call('write_file', {'path': 'a.py', 'content': 'v3'}),     # rejected turn 1
            call('write_file', {'path': 'b.py', 'content': 'v3'}),     # rejected turn 2
            call('write_file', {'path': './a.py', 'content': 'v4'}),   # rejected turn 3 -> stuck
        ],
        tools=('write_file', 'update_file', 'list_dir', 'run_python'),
    )
    res = Agent(AgentSpec('dev', 'p', context_chars=16000), rt).run('g', 'build')
    assert res.stop_reason == 'stuck' and res.error_fingerprint == 'write:no_progress'
    executed_writes = [args['path'] for name, args, _ in rt.tool_calls if name == 'write_file']
    assert executed_writes == ['a.py', 'b.py', './a.py', 'b.py']
    tool_outputs = [m['content'] for m in res.new_messages if m['role'] == 'tool']
    assert any('written in full twice' in t for t in tool_outputs)
    assert sum('[no_progress]' in t for t in tool_outputs) == 3

    # update_file, new paths, and run_python check reset the guard.
    rt_ok = FakeRuntime(
        [
            call('write_file', {'path': 'a.py', 'content': 'v1'}),
            call('write_file', {'path': './a.py', 'content': 'v2'}),
            call('update_file', {'path': 'a.py', 'old': 'v2', 'new': 'v2b'}),
            call('write_file', {'path': 'c.py', 'content': 'new file'}),
            call('run_python', {'code': 'print("checked")'}),
            call('write_file', {'path': 'a.py', 'content': 'v3'}),  # allowed after run_python!
            say('done'),
        ],
        tools=('write_file', 'update_file', 'run_python'),
    )
    res_ok = Agent(AgentSpec('dev', 'p', context_chars=16000), rt_ok).run('g', 'build')
    assert res_ok.ok
    assert [args['path'] for name, args, _ in rt_ok.tool_calls if name == 'write_file'] == ['a.py', './a.py', 'c.py', 'a.py']


# --- Bug 3: bounded stuck recovery, history trimming, non-recoverable & subtask exclusions ---


def _stuck_read_script():
    return [call('read_file', {'path': p}) for p in 'ababa'] + [
        call('read_file', {'path': 'a'}),
        call('read_file', {'path': 'b'}),
        call('read_file', {'path': 'a'}),
    ]


def test_goal_recovers_from_read_stuck_without_checkpoint_and_trims_loop_history():
    # Segment 1: productive write + read_file stuck(read:no_progress) -> recovery skips _save checkpoint,
    # trims trailing read loop from history, keeps read_file tool available, and delivers!
    rt = FakeRuntime(
        [call('write_file', {'path': 'draft.md', 'content': 'hello'})]
        + _stuck_read_script()
        + [say('final integrated delivery')],
        tools=ALL_TOOLS,
        results={'read_file': lambda args: ok(f"page:{args['path']}")},
    )
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=30, reserve_calls=0, recovery_rounds=2, recovery_calls=10),
        spec_overrides={'context_chars': 16000},
    )
    res = team.assign('build report')
    assert res.ok and res.output.startswith('final integrated delivery')
    assert len(res.attempts) == 2
    assert res.attempts[0]['stop_reason'] == 'stuck'
    assert res.steps == 10  # 9 in segment 1 + 1 in recovery
    assert res.usage == {'prompt_tokens': 100, 'completion_tokens': 50}

    # No checkpoint git_submit before stuck recovery (only the final _hand_off git_submit after success).
    submits = [args.get('message', '') for name, args, _ in rt.tool_calls if name == 'git_submit']
    assert not any('checkpoint before bounded recovery' in m for m in submits)

    # Recovery prompt carries failure fingerprint, invalid old evidence notice, keeps read_file tool,
    # and trailing read loop was trimmed from history while preserving earlier write_file.
    rec_call = rt.chat_calls[-1]
    assert 'read_file' in [s['function']['name'] for s in rec_call['tools']]
    rec_prompt = rec_call['messages'][-1]['content']
    assert 'Failure fingerprint: read:no_progress' in rec_prompt
    assert 'old evidence IDs' in rec_prompt
    rec_history_tools = [tc['function']['name'] for m in rec_call['messages'][:-1]
                         if m['role'] == 'assistant' for tc in m.get('tool_calls', [])]
    assert 'write_file' in rec_history_tools
    assert 'read_file' not in rec_history_tools


def test_deadline_then_stuck_recovers_and_duplicate_stuck_fingerprint_stops():
    # (1) Segment 1 hits max_steps/deadline (budget), recovery 1 hits read:no_progress stuck,
    # recovery 2 succeeds -> 3 attempts total, 2 recovery rounds used.
    rt = FakeRuntime(
        [call('read_file', {'path': 'init'})]       # segment 1 exhausts max_model_calls=1 -> goal_budget
        + _stuck_read_script()                      # recovery 1 hits stuck(read:no_progress)
        + [say('delivered in round 2')],            # recovery 2 succeeds
        tools=ALL_TOOLS,
        results={'read_file': lambda args: ok(f"page:{args['path']}")},
    )
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=1, reserve_calls=0, recovery_rounds=2, recovery_calls=12),
        spec_overrides={'context_chars': 16000},
    )
    res = team.assign('finish work')
    assert res.ok and res.output.startswith('delivered in round 2')
    assert [a['stop_reason'] for a in res.attempts] == ['goal_budget', 'stuck', 'final_answer']

    # (2) Same stuck fingerprint twice must NOT spend a second recovery round!
    rt2 = FakeRuntime(
        _stuck_read_script() + _stuck_read_script() + [say('should never run')],
        tools=ALL_TOOLS,
        results={'read_file': lambda args: ok(f"page:{args['path']}")},
    )
    team2 = Team(
        rt2,
        goal_policy=GoalPolicy(max_model_calls=30, reserve_calls=0, recovery_rounds=2, recovery_calls=12),
        spec_overrides={'context_chars': 16000},
    )
    res2 = team2.assign('looping task')
    assert not res2.ok and res2.stop_reason == 'stuck'
    assert len(res2.attempts) == 2
    budget2 = next(iter(team2._budgets.values()))
    assert budget2.recoveries == 1  # second round was NOT spent!


def test_non_recoverable_stuck_and_subtask_stuck_do_not_auto_recover():
    # (1) Human-declined approval stuck (needs_approval x3) -> must NOT recover
    rt_app = FakeRuntime(
        [call('git_push', {'remote': 'origin'}) for _ in range(4)],
        tools=ALL_TOOLS,
    )
    team_app = Team(
        rt_app,
        goal_policy=GoalPolicy(max_model_calls=20, reserve_calls=0, recovery_rounds=2, recovery_calls=10),
    )
    res_app = team_app.assign('push')
    assert not res_app.ok and res_app.stop_reason == 'stuck'
    assert len(res_app.attempts) == 1
    assert next(iter(team_app._budgets.values())).recoveries == 0

    # (2) Generic runtime_error stuck -> must NOT recover
    rt_err = FakeRuntime(
        [call('run_python', {'code': '1/0'}) for _ in range(4)],
        tools=ALL_TOOLS,
        results={'run_python': fail('runtime_error', 'ZeroDivisionError')},
    )
    team_err = Team(
        rt_err,
        goal_policy=GoalPolicy(max_model_calls=20, reserve_calls=0, recovery_rounds=2, recovery_calls=10),
    )
    res_err = team_err.assign('run')
    assert not res_err.ok and res_err.stop_reason == 'stuck'
    assert len(res_err.attempts) == 1
    assert next(iter(team_err._budgets.values())).recoveries == 0

    # (3) Subtask read:no_progress stuck -> does NOT auto-recover, but its last successful edits are
    # saved (the rejected loop calls never ran) and the delegator is told to check before merging.
    rt_sub = FakeRuntime(
        [],
        tools=ALL_TOOLS,
        results={'read_file': lambda args: ok(f"page:{args['path']}")},
        scripts={
            'pm': [call('delegate', {'agent': 'dev-1', 'task': 'inspect'}), say('handled failure')],
            'dev-1': _stuck_read_script(),
        },
    )
    team_sub = Team(
        rt_sub,
        goal_policy=GoalPolicy(max_model_calls=30, reserve_calls=1, recovery_rounds=2, recovery_calls=10),
        spec_overrides={'context_chars': 16000},
    )
    res_sub = team_sub.assign('delegate inspect')
    assert res_sub.ok
    dev_submits = [tid for aid, tid, name, _ in rt_sub.tool_log if aid == 'dev-1' and name == 'git_submit']
    assert dev_submits
    assert all(b.recoveries == 0 for b in team_sub._budgets.values())
    pm_call = [c for c in rt_sub.chat_calls if c['agent_id'] == 'pm'][-1]
    handoff = [m['content'] for m in pm_call['messages'] if m.get('role') == 'tool'][-1]
    assert 'stopped before final delivery (stuck)' in handoff


def test_prior_goal_ask_human_is_not_essential_in_next_goal():
    # Goal 1 asks human; Goal 2 with tight context_chars should be able to evict Goal 1's ask_human block.
    rt = FakeRuntime(
        [
            call('ask_human', {'question': 'Q1 ' + 'X' * 1200}),
            say('goal 1 done'),
            call('read_file', {'path': 'a'}),
            say('goal 2 done'),
        ],
        tools=ALL_TOOLS,
        results={'read_file': ok('Y' * 2000)},
    )
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=20, reserve_calls=0),
        spec_overrides={'context_chars': 4000, 'tool_result_chars': 300},
    )
    assert team.assign('goal 1').ok
    assert team.assign('goal 2').ok
    last_msgs = rt.chat_calls[-1]['messages']
    assert 'Q1 ' + 'X' * 500 not in str(last_msgs)


def test_lazy_request_control_is_ephemeral_and_follows_complete_tool_batches():
    from evaluation.context_replay import pairing_errors

    traces = []
    rt = FakeRuntime([_batch(('write_file', {'path': 'a'}), ('read_file', {'path': 'b'})),
                      call('run_python', {'code': 'print(1)'}), say('done')], tools=ALL_TOOLS,
                     results={'read_file': ok('b' * 8000), 'run_python': ok('p' * 8000)})
    spec = AgentSpec('lead', 'instructions', context_mode='lazy', context_chars=80000,
                     max_steps=3, finalize_steps=2)
    budget = GoalBudget(GoalPolicy(), 'lead')
    result = Agent(spec, rt, budget_provider=lambda _: budget, on_trace=traces.append).run('t', 'task')
    requests = [e for e in traces if e['event'] == 'model_request']
    assert result.ok and len(requests) == 3
    for index, request in enumerate(requests):
        view = request['messages']
        assert view[0] == requests[0]['messages'][0] == request['raw_messages'][0]
        assert 'Execution control:' not in str(request['raw_messages'])
        assert view[-1]['role'] == 'user' and 'model_calls_left' in view[-1]['content']
        assert not pairing_errors(view) and view == rt.chat_calls[index]['messages']
        assert sum(map(message_size, view)) <= spec.context_chars
    assert 'CLOSING:' in requests[1]['messages'][-1]['content']
    assert 'Files already written' in requests[1]['messages'][-1]['content']
    assert 'FINAL RESPONSE ONLY' in requests[2]['messages'][-1]['content']
    assert not requests[2]['tools'] and 'p' * 8000 in str(requests[2]['messages'])


def test_lazy_evidence_page_limit_and_intact_flags():
    rt = FakeRuntime([], results={'web_fetch': ok('a' * 100000)}, tools=ALL_TOOLS)
    def chat(messages, tools=None, **kwargs):
        if messages[-1]['role'] == 'user':
            return call('web_fetch', {'url': 'x'})
        if 'offset=12000' in messages[-1]['content']:
            return call('ask_human', {'question': 'Next?'})
        eid = messages[-1]['content'].split('Full tool evidence: ')[1].split(';')[0]
        return call('read_evidence', {'id': eid})
    rt.chat = chat
    spec = AgentSpec('agent', 'prompt', context_mode='lazy', context_chars=80000)
    pause = Agent(spec, rt).run('t', 'read')
    page = pause.suspension.state.outcomes[-1]
    assert page.name == 'read_evidence' and page.seen_full
    assert 12000 < page.output_len < 12100


def test_lazy_profile_validation_and_explicit_override():
    from evaluation.config import validate_suite
    from evaluation.profiles import apply_profile

    suite = {'version': 1, 'scenarios': [{'id': 's', 'lead': 'a', 'members': [{'id': 'a', 'prompt': 'p'}],
                                          'tasks': [{'id': 't', 'prompt': 'task'}]}]}
    assert AgentSpec('a', 'p').context_mode == 'excerpt'
    for profile, mode, size in [('standard', 'lazy', 80000), ('classroom', 'excerpt', 16000)]:
        settings = validate_suite(apply_profile(suite, profile))['scenarios'][0]['spec_overrides']
        assert settings['context_mode'] == mode and settings['context_chars'] == size
    suite['scenarios'][0]['spec_overrides'] = {'context_mode': 'excerpt', 'context_chars': 4000}
    settings = apply_profile(suite)['scenarios'][0]['spec_overrides']
    assert settings['context_mode'] == 'excerpt' and settings['context_chars'] == 4000
    for invalid in [None, 0, [], 'wrong']:
        with pytest.raises(ValueError, match='context_mode'):
            AgentSpec('a', 'p', context_mode=invalid)
        suite['scenarios'][0]['spec_overrides']['context_mode'] = invalid
        with pytest.raises(ValueError, match='context_mode'):
            validate_suite(suite)


def test_lazy_parallel_write_arguments_fit_window_and_preserve_pairing():
    from evaluation.context_replay import pairing_errors

    batch = _batch(*(('write_file', {'path': str(i), 'content': 'x' * 19000}) for i in range(5)))
    rt = FakeRuntime([batch, say('done')], tools=ALL_TOOLS)
    spec = AgentSpec('a', 'p', context_chars=80000, context_mode='lazy')
    result = Agent(spec, rt).run('g', 'write')
    view = rt.chat_calls[-1]['messages']
    assert result.ok and sum(map(message_size, view)) <= 80000 and not pairing_errors(view)
    assert len(view[2]['tool_calls']) == 5
    assert 'Excerpt only' in str(view[2]) and 'x' * 19000 in str(result.new_messages)


def test_lazy_only_currently_intact_reads_count_toward_stalls():
    reads = [call('read_file', {'path': 'f'}) for _ in range(4)]
    rt = FakeRuntime(reads + [call('ask_human', {'question': 'which?'})],
                     results={'read_file': ok('x' * 4800)})
    spec = AgentSpec('a', 'p', context_chars=8000, context_mode='lazy', max_repeat_successes=2)
    result = Agent(spec, rt).run('g', 'inspect')
    assert [o.repeat_eligible for o in result.suspension.state.outcomes] == [False, False, False, True]
    assert 'repeated page scan' not in str(rt.chat_calls)


def test_classroom_closing_and_scan_notices_merge_without_changing_history():
    from evaluation.profiles import apply_profile

    settings = apply_profile({'scenarios': [{}]}, 'classroom')['scenarios'][0]['spec_overrides']
    spec = AgentSpec('a', 'p', max_steps=4, max_repeat_successes=1, **settings)
    rt = FakeRuntime([call('read_file', {'path': 'f'}), call('read_file', {'path': './f'}),
                      call('run_python', {'code': 'print(1)'}), say('done')], tools=ALL_TOOLS,
                     results={'read_file': ok('content')})
    result = Agent(spec, rt).run('g', 'inspect')
    assert result.ok
    for request in rt.chat_calls:
        messages = request['messages']
        assert not any(a['role'] == b['role'] == 'user' for a, b in zip(messages, messages[1:]))
    note = rt.chat_calls[2]['messages'][-1]['content']
    assert 'repeated page scan' in note and 'CLOSING:' in note
    assert 'FINAL RESPONSE ONLY' in rt.chat_calls[-1]['messages'][-1]['content']
    assert 'Execution control:' not in str(result.new_messages)
