import threading
import time

import pytest

from orchestrator import ASK_HUMAN, ASK_PM, DELEGATE, NO_HUMAN, RunResult, Team, software_team
from orchestrator.budget import GoalPolicy
from orchestrator.cli import handle
from orchestrator.team import NO_RESULT_YET, _commit_message, _fork, _keeps_work, _reaches, _recent
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, ok, say

AUTO = {"git_sync", "git_merge", "git_submit"}  # what the team runs on an agent's behalf
SAVED = "dev-1's work is on its branch of the team repository; git_merge(branch=\"dev-1\") brings it in."


def make(responses, tmp_path, scripts=None, results=None, **kw):
    rt = FakeRuntime(responses, tools=ALL_TOOLS, root=tmp_path, scripts=scripts, results=results)
    kw.setdefault("id_prefix", "t")
    return rt, Team(rt, **kw)


def delegate(*pairs, call_id="d1"):
    return call(DELEGATE, {"assignments": [{"agent": a, "task": t} for a, t in pairs]}, call_id=call_id)


def task_events(rt):
    return [(e["name"], e["task_id"], e["agent_id"], e["ok"], e["error_type"])
            for e in rt.events if e["kind"] == "task"]


def calls_by(rt, agent):
    return [c for c in rt.chat_calls if c["agent_id"] == agent]


def last_message(rt, i):
    messages = rt.chat_calls[i]["messages"]
    if messages[-1]['role'] == 'user' and messages[-1]['content'].startswith('Execution control: {'):
        return messages[-2]['content']
    return messages[-1]["content"]


def tool_names(chat_call):
    return {t["function"]["name"] for t in chat_call["tools"]}


def own_calls(rt):
    """Tool calls the agents asked for, without the team's git bookkeeping."""
    return [c for c in rt.tool_calls if c[0] not in AUTO]


def git_log(rt):
    return [(agent, task, name, args) for agent, task, name, args in rt.tool_log if name in AUTO]


# --- roles and permissions ---------------------------------------------------------------


def test_default_team_is_a_pm_three_developers_and_qa(tmp_path):
    _, team = make([], tmp_path)
    assert list(team.members) == ["pm", "dev-1", "dev-2", "dev-3", "qa"]
    assert [a for a, _ in software_team(devs=2)] == ["pm", "dev-1", "dev-2", "qa"]


def test_who_may_delegate_to_whom(tmp_path):
    _, team = make([], tmp_path)
    assert team.members["pm"].delegates_to == {"dev-1", "dev-2", "dev-3", "qa"}
    assert team.members["dev-1"].delegates_to == {"qa"}
    assert team.members["qa"].delegates_to == {"dev-1", "dev-2", "dev-3"}


def test_each_role_sees_its_own_tools(tmp_path):
    rt, team = make([say("a"), say("b"), say("c")], tmp_path)
    for agent in ("pm", "dev-1", "qa"):
        team.direct_message(agent, "hi")
    pm, dev, qa = (tool_names(calls_by(rt, a)[0]) for a in ("pm", "dev-1", "qa"))

    assert {"web_search", DELEGATE, ASK_HUMAN} <= pm and not {"run_python", ASK_PM} & pm
    assert {"run_python", "run_tests", DELEGATE, ASK_PM} <= dev and not {ASK_HUMAN, "git_push"} & dev
    assert {"run_tests", "git_push", DELEGATE, ASK_PM} <= qa and ASK_HUMAN not in qa
    # Code moves through the team repository: everyone merges, only the PM and QA publish main.
    assert all({"git_merge", "git_submit"} <= tools and "share_file" not in tools for tools in (pm, dev, qa))
    assert "git_publish" in pm and "git_publish" in qa and "git_publish" not in dev


@pytest.mark.parametrize("bad, expected", [
    (delegate(("pm", "x")), "yourself"),
    (delegate(("nobody", "x")), "You cannot delegate to `nobody`"),
    (delegate(("dev-1", "  ")), "must describe"),
    (delegate(("dev-1", "a"), ("dev-1", "b")), "different teammate"),
    (call(DELEGATE, {"assignments": []}, call_id="d1"), "at least one"),
])
def test_bad_delegations_are_refused_without_running_anyone(tmp_path, bad, expected):
    rt, team = make([bad, say("ok")], tmp_path)
    team.assign("go")

    assert [c["agent_id"] for c in rt.chat_calls] == ["pm", "pm"]
    assert expected in last_message(rt, 1)
    assert [e[0] for e in task_events(rt)] == ["goal"]


def test_developers_cannot_delegate_to_each_other(tmp_path):
    rt, team = make([delegate(("dev-2", "help me")), say("did it alone")], tmp_path)
    team.direct_message("dev-1", "go")
    assert "You cannot delegate to `dev-2`. You can delegate to: qa." in last_message(rt, 1)


def test_single_form_arguments_still_work(tmp_path):
    rt, team = make([call(DELEGATE, {"agent": "dev-1", "task": "x"}, call_id="d1"), say("x done"), say("ok")],
                    tmp_path)
    team.assign("go")
    assert [c["agent_id"] for c in rt.chat_calls] == ["pm", "dev-1", "pm"]


def test_delegation_depth_is_limited(tmp_path):
    rt, team = make([delegate(("qa", "test it")), delegate(("dev-1", "fix"), call_id="d2"),
                     say("could not send it back"), say("done")], tmp_path, max_depth=1)
    team.assign("go")
    assert "nested too deep" in last_message(rt, 2)


# --- delegation --------------------------------------------------------------------------


