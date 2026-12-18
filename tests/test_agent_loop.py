import json

import pytest

from orchestrator import (
    ASK_HUMAN,
    DEFAULT_APPROVAL_TOOLS,
    Agent,
    AgentSpec,
    InternalTool,
    ToolOutcome,
    ToolResult,
    error_fingerprint,
)
from orchestrator import agent as agent_mod
from tests.fakes import FakeClock, FakeRuntime, call, fail, ok, say


def make(rt, **spec_kw):
    agent_kw = {k: spec_kw.pop(k) for k in ("internal_tools", "memory", "clock", "sleep", "budget_provider") if k in spec_kw}
    spec = AgentSpec(agent_id="coder-1", system_prompt="You write code.", **spec_kw)
    return Agent(spec, rt, **agent_kw)


def batch(*responses):
    """One model response carrying the tool calls of several `call(...)` responses."""
    resp = say("")
    resp.tool_calls = [c for r in responses for c in r.tool_calls]
    return resp


def tool_names(schemas):
    return [s["function"]["name"] for s in schemas]


# --- basic loop --------------------------------------------------------------------------


def test_final_answer_without_tools():
    rt = FakeRuntime([say("done")])
    res = make(rt).run("t-1", "hi")

    assert res.ok and res.stop_reason == "final_answer" and res.output == "done"
    assert res.steps == 1
    assert res.usage == {"prompt_tokens": 10, "completion_tokens": 5}
    assert [m["role"] for m in res.new_messages] == ["user", "assistant"]


def test_tool_call_round_trip_uses_openai_message_shape():
    rt = FakeRuntime([call("read_file", {"path": "a.py"}, call_id="x9"), say("read it")])
    res = make(rt).run("t-1", "read a.py")

    assert rt.tool_calls == [("read_file", {"path": "a.py"}, False)]
    second = rt.chat_calls[1]["messages"]
    assistant, tool = second[-2], second[-1]
    assert assistant["tool_calls"][0]["id"] == "x9"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"path": "a.py"}
    assert tool == {"role": "tool", "tool_call_id": "x9", "content": "read_file ok"}
    assert res.ok and res.steps == 2
    assert res.usage == {"prompt_tokens": 20, "completion_tokens": 10}


def test_failed_tool_result_is_labelled_for_the_model():
    rt = FakeRuntime([call("read_file", {"path": "x"}), say("gave up")],
                     results={"read_file": fail("not_found", "no such file")})
    make(rt).run("t-1", "read x")

    assert rt.chat_calls[1]["messages"][-1]["content"] == "[not_found] no such file"


def test_history_is_kept_and_not_returned_again():
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "sure"}]
    rt = FakeRuntime([say("ok")])
    res = make(rt).run("t-2", "next", history=history)

    assert rt.chat_calls[0]["messages"][1:3] == history
    assert res.new_messages[0] == {"role": "user", "content": "next"}


# --- failures and guards -----------------------------------------------------------------


def test_chat_exception_ends_run_instead_of_raising():
    rt = FakeRuntime([call("read_file", {"path": "a"}), RuntimeError("deepseek down")])
    res = make(rt).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error"
    assert "deepseek down" in res.output
    assert res.steps == 2


def transient(message="Read timed out."):
    exc = ConnectionError(message)
    exc.transient = True
    return exc


def test_passing_model_failure_is_asked_again_in_place():
    rt = FakeRuntime([call("read_file", {"path": "a"}), transient(), transient(), say("done")])
    waits = []
    res = make(rt, sleep=waits.append).run("t-1", "go")

    assert res.ok and res.output == "done"
    assert res.steps == 2  # the waits do not count as steps
    assert waits == [15.0, 30.0]
    assert rt.chat_calls[1]["messages"] == rt.chat_calls[2]["messages"] == rt.chat_calls[3]["messages"]


def test_passing_failure_that_outlasts_the_retries_ends_the_run():
    rt = FakeRuntime([transient()] * 3)
    waits = []
    res = make(rt, sleep=waits.append, model_retries=2, model_retry_wait_s=1).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error" and "Read timed out" in res.output
    assert waits == [1, 2] and len(rt.chat_calls) == 3


