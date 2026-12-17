from orchestrator import Agent, AgentSpec
from orchestrator.budget import GoalBudget, GoalPolicy
from orchestrator.delivery import workspace_digest
from tests.fakes import FakeRuntime, say, ok, call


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
    assert 'read_file' in tools[4] and 'read_file' not in tools[5] and 'read_file' in tools[6]
    assert 'write_file' in tools[5]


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


def test_visible_edits_ignore_scratch_and_detect_equal_size_rewrites(tmp_path):
    rt = FakeRuntime([], root=tmp_path)
    root = rt.create_sandbox('dev').workspace_dir
    (root / 'page').write_text('old')
    initial = workspace_digest(rt, 'dev')
    (root / '.scratch').write_text('temp')
    assert initial and initial == workspace_digest(rt, 'dev')
    (root / 'page').write_text('new')
    assert initial != workspace_digest(rt, 'dev')


def test_unadvertised_stale_page_is_not_executed_but_new_range_is():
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
