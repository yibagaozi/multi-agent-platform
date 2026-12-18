import json
import logging
import pytest

from evaluation.config import _WARNED_LEGACY_KEYS, validate_suite
from evaluation.context_replay import pairing_errors
from evaluation.profiles import apply_profile
from orchestrator import Agent, AgentSpec, FINISH, Team
from orchestrator.agent import _needs_human_redirect
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.context import message_size
from orchestrator.contracts import LLMResponse
from orchestrator.delivery import workspace_digest
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, ok, say


def _batch(*specs):
    return LLMResponse(
        content="",
        tool_calls=[{"id": f"c{i}", "name": name, "args": args} for i, (name, args) in enumerate(specs, 1)],
        usage={"prompt_tokens": 10, "completion_tokens": 5},
    )


def _disk_write(rt, agent_id='pm'):
    def _write(args):
        p = rt.create_sandbox(agent_id).workspace_dir / args['path']
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(args['content'], encoding='utf-8')
        return ok(f"wrote {args['path']}")
    return _write


# --- Evidence pagination, lazy compaction, and large-write hygiene -----------------------


def test_retrieved_middle_is_visible_and_pagination_uses_original_id():
    rt = FakeRuntime([], results={'read_file': ok('a' * 2000 + 'NEEDLE' + 'z' * 7000)})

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
    assert Agent(AgentSpec('a', 'p', context_chars=8000), rt).run('g', 'inspect').ok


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


def test_owner_needs_room_for_question_and_answer():
    for closing in (0, 4):
        budget = GoalBudget(GoalPolicy(max_model_calls=2, reserve_calls=0), 'lead')
        rt = FakeRuntime([say('Which option?')])
        agent = Agent(AgentSpec('lead', 'p', finalize_steps=closing), rt, budget_provider=lambda _: budget)
        assert agent.run('g', 'choose').output == 'Which option?'
        assert len(rt.chat_calls) == 1


def test_batch_reads_share_space_and_history_does_not_replay_huge_outputs():
    batch = _batch(('read_file', {'path': 'a'}), ('read_file', {'path': 'b'}))
    rt = FakeRuntime([batch, say('ok')], results={'read_file': ok('x' * 2000)})
    assert Agent(AgentSpec('a', 'p', context_chars=10000), rt).run('g', 'read').ok
    outputs = [m['content'] for m in rt.chat_calls[-1]['messages'] if m['role'] == 'tool']
    assert outputs.count('x' * 2000) == 2

    # Oversized batch water-fills both replies to fit within context_chars without losing pairing.
    rt_big = FakeRuntime([batch, say('ok')], results={'read_file': ok('x' * 6000)})
    assert Agent(AgentSpec('a', 'p', context_chars=10000), rt_big).run('g', 'read').ok
    view = rt_big.chat_calls[-1]['messages']
    assert sum(map(message_size, view)) <= 10000 and not pairing_errors(view)
    assert all('Full tool evidence:' in m['content'] for m in view if m['role'] == 'tool')

    # Huge old history output is compacted/evicted without mutating caller's history.
    history = [{'role': 'assistant', 'tool_calls': [{'id': 'a', 'function': {'name': 'read_file'}}]},
               {'role': 'tool', 'tool_call_id': 'a', 'content': 'Z' * 25000}]
    rt_hist = FakeRuntime([say('ok')])
    assert Agent(AgentSpec('a', 'p', context_chars=16000), rt_hist).run('g', 'resume', history).ok
    assert 'Z' * 2000 not in str(rt_hist.chat_calls[0]['messages'])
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
    assert Agent(AgentSpec('a', 'p', context_chars=8000), rt).run('g', 'read').ok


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


# --- Human-question redirect rules -------------------------------------------------------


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


# --- Evidence index & large-write argument compaction ------------------------------------