def test_no_retry_wait_past_the_deadline():
    clock = FakeClock()
    rt = FakeRuntime([transient(), say("never asked")])
    waits = []
    res = make(rt, sleep=waits.append, clock=clock, deadline_s=10).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error" and waits == []


def test_rejected_request_is_not_retried():
    rejected = RuntimeError("400 Bad Request")
    rejected.transient = False
    waits = []
    res = make(FakeRuntime([rejected]), sleep=waits.append).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error" and waits == []


@pytest.mark.parametrize("field,value", [("model_retries", -1), ("model_retries", True),
                                          ("model_retry_wait_s", float("inf")), ("model_retry_wait_s", -1)])
def test_retry_knobs_are_validated(field, value):
    with pytest.raises(ValueError, match=field):
        AgentSpec(agent_id="a", system_prompt="s", **{field: value})


def test_empty_reply_gets_one_notice_then_the_answer():
    rt = FakeRuntime([say(""), say("done")])
    res = make(rt).run("t-1", "go")

    assert res.ok and res.output == "done" and res.steps == 2
    assert rt.chat_calls[1]["messages"][-1]["content"] == agent_mod.CUT_OFF_NOTICE
    assert all(m["role"] != "assistant" or m["content"] for m in res.new_messages)


def test_reply_cut_at_the_length_limit_is_not_an_answer():
    cut = say("Here is the full report, part one")
    cut.finish_reason = "length"
    res = make(FakeRuntime([cut, say("short report")])).run("t-1", "go")

    assert res.ok and res.output == "short report"


def test_two_empty_replies_in_a_row_end_the_run():
    res = make(FakeRuntime([say(""), say("")])).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error" and res.steps == 2


def test_execute_tool_exception_becomes_internal_error():
    def explode(args):
        raise OSError("disk gone")

    rt = FakeRuntime([call("read_file", {"path": "a"}), say("ok")], results={"read_file": explode})
    res = make(rt).run("t-1", "go")

    assert res.ok
    assert rt.chat_calls[1]["messages"][-1]["content"].startswith("[internal_error]")


def test_max_steps():
    rt = FakeRuntime([call("read_file", {"path": "a"}, call_id=f"c{i}") for i in range(3)])
    res = make(rt, max_steps=3).run("t-1", "loop forever")

    assert not res.ok and res.stop_reason == "max_steps" and res.steps == 3
    assert len(rt.chat_calls) == 3


def test_deadline_checked_between_steps():
    clock = FakeClock()

    def slow(args):
        clock.t += 100
        return ok()

    rt = FakeRuntime([call("read_file", {"path": "a"}), say("never reached")], results={"read_file": slow})
    res = make(rt, deadline_s=50, clock=clock).run("t-1", "go")

    assert not res.ok and res.stop_reason == "deadline"
    assert len(rt.chat_calls) == 1
    assert res.duration_ms == 100_000


def hand_off(clock, seconds, crashes=False, **kw):
    """An orchestrator tool that takes `seconds`, the way `delegate` does while a teammate works."""

    def handler(ctx, args):
        clock.t += seconds
        if crashes:
            raise RuntimeError("worker thread died")
        return ok("teammate done")

    schema = {"type": "function", "function": {"name": "hand_off", "parameters": {"type": "object"}}}
    return InternalTool(schema, handler, **kw)


def test_time_waiting_on_a_teammate_is_not_the_agents_own():
    clock = FakeClock()

    def slow(args):
        clock.t += 100
        return ok()

    rt = FakeRuntime([call("read_file", {"path": "a"}), call("hand_off"), say("report")],
                     results={"read_file": slow})
    tool = hand_off(clock, 400, waits_on_others=True)
    res = make(rt, deadline_s=300, clock=clock, internal_tools=[tool]).run("t-1", "go")

    assert res.ok and res.stop_reason == "final_answer"
    assert res.duration_ms == 100_000  # its own 100 s, not the 400 s the teammate took


def test_a_wait_that_ends_in_a_crash_is_still_not_the_agents_own_time():
    clock = FakeClock()
    rt = FakeRuntime([call("hand_off"), say("did it myself")])
    tool = hand_off(clock, 400, crashes=True, waits_on_others=True)
    res = make(rt, deadline_s=300, clock=clock, internal_tools=[tool]).run("t-1", "go")

    assert rt.chat_calls[1]["messages"][-1]["content"].startswith("[internal_error]")
    assert res.ok and res.duration_ms == 0


