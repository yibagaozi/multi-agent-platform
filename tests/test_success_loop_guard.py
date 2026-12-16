from orchestrator import Agent, AgentSpec
from tests.fakes import FakeRuntime, call, ok, say


def test_successful_identical_checks_are_suppressed_then_model_can_finish():
    runtime = FakeRuntime([*[call("read_file", {"path": "result.txt"}) for _ in range(4)], say("Verified")])
    result = Agent(AgentSpec("qa", "Check and report"), runtime).run("t", "Review")
    assert result.ok and len(runtime.tool_calls) == 3
    assert "[no_progress]" in runtime.chat_calls[-1]["messages"][-1]["content"]


def test_persistent_success_loop_stops_without_more_tool_execution():
    runtime = FakeRuntime([call("read_file", {"path": "result.txt"}) for _ in range(6)])
    result = Agent(AgentSpec("qa", "Check and report"), runtime).run("t", "Review")
    assert result.stop_reason == "stuck" and len(runtime.tool_calls) == 3


def test_changed_output_allows_real_polling_and_changed_action_allows_retesting():
    counter = iter(range(5))
    runtime = FakeRuntime([*[call("read_file", {"path": "result.txt"}) for _ in range(5)], say("Done")],
                          results={"read_file": lambda args: ok(str(next(counter)))})
    assert Agent(AgentSpec("qa", "Review"), runtime).run("t", "Review").ok
    assert len(runtime.tool_calls) == 5
    runtime = FakeRuntime([*[call("read_file", {"path": "a"}) for _ in range(3)],
                           call("read_file", {"path": "b"}), call("read_file", {"path": "a"}), say("Done")])
    assert Agent(AgentSpec("qa", "Review"), runtime).run("t", "Review").ok
    assert len(runtime.tool_calls) == 5