def test_goal_is_delegated_and_both_tasks_are_logged(tmp_path):
    rt, team = make([delegate(("dev-1", "write fib.py")), say("fib.py written"), say("All done.")], tmp_path)
    res = team.assign("Build fib")

    assert res.ok and res.output == "All done."
    assert [c["agent_id"] for c in rt.chat_calls] == ["pm", "dev-1", "pm"]
    assert last_message(rt, 1) == "Task from pm:\nwrite fib.py"
    assert rt.chat_calls[1]["messages"][0]["content"].startswith("You are a developer")
    assert last_message(rt, 2).startswith("dev-1 finished sub-task t-1.1:\nfib.py written")
    assert task_events(rt) == [("subtask", "t-1.1", "dev-1", True, None), ("goal", "t-1", "pm", True, None)]


def test_pm_can_answer_without_delegating(tmp_path):
    rt, team = make([say("A list keeps order; a set does not.")], tmp_path)
    res = team.assign("What is the difference between a list and a set?")
    assert res.ok and [c["agent_id"] for c in rt.chat_calls] == ["pm"]


def test_parallel_assignments_really_run_at_the_same_time(tmp_path):
    meet = threading.Barrier(2, timeout=5)  # only passes if both developers are inside run_python at once

    def rendezvous(args):
        meet.wait()
        return ok("ran")

    scripts = {
        "pm": [delegate(("dev-1", "part a"), ("dev-2", "part b")), say("both done")],
        "dev-1": [call("run_python", {"code": "a"}, call_id="r1"), say("a done")],
        "dev-2": [call("run_python", {"code": "b"}, call_id="r2"), say("b done")],
    }
    rt, team = make([], tmp_path, scripts=scripts, results={"run_python": rendezvous})
    res = team.assign("build both parts")

    assert res.ok
    for dev in ("dev-1", "dev-2"):
        assert calls_by(rt, dev)[1]["messages"][-1]["content"] == "ran"
    combined = calls_by(rt, "pm")[1]["messages"][-1]["content"]
    assert "dev-1 finished sub-task t-1.1:\na done" in combined
    assert "dev-2 finished sub-task t-1.2:\nb done" in combined
    assert sorted(task_events(rt)) == [("goal", "t-1", "pm", True, None),
                                       ("subtask", "t-1.1", "dev-1", True, None),
                                       ("subtask", "t-1.2", "dev-2", True, None)]


def test_one_failed_parallel_task_marks_the_delegation_failed(tmp_path):
    scripts = {
        "pm": [delegate(("dev-1", "a"), ("dev-2", "b")), say("dev-2 needs help")],
        "dev-1": [say("a done")],
        "dev-2": [RuntimeError("api down"), RuntimeError("still down")],
    }
    rt, team = make([], tmp_path, scripts=scripts)
    team.assign("go")

    combined = calls_by(rt, "pm")[1]["messages"][-1]["content"]
    assert combined.startswith("[runtime_error] dev-1 finished sub-task t-1.1")
    assert "dev-2 could not finish sub-task t-1.2 (llm_error)" in combined


def test_qa_sends_bugs_straight_to_the_developer(tmp_path):
    rt, team = make([delegate(("qa", "test the calculator")), delegate(("dev-1", "add() returns a-b"), call_id="d2"),
                     say("fixed add()"), say("all tests pass"), say("Shipped.")], tmp_path)
    team.assign("build a calculator")

    assert [c["agent_id"] for c in rt.chat_calls] == ["pm", "qa", "dev-1", "qa", "pm"]
    assert [e[1:3] for e in task_events(rt)] == [("t-1.1.1", "dev-1"), ("t-1.1", "qa"), ("t-1", "pm")]


# --- waiting in line ---------------------------------------------------------------------