def test_read_evidence_no_recursive_ids_and_index_filters_errors():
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
            tool_msgs = [m['content'] for m in messages if m['role'] == 'tool']
            eid = tool_msgs[0].split('Full tool evidence: ')[1].split(';')[0]
            seen_state['root_id'] = eid
            return call('read_evidence', {'id': eid, 'offset': 0})
        if step == 3:
            return call('read_evidence', {'id': seen_state['root_id'], 'offset': 4000})
        if step == 4:
            all_text = str(messages)
            assert f"id={seen_state['root_id']} offset=0" in all_text
            notes = [m['content'] for m in messages if 'Recent evidence:' in str(m.get('content', ''))]
            assert notes, f'Expected Execution-state index note when earlier turns omitted: {messages}'
            idx_json, _ = json.JSONDecoder().raw_decode(notes[0].split('Recent evidence: ', 1)[1])
            assert all(item['tool'] != 'read_evidence' for item in idx_json)
            assert all(item['tool'] != 'web_fetch' for item in idx_json)
            assert any(item['id'] == seen_state['root_id'] and 'ai detector' in item.get('detail', '')
                       for item in idx_json)
            assert seen_state['root_id'] == 'e1'
            return call('read_evidence', {'id': 'e3', 'offset': 0})
        assert 'Unknown evidence ID' in messages[-1]['content']
        return say('done')

    rt.chat = respond
    old_history = [{'role': 'user', 'content': 'old ' + 'Q' * 2500}, {'role': 'assistant', 'content': 'old reply'}]
    res = Agent(AgentSpec('a', 'p', context_chars=8000), rt).run('g', 'research', old_history)
    assert res.ok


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
    spec = AgentSpec('dev', 'sys prompt', context_chars=16000, finalize_steps=4)
    res = Agent(spec, rt).run('g', 'build app')
    assert res.ok

    req3 = rt.chat_calls[2]['messages']
    assert sum(map(message_size, req3)) <= spec.context_chars
    assert req3[0] == rt.chat_calls[0]['messages'][0]
    assert req3[-1]['role'] == 'user'
    assert 'server.py' in req3[-1]['content'] and 'index.html' in req3[-1]['content']
    assistant_calls = [tc for m in req3 if m['role'] == 'assistant' for tc in m.get('tool_calls', [])]
    assert len(assistant_calls) == 2
    for tc in assistant_calls:
        parsed = json.loads(tc['function']['arguments'])
        assert isinstance(parsed, dict) and 'path' in parsed
        assert 'Excerpt only' in parsed['content']
    assert not any('Earlier turns were omitted' in str(m.get('content', '')) for m in req3)

    raw_args = [json.loads(tc['function']['arguments'])
                for m in res.new_messages if m['role'] == 'assistant'
                for tc in m.get('tool_calls', [])]
    assert raw_args[0]['content'] == big_a
    assert raw_args[1]['content'] == big_b
    assert raw_args[2]['code'] == big_py


# --- Stage 5: gap-driven recovery & early stop on no new facts ---------------------------


def test_generic_stuck_triggers_gap_driven_recovery_and_skips_checkpoint(tmp_path):
    rt = FakeRuntime(
        [
            call('write_file', {'path': 'draft.md', 'content': 'hello'}),
            call('run_python', {'code': '1/0'}),
            call('run_python', {'code': '1/0'}),
            call('run_python', {'code': '1/0'}),
            say('fixed and delivered'),
        ],
        tools=ALL_TOOLS,
        root=tmp_path,
        results={'run_python': fail('runtime_error', 'ZeroDivisionError')},
    )
    rt._results['write_file'] = _disk_write(rt, 'pm')
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=30, reserve_calls=0, recovery_rounds=2, recovery_calls=10),
        spec_overrides={'context_chars': 16000, 'tools': list(ALL_TOOLS)},
    )
    res = team.assign('build report')
    assert res.ok and res.output.startswith('fixed and delivered')
    assert [a['stop_reason'] for a in res.attempts] == ['stuck', 'final_answer']

    # Stuck recovery skips checkpoint git_submit (only final git_submit after success runs).
    submits = [args.get('message', '') for name, args, _ in rt.tool_calls if name == 'git_submit']
    assert not any('checkpoint before bounded recovery' in m for m in submits)

    rec_prompt = rt.chat_calls[-1]['messages'][-1]['content']
    assert 'Concrete gaps to resolve:' in rec_prompt
    assert 'Repeated failing call (run_python:runtime_error:' in rec_prompt
    assert 'draft.md' in rec_prompt
    assert 'read:no_progress' not in rec_prompt and 'forced_final' not in rec_prompt


