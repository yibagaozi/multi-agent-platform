import json

import pytest

from orchestrator import Agent, AgentSpec, InternalTool, ToolOutcome, ToolResult, error_fingerprint
from orchestrator import agent as agent_mod
from tests.fakes import FakeClock, FakeRuntime, call, fail, ok, say


def make(rt, **spec_kw):
    agent_kw = {k: spec_kw.pop(k) for k in ("internal_tools", "approver", "memory", "clock") if k in spec_kw}
    spec = AgentSpec(agent_id="coder-1", system_prompt="You write code.", **spec_kw)
    return Agent(spec, rt, **agent_kw)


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


def test_chat_exception_ends_run_instead_of_raising():
    rt = FakeRuntime([call("read_file", {"path": "a"}), RuntimeError("deepseek down")])
    res = make(rt).run("t-1", "go")

    assert not res.ok and res.stop_reason == "llm_error"
    assert "deepseek down" in res.output
    assert res.steps == 2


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


def test_critical_tool_runs_after_human_approves():
    seen = []
    rt = FakeRuntime([call("git_push", {"branch": "main"}), say("pushed")])
    res = make(rt, approver=lambda req: seen.append(req) or True).run("t-1", "push")

    assert [(c[0], c[2]) for c in rt.tool_calls] == [("git_push", False), ("git_push", True)]
    assert seen[0].tool == "git_push" and seen[0].task_id == "t-1"
    assert res.ok


def test_critical_tool_declined_without_approver():
    rt = FakeRuntime([call("git_push"), say("ok, not pushing")])
    res = make(rt).run("t-1", "push")

    assert rt.tool_calls == [("git_push", {}, False)]
    assert "declined" in rt.chat_calls[1]["messages"][-1]["content"]
    assert res.ok


def test_tool_outside_agent_subset_never_reaches_runtime():
    rt = FakeRuntime([call("write_file", {"path": "a", "content": ""}), say("ok")])
    res = make(rt, tools=["read_file"]).run("t-1", "go")

    assert rt.tool_calls == []
    names = [t["function"]["name"] for t in rt.chat_calls[0]["tools"]]
    assert names == ["read_file"]
    assert "[invalid_args] Unknown tool `write_file`" in rt.chat_calls[1]["messages"][-1]["content"]
    assert res.ok


def test_unknown_tool_in_spec_fails_fast():
    with pytest.raises(ValueError, match="no tools"):
        make(FakeRuntime([]), tools=["read_fiel"])


def test_non_dict_args_rejected_before_runtime():
    rt = FakeRuntime([call("read_file", "{not json"), say("ok")])
    make(rt).run("t-1", "go")

    assert rt.tool_calls == []
    assert rt.chat_calls[1]["messages"][-2]["tool_calls"][0]["function"]["arguments"] == "{not json"


def test_internal_tool_is_handled_locally():
    got = []
    ask = InternalTool(
        schema={"type": "function", "function": {"name": "ask_human", "parameters": {"type": "object"}}},
        handler=lambda ctx, args: got.append((ctx.agent_id, ctx.task_id, args))
        or ToolResult(True, "use port 8080", None, 0),
    )
    rt = FakeRuntime([call("ask_human", {"question": "which port?"}), say("ok")])
    make(rt, internal_tools=[ask]).run("t-1", "go")

    assert rt.tool_calls == []
    assert got == [("coder-1", "t-1", {"question": "which port?"})]
    assert rt.chat_calls[1]["messages"][-1]["content"] == "use port 8080"


def test_internal_tool_name_clash_rejected():
    clash = InternalTool(schema={"function": {"name": "read_file"}}, handler=lambda c, a: ok())
    with pytest.raises(ValueError, match="clash"):
        make(FakeRuntime([]), internal_tools=[clash])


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


def test_history_is_kept_and_not_returned_again():
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "sure"}]
    rt = FakeRuntime([say("ok")])
    res = make(rt).run("t-2", "next", history=history)

    assert rt.chat_calls[0]["messages"][1:3] == history
    assert res.new_messages[0] == {"role": "user", "content": "next"}


def test_stuck_check_runs_after_whole_batch(monkeypatch):
    monkeypatch.setattr(agent_mod, "repeated_error", lambda outcomes, limit: "fp")
    two_calls = say("")
    two_calls.tool_calls = [{"id": "a", "name": "read_file", "args": {}}, {"id": "b", "name": "read_file", "args": {}}]
    rt = FakeRuntime([two_calls])
    res = make(rt).run("t-1", "go")

    assert res.stop_reason == "stuck" and res.error_fingerprint == "fp"
    tool_ids = [m["tool_call_id"] for m in res.new_messages if m["role"] == "tool"]
    assert tool_ids == ["a", "b"]  # every tool_call answered before stopping


# --- repeated-error detection ------------------------------------------------------------

CODE_TOOLS = ("run_python", "run_tests", "update_file")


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
    res = make(rt).run("t-1", "push")

    assert res.stop_reason == "stuck"
    assert res.error_fingerprint.startswith("git_push:needs_approval:")


def test_repeat_limit_is_configurable_and_zero_disables_it():
    rt = FakeRuntime([call("git_push", call_id=f"c{i}") for i in range(3)])
    res = make(rt, max_steps=3, max_repeat_errors=0).run("t-1", "push")

    assert res.stop_reason == "max_steps"


def test_fingerprint_is_stable_across_arg_order():
    a = ToolOutcome("run_python", {"code": "x", "args": []}, False, "runtime_error")
    b = ToolOutcome("run_python", {"args": [], "code": "x"}, False, "runtime_error")
    other = ToolOutcome("run_python", {"code": "y", "args": []}, False, "runtime_error")

    assert error_fingerprint(a) == error_fingerprint(b) != error_fingerprint(other)
    assert error_fingerprint(ToolOutcome("run_python", {}, True, None)) is None