def wait_until(condition, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition never held")


def gates(ref, **conditions):
    """A run_python fake that blocks until a condition on the team holds, picked by its `code`.

    Threads are scheduled however the OS likes; gates pin down the order these tests need.
    """
    def run(args):
        wait_until(lambda: conditions[args["code"]](ref["team"]))
        return ok("ready")
    return run


def test_waiting_on_someone_who_waits_on_you_is_refused(tmp_path):
    rt, team = make([delegate(("qa", "test my code")), delegate(("dev-1", "fix the bug"), call_id="d2"),
                     say("add() is wrong: it subtracts"), say("fixed after QA's report")], tmp_path)
    team.direct_message("dev-1", "build add()")

    assert "dev-1 is waiting on you, directly or through a teammate" in last_message(rt, 2)
    assert "add() is wrong" in last_message(rt, 3)  # the bug report reached dev-1 as QA's result


def test_busy_teammate_takes_the_task_once_free(tmp_path):
    ref = {}
    scripts = {
        "pm": [delegate(("dev-1", "build a"), ("qa", "test b")), say("all done")],
        "dev-1": [call("run_python", {"code": "qa-in-line"}, call_id="r1"), say("a built"), say("fixed b")],
        "qa": [call("run_python", {"code": "dev-busy"}, call_id="r2"), delegate(("dev-1", "fix b"), call_id="d2"),
               say("b passes now")],
    }
    rt, team = make([], tmp_path, scripts=scripts, results={"run_python": gates(
        ref, **{"dev-busy": lambda t: "dev-1" in t._busy, "qa-in-line": lambda t: len(t._lines.get("dev-1", ()))})})
    ref["team"] = team

    assert team.assign("go").ok
    assert calls_by(rt, "dev-1")[2]["messages"][-1]["content"] == "Task from qa:\nfix b"
    assert calls_by(rt, "qa")[2]["messages"][-1]["content"].startswith("dev-1 finished sub-task t-1.2.1:\nfixed b")
    assert ("subtask", "t-1.2.1", "dev-1", True, None) in task_events(rt)
    assert all(not edges for edges in team._waits.values())  # every wait edge removed afterwards


def test_cycle_through_a_sibling_is_refused(tmp_path):
    # pm runs dev-1 and qa in parallel; dev-1 lines up for qa; qa then wants dev-1 -> cycle.
    ref = {}
    scripts = {
        "pm": [delegate(("dev-1", "build a"), ("qa", "prepare tests")), say("all done")],
        "dev-1": [call("run_python", {"code": "qa-busy"}, call_id="r1"), delegate(("qa", "test a"), call_id="d2"),
                  say("a built and tested")],
        "qa": [call("run_python", {"code": "dev-waits-on-qa"}, call_id="r2"),
               delegate(("dev-1", "explain a"), call_id="d3"), say("tests prepared"), say("a passes")],
    }
    rt, team = make([], tmp_path, scripts=scripts, results={"run_python": gates(
        ref, **{"qa-busy": lambda t: "qa" in t._busy,
                "dev-waits-on-qa": lambda t: "qa" in t._waits.get("dev-1", set())})})
    ref["team"] = team

    assert team.assign("go").ok
    assert "dev-1 is waiting on you" in calls_by(rt, "qa")[2]["messages"][-1]["content"]
    assert ("subtask", "t-1.1.1", "qa", True, None) in task_events(rt)  # dev-1's request ran after qa's own task


def test_waiting_in_line_has_a_time_limit(tmp_path):
    ref = {}
    scripts = {
        "pm": [delegate(("dev-1", "build a"), ("qa", "test b")), say("reported")],
        "dev-1": [call("run_python", {"code": "qa-gave-up"}, call_id="r1"), say("a built")],
        "qa": [call("run_python", {"code": "dev-busy"}, call_id="r2"), delegate(("dev-1", "fix b"), call_id="d2"),
               say("dev-1 never got to it")],
    }
    rt, team = make([], tmp_path, scripts=scripts, queue_timeout_s=0.2, results={"run_python": gates(
        ref, **{"dev-busy": lambda t: "dev-1" in t._busy,
                "qa-gave-up": lambda t: any(e["error_type"] == "queue_timeout" for e in ref["rt"].events)})})
    ref.update(team=team, rt=rt)

    assert team.assign("go").ok
    assert ("subtask", "t-1.2.1", "dev-1", False, "queue_timeout") in task_events(rt)
    assert "dev-1 could not finish sub-task t-1.2.1 (queue_timeout)" in calls_by(rt, "qa")[2]["messages"][-1]["content"]


def test_waiting_on_teammates_does_not_use_up_your_own_deadline(tmp_path):
    def slow_human(agent_id, request):
        time.sleep(0.3)  # longer than anyone's deadline
        return {"answer": "Postgres"}

    scripts = {
        "pm": [delegate(("dev-1", "build the db layer")),
               call(ASK_HUMAN, {"question": "Which database?"}, call_id="h"), say("Use Postgres."), say("all done")],
        "dev-1": [call(ASK_PM, {"question": "SQLite or Postgres?"}, call_id="q"), say("built on Postgres")],
    }
    rt, team = make([], tmp_path, scripts=scripts, human=slow_human, spec_overrides={"deadline_s": 0.2})
    res = team.assign("build it")

    # dev-1 waited on the PM in ask_pm and carried on; a deadline would have restarted its task.
    assert calls_by(rt, "dev-1")[1]["messages"][-1]["content"] == "Use Postgres."
    # The PM waited on dev-1 in delegate and still wrote its report.
    assert res.ok and res.output == "all done"
    assert res.duration_ms < 200
    assert task_events(rt) == [("subtask", "t-1.1", "dev-1", True, None), ("goal", "t-1", "pm", True, None)]


def test_reaches_follows_wait_edges():
    waits = {"pm": {"dev-1", "qa"}, "dev-1": {"qa"}}
    assert _reaches(waits, "pm", "qa") and _reaches(waits, "dev-1", "qa")
    assert not _reaches(waits, "qa", "dev-1")
    assert not _reaches({}, "qa", "dev-1")


def test_task_ids_count_up(tmp_path):
    rt, team = make([delegate(("dev-1", "a")), say("a done"), delegate(("qa", "check"), call_id="d2"),
                     say("checked"), say("done"), say("second goal")], tmp_path)
    team.assign("first")
    team.assign("second")
    assert [e[1] for e in task_events(rt)] == ["t-1.1", "t-1.2", "t-1", "t-2"]


# --- asking the PM -----------------------------------------------------------------------


def test_developer_question_is_answered_by_the_pm(tmp_path):
    rt, team = make([delegate(("dev-1", "start the server")), call(ASK_PM, {"question": "Which port?"}, call_id="q"),
                     say("Use 8080."), say("server runs on 8080"), say("done")], tmp_path)
    team.assign("build the server")

    assert [c["agent_id"] for c in rt.chat_calls] == ["pm", "dev-1", "pm", "dev-1", "pm"]
    consult = rt.chat_calls[2]
    assert consult["task_id"] == "t-1.1"
    prompt = consult["messages"][-1]["content"]
    assert prompt.startswith("dev-1 is blocked on t-1.1 and asks you:\nWhich port?")
    assert "Their task:\nTask from pm:\nstart the server" in prompt
    assert "The overall goal:\nbuild the server" in prompt
    assert last_message(rt, 3) == "Use 8080."
    assert [e[0] for e in task_events(rt)] == ["subtask", "goal"]  # a question is not a task


@pytest.mark.parametrize("answer", ["I'll merge your branch once dev-2 finishes.", "I'll merge your branch."])
def test_pm_can_answer_with_a_commitment_during_delegation(tmp_path, answer):
    rt, team = make([delegate(("dev-1", "build the API")), call(ASK_PM, {"question": "Who will merge?"}),
                     say(answer), say("API ready"), say("Delivered")], tmp_path, goal_policy=GoalPolicy())
    assert team.assign("build").ok
    assert last_message(rt, 3) == answer and len(rt.chat_calls) == 5
    assert f"You answered: {answer}" in last_message(rt, 4)


@pytest.mark.parametrize("supplement", [False, True])
def test_pm_consultation_outside_delegation_can_answer_on_last_call(tmp_path, supplement):
    answer = "I'll test your code."
    replies = [call(ASK_PM, {"question": "Who tests?"})] + ([say("")] if supplement else []) + [say(answer), say("ok")]
    rt, team = make(replies, tmp_path, spec_overrides={"finalize_steps": 1, "final_response_retries": 1})
    team.members["pm"].agent.spec.max_steps = 1
    assert team.direct_message("dev-1", "implement").ok
    assert last_message(rt, -1) == answer


def test_pm_answers_a_question_with_its_plan_in_view(tmp_path):
    scripts = {
        "pm": [delegate(("dev-1", "write parser.py; call load_config()"),
                        ("dev-2", "write config.py with load_config(path)")),
               say("It takes a path."), say("all done")],
        "dev-1": [call(ASK_PM, {"question": "What does load_config take?"}, call_id="q"), say("parser done")],
        "dev-2": [say("config done")],
    }
    rt, team = make([], tmp_path, scripts=scripts)
    team.assign("build a parser")

    consult = calls_by(rt, "pm")[1]["messages"]  # a copy of the PM's own conversation, then the question
    assert [m["role"] for m in consult] == ["system", "user", "assistant", "tool", "user"]
    assert consult[1]["content"] == "build a parser"
    assert "load_config(path)" in consult[2]["tool_calls"][0]["function"]["arguments"]  # dev-2's brief
    assert consult[3] == {"role": "tool", "tool_call_id": "d1", "content": NO_RESULT_YET}
    assert consult[4]["content"].startswith("dev-1 is blocked on t-1.1 and asks you:")


def test_answers_given_while_delegating_reach_the_pms_own_task(tmp_path):
    rt, team = make([delegate(("dev-1", "start the server")), call(ASK_PM, {"question": "Which port?"}, call_id="q"),
                     say("Use 8080."), say("server runs on 8080"), say("done")], tmp_path)
    team.assign("build the server")

    result = calls_by(rt, "pm")[-1]["messages"][-1]["content"]
    assert result.endswith("While they worked, you answered these questions:\n"
                           "- dev-1 asked: Which port?\n  You answered: Use 8080.")
    # The side run is not stored on its own: the delegation result already carries it.
    assert [m["role"] for m in team.members["pm"].history] == ["user", "assistant", "tool", "assistant"]


def test_a_later_question_sees_the_earlier_answers(tmp_path):
    rt, team = make([delegate(("dev-1", "build the api")),
                     call(ASK_PM, {"question": "JSON or YAML?"}, call_id="q1"), say("JSON."),
                     call(ASK_PM, {"question": "Tabs or spaces?"}, call_id="q2"), say("Spaces."),
                     say("api built"), say("done")], tmp_path)
    team.assign("build it")

    second = calls_by(rt, "pm")[2]["messages"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "tool", "user", "assistant", "user"]
    assert "JSON or YAML?" in second[4]["content"] and second[5]["content"] == "JSON."
    assert "Tabs or spaces?" in second[6]["content"]
    assert calls_by(rt, "pm")[-1]["messages"][-1]["content"].count("You answered:") == 2


def test_question_outside_a_delegation_is_answered_from_the_pms_history(tmp_path):
    rt, team = make([call(ASK_PM, {"question": "Which port?"}, call_id="q"), say("Use 8080."), say("ok")], tmp_path)
    team.direct_message("dev-1", "start the server")

    assert [m["role"] for m in calls_by(rt, "pm")[0]["messages"]] == ["system", "user"]
    assert [m["role"] for m in team.members["pm"].history] == ["user", "assistant"]  # nothing else carries it


def test_fork_gives_every_call_still_in_flight_a_placeholder_reply():
    asked = {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}
    conversation = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}, asked,
                    {"role": "tool", "tool_call_id": "a", "content": "done"}]
    fork = _fork(conversation)

    assert fork[:3] == conversation[1:]  # the system message is dropped, the rest is kept
    assert fork[3:] == [{"role": "tool", "tool_call_id": c, "content": NO_RESULT_YET} for c in ("b", "c")]
    assert len(conversation) == 4  # the original is untouched
    assert _fork([{"role": "user", "content": "hi"}]) == [{"role": "user", "content": "hi"}]