def test_waits_stay_excluded_across_a_pause_for_the_human():
    clock = FakeClock()
    rt = FakeRuntime([batch(call("hand_off", call_id="w"), call(ASK_HUMAN, {"question": "?"}, call_id="q")),
                      say("done")])
    agent = make(rt, deadline_s=300, clock=clock, internal_tools=[hand_off(clock, 400, waits_on_others=True)])
    paused = agent.run("t-1", "go")
    clock.t += 1000  # the human takes a while
    done = agent.resume(paused.suspension, answer="x")

    assert paused.duration_ms == 0 and paused.suspension.state.active_ms == 0
    assert done.ok and done.duration_ms == 0


def test_time_inside_an_ordinary_orchestrator_tool_still_counts():
    clock = FakeClock()
    rt = FakeRuntime([call("hand_off"), say("never reached")])
    res = make(rt, deadline_s=300, clock=clock, internal_tools=[hand_off(clock, 400)]).run("t-1", "go")

    assert res.stop_reason == "deadline"
    assert res.duration_ms == 400_000


def test_arguments_that_were_not_json_are_rejected_before_runtime():
    # B hands back arguments it could not parse as the raw string.
    rt = FakeRuntime([call("read_file", "{not json"), say("ok")])
    assert make(rt).run("t-1", "go").ok

    assert rt.tool_calls == []
    sent = rt.chat_calls[1]["messages"]
    assert sent[-2]["tool_calls"][0]["function"]["arguments"] == "{}"  # the history stays valid JSON
    assert sent[-1]["content"].startswith("[invalid_args] The arguments for `read_file` were not valid JSON")
    assert "'{not json'" in sent[-1]["content"]


def test_arguments_of_the_wrong_json_type_are_rejected_too():
    rt = FakeRuntime([call("read_file", ["a.py"]), say("ok")])
    make(rt).run("t-1", "go")
    assert rt.tool_calls == []
    assert "must be a JSON object" in rt.chat_calls[1]["messages"][-1]["content"]


# --- tool set ----------------------------------------------------------------------------


def test_tool_outside_agent_subset_never_reaches_runtime():
    rt = FakeRuntime([call("write_file", {"path": "a", "content": ""}), say("ok")])
    res = make(rt, tools=["read_file"]).run("t-1", "go")

    assert rt.tool_calls == []
    assert tool_names(rt.chat_calls[0]["tools"]) == ["read_file", ASK_HUMAN]
    assert "[invalid_args] Unknown tool `write_file`" in rt.chat_calls[1]["messages"][-1]["content"]
    assert res.ok


def test_unknown_tool_in_spec_fails_fast():
    with pytest.raises(ValueError, match="no tools"):
        make(FakeRuntime([]), tools=["read_fiel"])


def test_internal_tool_is_handled_locally():
    got = []
    lookup = InternalTool(
        schema={"type": "function", "function": {"name": "lookup_config", "parameters": {"type": "object"}}},
        handler=lambda ctx, args: got.append((ctx.agent_id, ctx.task_id, args))
        or ToolResult(True, "port=8080", None, 0),
    )
    rt = FakeRuntime([call("lookup_config", {"key": "port"}), say("ok")])
    make(rt, internal_tools=[lookup]).run("t-1", "go")

    assert rt.tool_calls == []
    assert got == [("coder-1", "t-1", {"key": "port"})]
    assert rt.chat_calls[1]["messages"][-1]["content"] == "port=8080"


def test_internal_tool_gets_a_copy_of_the_conversation_so_far():
    seen = []

    def peek(ctx, args):
        seen.append([m["role"] for m in ctx.messages])
        ctx.messages.clear()  # a copy: changing it must not touch the run
        return ok("fine")

    tool = InternalTool({"type": "function", "function": {"name": "peek", "parameters": {"type": "object"}}}, peek)
    rt = FakeRuntime([call("peek"), say("done")])
    res = make(rt, internal_tools=[tool]).run("t-1", "go")

    assert seen == [["system", "user", "assistant"]]
    assert res.ok and [m["role"] for m in res.new_messages] == ["user", "assistant", "tool", "assistant"]