def test_recovery_stops_early_when_recovery_segment_produces_no_new_facts(tmp_path):
    # Segment 0 hits goal_budget -> enters recovery round 1 -> recovery round 1 only reads (no changed/deleted
    # files, no passing check, no merge) and hits max_steps -> stops early WITHOUT spending round 2!
    rt = FakeRuntime(
        [
            call('read_file', {'path': 'a'}),  # segment 0 exhausts max_model_calls=1
            call('read_file', {'path': 'a'}),  # recovery 1 (no new facts, exhausts recovery_calls=2)
            call('read_file', {'path': 'b'}),
            say('should never run'),
        ],
        tools=ALL_TOOLS,
        root=tmp_path,
    )
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=1, reserve_calls=0, recovery_rounds=2, recovery_calls=2),
    )
    res = team.assign('finish work')
    assert not res.ok and len(res.attempts) == 2
    assert next(iter(team._budgets.values())).recoveries == 1

    # Contrast: when recovery round 1 DOES change a file on disk, round 2 is allowed and completes!
    rt2 = FakeRuntime(
        [
            call('read_file', {'path': 'a'}),                                    # segment 0 -> goal_budget
            call('write_file', {'path': 'out.py', 'content': 'x = 1\n'}),        # recovery 1 changes workspace
            call('read_file', {'path': 'out.py'}),                               # recovery 1 hits max_steps
            say('completed in round 2'),                                         # recovery 2 succeeds!
        ],
        tools=ALL_TOOLS,
        root=tmp_path / 'progress',
    )
    rt2._results['write_file'] = _disk_write(rt2, 'pm')
    team2 = Team(
        rt2,
        goal_policy=GoalPolicy(max_model_calls=1, reserve_calls=0, recovery_rounds=2, recovery_calls=2),
    )
    res2 = team2.assign('finish work')
    assert res2.ok and len(res2.attempts) == 3
    assert next(iter(team2._budgets.values())).recoveries == 2


def test_duplicate_stuck_fingerprint_stops_even_after_write_and_subtask_stuck_never_auto_recovers(tmp_path):
    # Duplicate stuck fingerprint in recovery does not spend another recovery round.
    fail_loop = [call('run_python', {'code': '1/0'}) for _ in range(3)]
    rt = FakeRuntime(
        fail_loop + [call('write_file', {'path': 'a.txt', 'content': 'v1'})] + fail_loop + [say('never')],
        tools=ALL_TOOLS,
        root=tmp_path,
        results={'run_python': fail('runtime_error', 'ZeroDivisionError')},
    )
    rt._results['write_file'] = _disk_write(rt, 'pm')
    team = Team(rt, goal_policy=GoalPolicy(max_model_calls=20, reserve_calls=0, recovery_rounds=2, recovery_calls=10),
                spec_overrides={'tools': list(ALL_TOOLS)})
    res = team.assign('compute')
    assert not res.ok and res.stop_reason == 'stuck' and len(res.attempts) == 2
    assert next(iter(team._budgets.values())).recoveries == 1

    # Subtask generic stuck does NOT trigger goal recovery and does NOT save broken branch.
    rt_sub = FakeRuntime(
        [],
        tools=ALL_TOOLS,
        root=tmp_path / 'sub',
        results={'run_python': fail('runtime_error', 'ZeroDivisionError')},
        scripts={
            'pm': [call('delegate', {'agent': 'dev-1', 'task': 'compute'}), say('handled failure')],
            'dev-1': fail_loop,
        },
    )
    team_sub = Team(rt_sub, goal_policy=GoalPolicy(max_model_calls=20, reserve_calls=1, recovery_rounds=2))
    res_sub = team_sub.assign('delegate compute')
    assert res_sub.ok
    assert not [tid for aid, tid, name, _ in rt_sub.tool_log if aid == 'dev-1' and name == 'git_submit']
    assert all(b.recoveries == 0 for b in team_sub._budgets.values())