def test_pm_asks_the_human_when_it_cannot_decide(tmp_path):
    asked = []
    rt, team = make([delegate(("dev-1", "build the db layer")),
                     call(ASK_PM, {"question": "SQLite or Postgres?"}, call_id="q"),
                     call(ASK_HUMAN, {"question": "Which database should we use?"}, call_id="h"),
                     say("Use Postgres."), say("built on Postgres"), say("done")],
                    tmp_path, human=lambda aid, req: asked.append((aid, req.prompt)) or {"answer": "Postgres"})
    team.assign("build the app")

    assert asked == [("pm", "Which database should we use?")]
    assert last_message(rt, 4) == "Use Postgres."


def test_pm_cannot_delegate_while_answering_a_question(tmp_path):
    rt, team = make([delegate(("dev-1", "x")), call(ASK_PM, {"question": "?"}, call_id="q"),
                     delegate(("dev-2", "y"), call_id="d2"), say("Just do x."), say("did x"), say("done")], tmp_path)
    team.assign("go")

    assert "You are answering a teammate's question" in last_message(rt, 3)
    assert "dev-2" not in {c["agent_id"] for c in rt.chat_calls}


def test_ask_pm_needs_a_question(tmp_path):
    rt, team = make([call(ASK_PM, {}, call_id="q"), say("ok")], tmp_path)
    team.direct_message("dev-1", "go")
    assert last_message(rt, 1).startswith("[invalid_args] `ask_pm` needs")