def test_internal_tool_name_clash_rejected():
    clash = InternalTool(schema={"function": {"name": "read_file"}}, handler=lambda c, a: ok())
    with pytest.raises(ValueError, match="clash"):
        make(FakeRuntime([]), internal_tools=[clash])


def test_ask_human_name_is_reserved():
    mine = InternalTool(schema={"function": {"name": ASK_HUMAN}}, handler=lambda c, a: ok())
    with pytest.raises(ValueError, match="reserved"):
        make(FakeRuntime([]), internal_tools=[mine])
    with pytest.raises(ValueError, match="clash"):
        make(FakeRuntime([], tools=("read_file", ASK_HUMAN)))


# --- memory ------------------------------------------------------------------------------


def test_memory_injected_into_system_prompt():
    rt = FakeRuntime([say("ok")])
    make(rt, memory=lambda aid, q: "Run tests before committing.").run("t-1", "fix bug")

    system = rt.chat_calls[0]["messages"][0]
    assert system["role"] == "system"
    assert "Run tests before committing." in system["content"]


def test_memory_failure_does_not_sink_run():
    def broken(aid, q):
        raise ConnectionError("vector db down")

    rt = FakeRuntime([say("ok")])
    res = make(rt, memory=broken).run("t-1", "go")

    assert res.ok
    assert rt.chat_calls[0]["messages"][0]["content"] == "You write code."


# --- human in the loop -------------------------------------------------------------------


def test_critical_tool_suspends_then_runs_after_approval():
    rt = FakeRuntime([call("git_push", {"branch": "main"}, call_id="p1"), say("pushed")])
    agent = make(rt)
    res = agent.run("t-1", "push")

    assert res.waiting_for_human and res.stop_reason == "waiting_human" and not res.ok
    req = res.suspension.request
    assert (req.kind, req.call_id, req.tool) == ("approval", "p1", "git_push")
    assert rt.tool_calls == []  # on the approval list: paused before reaching B

    done = agent.resume(res.suspension, approved=True)
    assert rt.tool_calls == [("git_push", {"branch": "main"}, True)]
    assert done.ok and done.output == "pushed"
    assert [m["role"] for m in done.new_messages] == ["user", "assistant", "tool", "assistant"]


def test_declined_approval_reaches_model_with_reason():
    rt = FakeRuntime([call("git_push", call_id="p1"), say("ok, not pushing")])
    agent = make(rt)
    res = agent.resume(agent.run("t-1", "push").suspension, approved=False, answer="push to dev instead")

    tool_msg = rt.chat_calls[1]["messages"][-1]
    assert tool_msg["tool_call_id"] == "p1"
    assert "declined" in tool_msg["content"] and "push to dev instead" in tool_msg["content"]
    assert rt.tool_calls == []  # never reached B
    assert res.ok


def test_ask_human_suspends_and_answer_becomes_tool_result():
    rt = FakeRuntime([call(ASK_HUMAN, {"question": "Which port?"}, call_id="q1"), say("using 8080")])
    agent = make(rt)
    res = agent.run("t-1", "start the server")

    assert res.waiting_for_human and res.output == "Which port?"
    assert res.suspension.request.kind == "question"
    assert len(rt.chat_calls) == 1 and rt.tool_calls == []

    done = agent.resume(res.suspension, answer="8080")
    assert rt.chat_calls[1]["messages"][-1] == {"role": "tool", "tool_call_id": "q1", "content": "8080"}
    assert done.ok


def test_ask_human_without_question_is_invalid_args():
    rt = FakeRuntime([call(ASK_HUMAN, {}), say("ok")])
    res = make(rt).run("t-1", "go")

    assert not res.waiting_for_human and res.ok
    assert rt.chat_calls[1]["messages"][-1]["content"].startswith("[invalid_args]")


def test_ask_human_can_be_turned_off():
    rt = FakeRuntime([call(ASK_HUMAN, {"question": "?"}), say("ok")])
    res = make(rt, allow_ask_human=False).run("t-1", "go")

    assert ASK_HUMAN not in tool_names(rt.chat_calls[0]["tools"])
    assert not res.waiting_for_human
    assert "Unknown tool" in rt.chat_calls[1]["messages"][-1]["content"]