def test_recovery_prompt_lists_concrete_gaps_and_omits_legacy_notes(tmp_path):
    # Segment 0: delegate dev-1 (unmerged branch), failed update_file on app.py, failing run_tests,
    # and 3 rejected finish calls -> unverified_finish -> recovery prompt must list every concrete gap.
    bad_finish = call(FINISH, {
        'summary': 'done', 'artifacts': ['app.py'], 'checks': [], 'open_issues': ['still failing'],
    })
    scripts = {
        'pm': [
            call('delegate', {'agent': 'dev-1', 'task': 'draft helper'}),
            call('update_file', {'path': 'app.py', 'old': 'missing', 'new': 'fixed'}),
            call('run_tests', {'path': '.'}),
            bad_finish, bad_finish, bad_finish,
            call('git_merge', {'branch': 'dev-1'}),
            call('write_file', {'path': 'app.py', 'content': 'def ok(): return 1\n'}),
            call('finish', {'summary': 'Fixed', 'artifacts': ['app.py'], 'checks': [], 'open_issues': ['tests rerun pending']}),
        ],
        'dev-1': [
            call('write_file', {'path': 'helper.py', 'content': 'x = 1\n'}),
            call('finish', {'summary': 'helper ready', 'artifacts': ['helper.py'], 'checks': [], 'open_issues': []}),
        ],
    }
    rt = FakeRuntime(
        [], tools=ALL_TOOLS, scripts=scripts, root=tmp_path,
        results={
            'update_file': fail('invalid_args', 'anchor not found'),
            'run_tests': fail('runtime_error', 'AssertionError: expected 2'),
        },
    )
    rt._results['write_file'] = _disk_write(rt, 'pm')
    (rt.create_sandbox('pm').workspace_dir / 'app.py').write_text('def ok(): return 0\n')
    (rt.create_sandbox('dev-1').workspace_dir / 'helper.py').write_text('x = 1\n')
    team = Team(
        rt,
        goal_policy=GoalPolicy(max_model_calls=30, reserve_calls=0, recovery_rounds=1, recovery_calls=6),
        spec_overrides={'completion': 'finish', 'tools': list(ALL_TOOLS)},
    )
    res = team.assign('fix app.py and merge helper')
    assert res.ok and len(res.attempts) == 2
    assert res.attempts[0]['stop_reason'] == 'unverified_finish'
    pm_calls = [c for c in rt.chat_calls if c['agent_id'] == 'pm']
    rec_prompt = pm_calls[6]['messages'][-1]['content']
    assert 'Unresolved verification failures:' in rec_prompt
    assert 'Unresolved failed edit(s): app.py' in rec_prompt
    assert 'Last run_tests failed: AssertionError: expected 2' in rec_prompt
    assert 'Unmerged teammate branch(es): dev-1' in rec_prompt
    assert 'Declared open issues: still failing' in rec_prompt
    assert 'app.py' in rec_prompt
    assert 'forced_final' not in rec_prompt and 'repeated reading' not in rec_prompt


# --- Lazy compaction & simplified profile / config compatibility -------------------------


def test_prior_goal_ask_human_is_not_essential_in_next_goal():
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
        spec_overrides={'context_chars': 4000},
    )
    assert team.assign('goal 1').ok
    assert team.assign('goal 2').ok
    last_msgs = rt.chat_calls[-1]['messages']
    assert 'Q1 ' + 'X' * 500 not in str(last_msgs)


def test_lazy_request_control_is_ephemeral_and_follows_complete_tool_batches():
    traces = []
    rt = FakeRuntime([_batch(('write_file', {'path': 'a'}), ('read_file', {'path': 'b'})),
                      call('run_python', {'code': 'print(1)'}), say('done')], tools=ALL_TOOLS,
                     results={'read_file': ok('b' * 8000), 'run_python': ok('p' * 8000)})
    spec = AgentSpec('lead', 'instructions', context_chars=80000, max_steps=3, finalize_steps=2)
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


def test_lazy_evidence_page_limit():
    rt = FakeRuntime([], results={'web_fetch': ok('a' * 100000)}, tools=ALL_TOOLS)

    def chat(messages, tools=None, **kwargs):
        if messages[-1]['role'] == 'user':
            return call('web_fetch', {'url': 'x'})
        if 'offset=12000' in messages[-1]['content']:
            return call('ask_human', {'question': 'Next?'})
        eid = messages[-1]['content'].split('Full tool evidence: ')[1].split(';')[0]
        return call('read_evidence', {'id': eid})

    rt.chat = chat
    spec = AgentSpec('agent', 'prompt', context_chars=80000)
    pause = Agent(spec, rt).run('t', 'read')
    page_msg = next(m['content'] for m in reversed(pause.suspension.state.messages) if m['role'] == 'tool')
    assert 'offset=12000' in page_msg
    assert 12000 < len(page_msg) < 12100