def test_questions_show_up_in_the_group(tmp_path):
    seen = []
    rt, team = make([call(ASK_PM, {"question": "Which port?"}, call_id="q"), say("Use 8080."), say("ok")],
                    tmp_path, on_message=lambda who, text: seen.append((who, text)))
    team.direct_message("dev-1", "start the server")
    assert seen == [("dev-1", "@pm Which port?"), ("pm", "Use 8080.")]


# --- failures ----------------------------------------------------------------------------


def test_failed_subtask_is_retried_once_with_the_failure(tmp_path):
    rt, team = make([delegate(("dev-1", "a")), RuntimeError("api down"), say("done on retry"), say("all good")],
                    tmp_path)
    assert team.assign("go").ok
    assert "A previous attempt failed (llm_error)" in last_message(rt, 2)
    assert task_events(rt)[0] == ("subtask", "t-1.1", "dev-1", True, None)
    # The retry ran in the same workspace; the work is saved once, after it finished.
    assert [t for a, t, name, _ in git_log(rt) if a == "dev-1" and name == "git_submit"] == ["t-1.1"]
    assert last_message(rt, 3).endswith(SAVED)


def test_subtask_that_keeps_failing_is_reported_to_the_delegator(tmp_path):
    rt, team = make([delegate(("dev-1", "a")), RuntimeError("x"), RuntimeError("y"), say("I will tell the human")],
                    tmp_path)
    assert team.assign("go").ok
    assert last_message(rt, 3).startswith("[runtime_error] dev-1 could not finish sub-task t-1.1 (llm_error)")
    assert task_events(rt) == [("subtask", "t-1.1", "dev-1", False, "llm_error"), ("goal", "t-1", "pm", True, None)]
    # Unfinished work stays off the branch, so nobody merges it, and the delegator is told.
    assert ("dev-1", "git_submit") not in {(a, name) for a, _, name, _ in git_log(rt)}
    assert last_message(rt, 3).endswith("dev-1's changes from this task were not saved to its branch.")


@pytest.mark.parametrize("stop, kept", [("max_steps", True), ("deadline", True), ("stuck", False),
                                        ("crash", False), ("llm_error", False)])
def test_finished_or_out_of_budget_work_is_saved(stop, kept):
    def result(ok, reason):
        return RunResult(ok, reason, "", 0, 0, {})

    assert _keeps_work(result(True, "final_answer"))
    assert _keeps_work(result(False, stop)) == kept


@pytest.mark.parametrize("fingerprint, kept", [("read:no_progress", True), ("write:no_progress", True),
                                               ("run_tests:runtime_error:abcd1234", False), (None, False)])
def test_loop_stuck_work_is_saved_but_other_stuck_is_not(fingerprint, kept):
    # Rejected loop calls never ran, so the workspace still holds the last successful edits.
    res = RunResult(False, "stuck", "", 0, 0, {}, error_fingerprint=fingerprint)
    assert _keeps_work(res) == kept


def test_subtask_out_of_steps_is_saved_and_not_retried(tmp_path):
    rt, team = make([delegate(("dev-1", "a")), call("read_file", {"path": "x"}), say("reporting")],
                    tmp_path, spec_overrides={"max_steps": 1})
    team.members["pm"].agent.spec.max_steps = 5
    team.assign("go")
    assert task_events(rt)[0] == ("subtask", "t-1.1", "dev-1", False, "max_steps")
    assert len(calls_by(rt, "dev-1")) == 1  # no second attempt
    assert [t for a, t, name, _ in git_log(rt) if a == "dev-1" and name == "git_submit"] == ["t-1.1"]
    assert "dev-1 ran out of steps before finishing" in last_message(rt, 2)


def test_subtask_ending_in_intent_keeps_work_and_records_interruption(tmp_path):
    rt, team = make([delegate(("dev-1", "edit")), call("write_file", {"path": "draft"}),
                     say("Let me fix the script."), say("Partial delivery")],
                    tmp_path, goal_policy=GoalPolicy(recovery_rounds=1), spec_overrides={"finalize_steps": 1})
    team.members["dev-1"].agent.spec.max_steps = 2
    assert team.assign("go").ok
    assert task_events(rt)[0] == ("subtask", "t-1.1", "dev-1", False, "max_steps")
    assert team._budgets["t-1"].interrupted == {"dev-1"}
    assert [t for a, t, name, _ in git_log(rt) if a == "dev-1" and name == "git_submit"] == ["t-1.1"]
    assert "dev-1 ran out of steps" in last_message(rt, 3)


def test_intent_at_step_cap_recovers_and_delivers(tmp_path):
    rt, team = make([call("read_file", {"path": "a"}), say("Let me start by revising the draft."),
                     call("write_file", {"path": "draft", "content": "done"}), say("Saved draft")],
                    tmp_path, goal_policy=GoalPolicy(recovery_rounds=1, final_response_calls=1),
                    spec_overrides={"max_steps": 2, "finalize_steps": 1, "final_response_retries": 1})
    result = team.assign("write")
    assert result.ok and result.output.startswith("Saved draft")
    assert [a["stop_reason"] for a in result.attempts] == ["max_steps", "final_answer"]
    assert team._budgets["t-1"].final_calls == 0
    assert [name for name, _, _ in own_calls(rt)] == ["read_file", "write_file"]