def test_rest_of_batch_runs_in_order_after_resume():
    rt = FakeRuntime([batch(call("write_file", {"path": "a"}, call_id="w"),
                            call("git_push", call_id="p"),
                            call("read_file", {"path": "a"}, call_id="r")),
                      say("done")])
    agent = make(rt)
    res = agent.run("t-1", "go")

    assert [c[0] for c in rt.tool_calls] == ["write_file"]  # git_push paused, read_file waits
    agent.resume(res.suspension, approved=True)

    assert [(c[0], c[2]) for c in rt.tool_calls] == [
        ("write_file", False), ("git_push", True), ("read_file", False)
    ]
    sent = rt.chat_calls[1]["messages"]
    assert [m["tool_call_id"] for m in sent if m["role"] == "tool"] == ["w", "p", "r"]


def test_two_critical_calls_in_one_batch_suspend_twice():
    rt = FakeRuntime([batch(call("git_push", call_id="p1"), call("delete_file", {"path": "x"}, call_id="d1")),
                      say("done")],
                     tools=("git_push", "delete_file"))
    agent = make(rt)
    first = agent.run("t-1", "go")
    second = agent.resume(first.suspension, approved=True)

    assert second.waiting_for_human and second.suspension.request.tool == "delete_file"
    done = agent.resume(second.suspension, approved=False)
    assert done.ok and len(rt.chat_calls) == 2


def test_default_approval_list_matches_the_critical_tools():
    assert DEFAULT_APPROVAL_TOOLS == {"git_push", "delete_file"}


def test_runtime_still_gates_critical_tools_missing_from_the_list():
    rt = FakeRuntime([call("git_push", call_id="p1"), say("pushed")])
    agent = make(rt, approval_tools=frozenset())
    res = agent.run("t-1", "push")

    assert res.waiting_for_human and res.suspension.request.tool == "git_push"
    assert rt.tool_calls == [("git_push", {}, False)]  # B said needs_approval
    agent.resume(res.suspension, approved=True)
    assert rt.tool_calls[-1] == ("git_push", {}, True)


def test_approval_list_can_add_a_non_critical_tool():
    rt = FakeRuntime([call("write_file", {"path": "a"}, call_id="w"), say("ok")])
    agent = make(rt, approval_tools=frozenset({"write_file"}))
    res = agent.run("t-1", "write")

    assert res.waiting_for_human and rt.tool_calls == []
    agent.resume(res.suspension, approved=True)
    assert rt.tool_calls == [("write_file", {"path": "a"}, True)]


def test_ask_human_description_reaches_the_model():
    rt = FakeRuntime([say("ok")])
    make(rt).run("t-1", "go")

    schema = next(s for s in rt.chat_calls[0]["tools"] if s["function"]["name"] == ASK_HUMAN)
    assert "don't ask for permission" in schema["function"]["description"]
    assert schema["function"]["parameters"]["required"] == ["question"]


def test_resume_leaves_suspension_untouched():
    rt = FakeRuntime([call(ASK_HUMAN, {"question": "?"}, call_id="q"), say("a"), say("b")])
    agent = make(rt)
    sus = agent.run("t-1", "go").suspension
    before = len(sus.state.messages)

    assert agent.resume(sus, answer="x").output == "a"
    assert len(sus.state.messages) == before
    assert agent.resume(sus, answer="y").output == "b"  # retrying works from the same point
    assert rt.chat_calls[2]["messages"][-1]["content"] == "y"


def test_steps_and_usage_carry_across_resume():
    rt = FakeRuntime([call(ASK_HUMAN, {"question": "?"}, call_id="q"), call("read_file", {"path": "a"}, call_id="r")])
    agent = make(rt, max_steps=2)
    res = agent.resume(agent.run("t-1", "go").suspension, answer="x")

    assert res.stop_reason == "max_steps" and res.steps == 2
    assert res.usage == {"prompt_tokens": 20, "completion_tokens": 10}


def test_duration_excludes_time_waiting_for_human():
    clock = FakeClock()

    def slow(args):
        clock.t += 5
        return ok()

    rt = FakeRuntime([batch(call("read_file", {"path": "a"}, call_id="r"),
                            call(ASK_HUMAN, {"question": "?"}, call_id="q")),
                      say("done")],
                     results={"read_file": slow})
    agent = make(rt, clock=clock)
    res = agent.run("t-1", "go")
    clock.t += 1000  # the human takes a while
    done = agent.resume(res.suspension, answer="x")

    assert res.duration_ms == 5000
    assert done.duration_ms == 5000