def test_profile_defaults_and_legacy_config_keys_ignored_and_logged_once(caplog):
    _WARNED_LEGACY_KEYS.clear()
    suite = {'version': 1, 'scenarios': [{
        'id': 's', 'lead': 'a', 'members': [{'id': 'a', 'prompt': 'p'}],
        'tasks': [{'id': 't', 'prompt': 'task'}],
    }]}
    for profile, size in [('standard', 80000), ('classroom', 24000)]:
        settings = validate_suite(apply_profile(suite, profile))['scenarios'][0]['spec_overrides']
        assert settings['context_chars'] == size and settings['completion'] == 'finish'
        assert 'context_mode' not in settings and 'tool_result_chars' not in settings

    def scene(spec, policy):
        return {'version': 1, 'scenarios': [{
            'id': 's', 'lead': 'a', 'members': [{'id': 'a', 'prompt': 'p'}],
            'spec_overrides': spec, 'goal_policy': policy,
            'tasks': [{'id': 't', 'prompt': 'task'}],
        }]}

    legacy_suite = scene({'context_mode': 'excerpt', 'max_repeat_successes': 2, 'tool_result_chars': 1600,
                          'final_response_retries': 1, 'context_chars': 4000},
                         {'max_model_calls': 20, 'final_response_calls': 1})
    with caplog.at_level(logging.WARNING, logger='evaluation.config'):
        v1 = validate_suite(legacy_suite)
        v2 = validate_suite(legacy_suite)
    for validated in (v1, v2):
        s = validated['scenarios'][0]['spec_overrides']
        p = validated['scenarios'][0]['goal_policy']
        assert s == {'context_chars': 4000}
        assert p == {'max_model_calls': 20}
    warnings = [r.message for r in caplog.records if 'Ignoring legacy' in r.message]
    assert len(warnings) == 5  # logged once per key across both validate_suite calls

    # A typo is not a legacy key: it must fail instead of silently using a default.
    with pytest.raises(ValueError, match='max_step'):
        validate_suite(scene({'max_step': 99}, {}))
    with pytest.raises(ValueError, match='unknown_policy_knob'):
        validate_suite(scene({}, {'unknown_policy_knob': 5}))


def test_lazy_parallel_write_arguments_fit_window_and_preserve_pairing():
    batch = _batch(*(('write_file', {'path': str(i), 'content': 'x' * 19000}) for i in range(5)))
    rt = FakeRuntime([batch, say('done')], tools=ALL_TOOLS)
    spec = AgentSpec('a', 'p', context_chars=80000)
    result = Agent(spec, rt).run('g', 'write')
    view = rt.chat_calls[-1]['messages']
    assert result.ok and sum(map(message_size, view)) <= 80000 and not pairing_errors(view)
    assert len(view[2]['tool_calls']) == 5
    assert 'Excerpt only' in str(view[2]) and 'x' * 19000 in str(result.new_messages)


def test_classroom_closing_notices_merge_without_changing_history():
    settings = apply_profile({'scenarios': [{}]}, 'classroom')['scenarios'][0]['spec_overrides']
    spec = AgentSpec('a', 'p', max_steps=3, **settings)
    rt = FakeRuntime([
        call('read_file', {'path': 'f'}),
        call('run_python', {'code': 'print(1)'}),
        call(FINISH, {'summary': 'done', 'artifacts': [], 'checks': ['run_python'], 'open_issues': []}),
    ], tools=ALL_TOOLS, results={'read_file': ok('content')})
    result = Agent(spec, rt).run('g', 'inspect')
    assert result.ok
    for request in rt.chat_calls:
        messages = request['messages']
        assert not any(a['role'] == b['role'] == 'user' for a, b in zip(messages, messages[1:]))
    assert 'CLOSING:' in rt.chat_calls[1]['messages'][-1]['content']
    assert 'FINAL CALL ONLY:' in rt.chat_calls[-1]['messages'][-1]['content']
    assert 'Execution control:' not in str(result.new_messages)


def test_recovery_progress_needs_new_facts_not_reading_scripts():
    from orchestrator.agent import RunResult
    from orchestrator.goals import segment_made_progress
    from orchestrator.progress import TaskProgress

    def seg(checks, progress=None):
        return RunResult(False, 'max_steps', '', 3, 1, {}, tool_checks=checks, progress=progress)

    same = {'a.py': 'h1'}
    # A round that only prints files through run_python learned nothing new.
    assert not segment_made_progress(seg([{'tool': 'run_python', 'ok': True}]), same, dict(same))
    assert segment_made_progress(seg([{'tool': 'run_tests', 'ok': True}]), same, dict(same))
    assert segment_made_progress(seg([]), same, {'a.py': 'h2'})
    # Unknown digests fall back to recorded writes and deletions.
    assert segment_made_progress(seg([], TaskProgress(deleted_paths=['old.py'])), None, None)
    assert not segment_made_progress(seg([], TaskProgress()), None, None)