def test_stalled_local_final_gets_one_verification_round(tmp_path):
    scan = [call("read_file", {"path": p}) for p in "ababaa"]
    rt, team = make(scan + [say("Summary")] + scan + [say("Verified")], tmp_path,
                    goal_policy=GoalPolicy(recovery_rounds=2, recovery_calls=7),
                    spec_overrides={"max_steps": 7, "finalize_steps": 1, "context_chars": 16000})
    result = team.assign("review")
    assert result.ok and result.output.startswith("Verified") and len(result.attempts) == 2
    assert result.attempts[0]["ok"] and result.attempts[0]["forced_final"]
    assert "If every requirement is already satisfied" in last_message(rt, 7)
    assert team._budgets["t-1"].recoveries == 1
    data = team._goal_records["t-1"]
    assert not team._can_recover(data, data["segments"][0])


@pytest.mark.parametrize("clean", [True, False])
def test_clean_local_final_and_stalled_shared_final_do_not_recover(tmp_path, clean):
    paths = "abcdef" if clean else "ababaa"
    rt, team = make([call("read_file", {"path": p}) for p in paths] + [say("Verified")], tmp_path,
                    goal_policy=GoalPolicy(max_model_calls=30 if clean else 7, reserve_calls=0, recovery_rounds=1),
                    spec_overrides={"max_steps": 7 if clean else 20, "finalize_steps": 1, "context_chars": 16000})
    result = team.assign("review")
    assert result.ok and not result.forced_final and len(result.attempts) == 1
    assert rt.chat_calls[-1]["tools"] is None and team._budgets["t-1"].recoveries == 0


def test_editorial_signoff_routes_to_unattended_human_then_continues(tmp_path):
    prose = ("1. Which detector?\n2. Live test?\n3. Which campus?\n4. Target length?\n\n"
             "My instinct is a broad category. But I'd like your sign-off before I brief the team.")
    rt, team = make([say(prose), call(ASK_HUMAN, {"question": "Which scope?"}),
                     call("write_file", {"path": "report.md", "content": "report"}), say("Saved report.md")],
                    tmp_path, goal_policy=GoalPolicy())
    result = team.assign("investigate")
    assert result.ok and result.steps == 4
    assert "use ask_human now" in last_message(rt, 1) and last_message(rt, 2) == NO_HUMAN
    assert [name for name, _, _ in own_calls(rt)] == ["write_file"]


def test_crash_costs_one_task_not_the_session(tmp_path):
    rt, team = make([delegate(("dev-1", "a")), say("dev-1 crashed, reporting")], tmp_path)

    def boom(*args, **kwargs):
        raise KeyError("bug in A")

    team.members["dev-1"].agent.run = boom
    assert team.assign("go").ok
    assert task_events(rt)[0] == ("subtask", "t-1.1", "dev-1", False, "crash")
    assert "Crashed: KeyError" in last_message(rt, 1)
    assert team._busy == set()  # the crashed developer is free again


# --- humans ------------------------------------------------------------------------------


def test_approval_is_asked_from_inside_a_delegation(tmp_path):
    asked = []
    rt, team = make([delegate(("qa", "push it")), call("git_push", call_id="p"), say("pushed"), say("done")],
                    tmp_path, human=lambda aid, req: asked.append((aid, req.tool)) or {"approved": True})
    team.assign("ship it")

    assert asked == [("qa", "git_push")]
    assert own_calls(rt) == [("git_push", {}, True)]


def test_unattended_runs_decline_critical_actions(tmp_path):
    rt, team = make([call("git_push", call_id="p"), say("ok")], tmp_path)
    team.direct_message("qa", "push")
    assert own_calls(rt) == []
    assert "declined" in last_message(rt, 1) and "Unattended run" in last_message(rt, 1)


def test_unattended_runs_answer_the_pm_with_no_human(tmp_path):
    rt, team = make([call(ASK_HUMAN, {"question": "Which branch?"}, call_id="q"), say("ok")], tmp_path)
    team.direct_message("pm", "push")
    assert last_message(rt, 1) == NO_HUMAN


def test_broken_human_handler_counts_as_no(tmp_path):
    def broken(aid, req):
        raise RuntimeError("terminal closed")

    rt, team = make([call("git_push", call_id="p"), say("ok")], tmp_path, human=broken)
    assert team.direct_message("qa", "push").ok
    assert own_calls(rt) == []


# --- chats -------------------------------------------------------------------------------


def test_group_message_goes_to_the_mentioned_agent_or_the_lead(tmp_path):
    rt, team = make([say("dev here"), say("pm here")], tmp_path)
    team.group_message("@dev-1 status?")
    team.group_message("what next?")

    assert [c["agent_id"] for c in rt.chat_calls] == ["dev-1", "pm"]
    assert team.group == [("human", "@dev-1 status?"), ("dev-1", "dev here"),
                          ("human", "what next?"), ("pm", "pm here")]


def test_group_transcript_is_given_as_context(tmp_path):
    rt, team = make([say("hello"), say("dev-1 said hello")], tmp_path)
    team.group_message("@dev-1 hi")
    team.group_message("what did the developer say?")

    prompt = last_message(rt, 1)
    assert "Group chat so far:\nhuman: @dev-1 hi\ndev-1: hello" in prompt
    assert prompt.endswith("New message in the group chat from the human:\nwhat did the developer say?")