def test_resume_on_another_agent_rejected():
    rt = FakeRuntime([call(ASK_HUMAN, {"question": "?"})])
    sus = make(rt).run("t-1", "go").suspension
    other = Agent(AgentSpec(agent_id="researcher-1", system_prompt="x"), rt)
    with pytest.raises(ValueError, match="coder-1"):
        other.resume(sus, answer="x")


# --- repeated-error detection ------------------------------------------------------------

CODE_TOOLS = ("run_python", "run_tests", "update_file")


def test_stuck_check_runs_after_whole_batch(monkeypatch):
    monkeypatch.setattr(agent_mod, "repeated_error", lambda outcomes, limit: "fp")
    rt = FakeRuntime([batch(call("read_file", call_id="a"), call("read_file", call_id="b"))])
    res = make(rt).run("t-1", "go")

    assert res.stop_reason == "stuck" and res.error_fingerprint == "fp"
    tool_ids = [m["tool_call_id"] for m in res.new_messages if m["role"] == "tool"]
    assert tool_ids == ["a", "b"]  # every tool_call answered before stopping


def test_same_failure_three_times_in_a_row_stops_early():
    rt = FakeRuntime([call("run_python", {"code": "1/0"}, call_id=f"c{i}") for i in range(5)],
                     tools=CODE_TOOLS, results={"run_python": fail("runtime_error", "ZeroDivisionError")})
    res = make(rt).run("t-1", "go")

    assert not res.ok and res.stop_reason == "stuck"
    assert len(rt.chat_calls) == 3  # stopped at the 3rd, not max_steps
    assert res.error_fingerprint.startswith("run_python:runtime_error:")
    assert "3 times in a row" in res.output


def test_changing_the_arguments_is_not_stuck():
    script = [call("run_python", {"code": f"attempt {i}"}, call_id=f"c{i}") for i in range(4)]
    rt = FakeRuntime(script + [say("fixed")], tools=CODE_TOOLS,
                     results={"run_python": fail("runtime_error")})
    res = make(rt).run("t-1", "go")

    assert res.ok and res.error_fingerprint is None


def test_edit_between_failing_test_runs_is_debugging_not_stuck():
    script = []
    for i in range(3):
        script.append(call("run_tests", {"path": "."}, call_id=f"t{i}"))
        script.append(call("update_file", {"path": "a.py", "old": "x", "new": f"y{i}"}, call_id=f"u{i}"))
    rt = FakeRuntime(script + [say("tests pass")], tools=CODE_TOOLS,
                     results={"run_tests": fail("runtime_error", "1 failed")})
    res = make(rt).run("t-1", "go")

    assert res.ok


def test_repeating_a_declined_critical_action_counts_as_stuck():
    rt = FakeRuntime([call("git_push", call_id=f"c{i}") for i in range(4)])
    agent = make(rt)
    res = agent.run("t-1", "push")
    while res.waiting_for_human:
        res = agent.resume(res.suspension, approved=False)

    assert res.stop_reason == "stuck"
    assert res.error_fingerprint.startswith("git_push:needs_approval:")
    assert len(rt.chat_calls) == 3


def test_repeat_limit_is_configurable_and_zero_disables_it():
    rt = FakeRuntime([call("run_python", {"code": "1/0"}, call_id=f"c{i}") for i in range(3)],
                     tools=CODE_TOOLS, results={"run_python": fail("runtime_error")})
    res = make(rt, max_steps=3, max_repeat_errors=0).run("t-1", "go")

    assert res.stop_reason == "max_steps"


def test_fingerprint_is_stable_across_arg_order():
    a = ToolOutcome("run_python", {"code": "x", "args": []}, False, "runtime_error")
    b = ToolOutcome("run_python", {"args": [], "code": "x"}, False, "runtime_error")
    other = ToolOutcome("run_python", {"code": "y", "args": []}, False, "runtime_error")

    assert error_fingerprint(a) == error_fingerprint(b) != error_fingerprint(other)
    assert error_fingerprint(ToolOutcome("run_python", {}, True, None)) is None