def test_delegation_traffic_shows_up_in_the_group(tmp_path):
    seen = []
    rt, team = make([delegate(("dev-1", "write fib.py")), say("fib.py written"), say("All done.")],
                    tmp_path, on_message=lambda who, text: seen.append((who, text)))
    team.group_message("build fib")

    assert seen == [("human", "build fib"), ("pm", "@dev-1 write fib.py"),
                    ("dev-1", f"fib.py written\n\n{SAVED}"), ("pm", "All done.")]


def test_direct_messages_keep_the_agents_history(tmp_path):
    rt, team = make([say("Noted: blue."), say("You said blue.")], tmp_path)
    team.direct_message("dev-1", "my favourite colour is blue")
    team.direct_message("dev-1", "what is my favourite colour?")

    assert [m["role"] for m in rt.chat_calls[1]["messages"]] == ["system", "user", "assistant", "user"]
    assert team.group == []  # private stays private
    with pytest.raises(ValueError, match="no agent"):
        team.direct_message("nobody", "hi")


def test_agent_remembers_delegated_work_in_private_chat(tmp_path):
    rt, team = make([delegate(("dev-1", "write fib.py")), say("fib.py written"), say("done"),
                     say("I wrote fib.py")], tmp_path)
    team.assign("build fib")
    team.direct_message("dev-1", "what did you just do?")

    assert "Task from pm:\nwrite fib.py" in [m["content"] for m in rt.chat_calls[3]["messages"]]


# --- the team repository -----------------------------------------------------------------


def test_every_task_starts_from_main_and_its_work_is_saved_to_the_agents_branch(tmp_path):
    rt, team = make([delegate(("dev-1", "write fib.py\nwith tests")), say("fib.py written"), say("All done.")],
                    tmp_path)
    team.assign("Build fib")

    assert git_log(rt) == [
        ("pm", "t-1", "git_sync", {}),
        ("pm", "t-1", "git_submit", {"message": "t-1: hand off to dev-1"}),  # so dev-1 can merge it
        ("dev-1", "t-1.1", "git_sync", {}),
        ("dev-1", "t-1.1", "git_merge", {"branch": "pm"}),  # it starts from what the PM handed over
        ("dev-1", "t-1.1", "git_submit", {"message": "t-1.1: write fib.py"}),
        ("pm", "t-1", "git_submit", {"message": "t-1: Build fib"}),
    ]
    assert last_message(rt, 2).endswith(SAVED)  # the delegator learns which branch to merge


def test_parallel_developers_save_to_their_own_branches(tmp_path):
    scripts = {"pm": [delegate(("dev-1", "words"), ("dev-2", "chars")), say("done")],
               "dev-1": [say("words done")], "dev-2": [say("chars done")]}
    rt, team = make([], tmp_path, scripts=scripts)
    team.assign("Build textstats")

    saves = {(agent, task) for agent, task, name, _ in git_log(rt) if name == "git_submit"}
    assert saves == {("pm", "t-1"), ("dev-1", "t-1.1"), ("dev-2", "t-1.2")}
    reply = calls_by(rt, "pm")[1]["messages"][-1]["content"]
    assert 'git_merge(branch="dev-1")' in reply and 'git_merge(branch="dev-2")' in reply


def test_a_goal_is_committed_under_the_humans_words(tmp_path):
    rt, team = make([say("README added")], tmp_path)
    team.group_message("@dev-1 add a README")
    assert git_log(rt)[-1] == ("dev-1", "t-1", "git_submit", {"message": "t-1: @dev-1 add a README"})
    assert team.group[-1] == ("dev-1", "README added")  # the human is not told about branches


def test_an_agent_hears_when_main_could_not_be_brought_in(tmp_path):
    conflict = fail("runtime_error", "Merge undone because of conflicts in: fib.py")
    rt, team = make([say("ok")], tmp_path, results={"git_sync": conflict})
    team.direct_message("dev-1", "add memoisation")

    assert last_message(rt, 0) == ("add memoisation\n\nNote: main could not be brought into your branch "
                                   "(runtime_error): Merge undone because of conflicts in: fib.py")


def test_an_agent_hears_when_the_delegators_branch_could_not_be_merged(tmp_path):
    conflict = fail("runtime_error", "Merge undone because of conflicts in: fib.py")
    rt, team = make([delegate(("dev-1", "fix fib")), say("fixed"), say("done")], tmp_path,
                    results={"git_merge": conflict})
    team.assign("Fix fib")

    assert last_message(rt, 1) == ("Task from pm:\nfix fib\n\nNote: pm's branch could not be merged into "
                                   "yours (runtime_error): Merge undone because of conflicts in: fib.py")


def test_the_delegator_hears_when_work_could_not_be_saved(tmp_path):
    rt, team = make([delegate(("dev-1", "write fib.py")), say("fib.py written"), say("done")], tmp_path,
                    results={"git_submit": fail("runtime_error", "push rejected")})
    team.assign("Build fib")

    reply = last_message(rt, 2)
    assert reply.startswith("Your work could not be saved to your branch before they started")
    assert reply.endswith("dev-1's work could not be saved to the team repository (runtime_error): push rejected")


def test_a_runtime_without_the_git_tools_is_refused(tmp_path):
    rt = FakeRuntime([], tools=[t for t in ALL_TOOLS if t != "git_submit"], root=tmp_path)
    with pytest.raises(ValueError, match="git_submit"):
        Team(rt)


def test_commit_messages_are_one_short_line():
    assert _commit_message("t-1.2", "\n  Write words.py\nwith tests") == "t-1.2: Write words.py"
    assert len(_commit_message("t-1", "x" * 200)) == 73  # 72 and an ellipsis
    assert _commit_message("t-1", "  ") == "t-1: work"


# --- sessions ----------------------------------------------------------------------------


def test_new_session_starts_every_agent_with_no_history(tmp_path):
    rt, team = make([delegate(("dev-1", "write fib.py")), say("fib.py written"), say("All done."),
                     delegate(("dev-1", "write a poem"), call_id="d2"), say("poem written"), say("Done again.")],
                    tmp_path)
    team.assign("Build fib")
    team.new_session()
    team.assign("Write a poem")

    pm, dev = calls_by(rt, "pm")[2], calls_by(rt, "dev-1")[1]  # each one's first call of the second goal
    assert [m["role"] for m in pm["messages"]] == ["system", "user"]
    assert [m["role"] for m in dev["messages"]] == ["system", "user"]
    assert pm["messages"][-1]["content"] == "Write a poem"
    assert set(team._texts) == {"t-2", "t-2.1"}  # the first goal's briefs are gone too


def test_new_session_is_refused_while_a_task_is_running(tmp_path):
    ref, refused = {}, []

    def mid_task(args):
        try:
            ref["team"].new_session()
        except RuntimeError as exc:
            refused.append(str(exc))
        return ok("ran")

    rt, team = make([call("run_python", {"code": "x"}, call_id="r1"), say("done")], tmp_path,
                    results={"run_python": mid_task})
    ref["team"] = team
    res = team.direct_message("dev-1", "go")

    assert refused == ["dev-1 still working; start a new session only between tasks"]
    assert res.ok and team.members["dev-1"].history  # the running task was left alone
    team.new_session()  # fine once it has finished
    assert team.members["dev-1"].history == []


def test_new_session_clears_the_group_chat(tmp_path):
    rt, team = make([say("hello"), say("hi again")], tmp_path)
    team.group_message("first topic")
    team.new_session()
    team.group_message("second topic")

    assert "Group chat so far" not in last_message(rt, 1)
    assert team.group == [("human", "second topic"), ("pm", "hi again")]


def test_task_ids_keep_counting_across_sessions(tmp_path):
    rt, team = make([say("a"), say("b")], tmp_path)
    team.assign("one")
    team.new_session()
    team.assign("two")

    assert [e[1] for e in task_events(rt)] == ["t-1", "t-2"]


# --- setup and helpers -------------------------------------------------------------------


def test_spec_overrides_apply_to_every_agent(tmp_path):
    _, team = make([], tmp_path, spec_overrides={"temperature": 0.2, "deadline_s": 300})
    assert {m.agent.spec.temperature for m in team.members.values()} == {0.2}
    assert {m.agent.spec.deadline_s for m in team.members.values()} == {300}


def test_bad_team_setup_fails_fast(tmp_path):
    with pytest.raises(ValueError, match="lead"):
        make([], tmp_path, lead="boss")
    with pytest.raises(ValueError, match="dots"):
        make([], tmp_path, id_prefix="t.1")
    with pytest.raises(ValueError, match="at least one developer"):
        software_team(devs=0)


def test_recent_history_never_starts_with_an_orphaned_tool_reply():
    history = [{"role": "user", "content": "1"}, {"role": "assistant", "content": "", "tool_calls": []},
               {"role": "tool", "tool_call_id": "a", "content": "x"}, {"role": "assistant", "content": "a"},
               {"role": "user", "content": "2"}, {"role": "assistant", "content": "b"}]
    assert _recent(history, 3) == history[4:]
    assert _recent(history, 10) == history
    assert _recent(history[:4], 2) == [history[0], history[3]]  # the brief and the final answer


def test_recent_keeps_the_brief_and_last_steps_of_a_task_longer_than_the_limit():
    def step(i):
        return [{"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": f"out {i}"}]

    old = [{"role": "user", "content": "old task"}, {"role": "assistant", "content": "old answer"}]
    brief, answer = {"role": "user", "content": "long task"}, {"role": "assistant", "content": "done"}
    task = [brief, *(m for i in range(5) for m in step(i)), answer]  # 12 messages

    assert _recent(old + task, 6) == [brief, *step(3), *step(4), answer]
    assert _recent(old + task, 5) == [brief, *step(4), answer]  # a cut on a tool reply moves to the next assistant
    assert _recent(old + task[:-1], 4) == [brief, *step(4)]  # a task that stopped without an answer


def test_agent_still_remembers_a_task_longer_than_the_history_limit(tmp_path):
    steps = [call("run_python", {"code": str(i)}, call_id=f"r{i}") for i in range(4)]
    rt, team = make([*steps, say("built the parser"), say("it was the parser")], tmp_path, history_limit=4)
    team.direct_message("dev-1", "build the parser")  # 10 messages, over the limit of 4
    team.direct_message("dev-1", "what did you build?")

    sent = rt.chat_calls[-1]["messages"]
    assert sent[1] == {"role": "user", "content": "build the parser"}
    assert sent[-2]["content"] == "built the parser"
    assert len(team.members["dev-1"].history) <= 4


def test_cli_commands(tmp_path, capsys):
    rt, team = make([say("private reply"), say("group reply")], tmp_path)
    assert handle(team, "/agents")
    assert handle(team, "/dm dev-1 hello")
    assert handle(team, "/dm nobody hi")
    assert handle(team, "/nope")
    assert handle(team, "hello team")
    assert handle(team, "/quit") is False

    out = capsys.readouterr().out
    assert "pm (lead)" in out
    assert "dev-1 (private)> private reply" in out
    assert "usage: /dm" in out and "unknown command /nope" in out
    assert [c["agent_id"] for c in rt.chat_calls] == ["dev-1", "pm"]
