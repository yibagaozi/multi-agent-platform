"""The agent loop running on module B's real runtime.

Tools, sandboxes, the event log and chat()'s request/response handling are all B's real
code. Only the HTTP call to the model is replaced, so these run offline and free.
"""

import copy
import json

import pytest

import runtime
from orchestrator import ASK_HUMAN, DEFAULT_APPROVAL_TOOLS, Agent, AgentSpec, Team
from runtime import config, llm


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_ROOT", tmp_path / "sandboxes")
    monkeypatch.setattr(config, "EVENT_LOG", tmp_path / "events.jsonl")


class FakeModelAPI:
    """Replays scripted assistant messages and records every request body sent."""

    def __init__(self, monkeypatch, replies):
        self._replies = list(replies)
        self.requests: list[dict] = []
        monkeypatch.setattr(llm._session, "post", self._post)

    def _post(self, url, **kwargs):
        # Copy: the body holds the loop's live messages list, which keeps growing.
        self.requests.append(copy.deepcopy(kwargs["json"]))
        data = {"choices": [{"message": self._replies.pop(0)}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
        return _Response(data)


class _Response:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def text(content):
    return {"role": "assistant", "content": content}


def calls(*specs):
    """specs: (call_id, tool_name, args) where args is a dict or a raw JSON string."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": cid, "type": "function",
             "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
            for cid, name, args in specs
        ],
    }


def agent(**spec_kw):
    return Agent(AgentSpec(agent_id="coder-1", system_prompt="You write code.", **spec_kw), runtime)


def workspace():
    return config.SANDBOX_ROOT / "coder-1" / "workspace"


def events():
    if not config.EVENT_LOG.exists():
        return []
    return [json.loads(line) for line in config.EVENT_LOG.read_text(encoding="utf-8").splitlines()]


def assert_well_formed(messages):
    """Every tool_call id must be answered by a tool message before the next assistant turn."""
    pending = set()
    for m in messages:
        if m["role"] == "assistant":
            assert not pending, f"unanswered tool calls: {pending}"
            pending = {c["id"] for c in m.get("tool_calls", [])}
            for c in m.get("tool_calls", []):
                json.loads(c["function"]["arguments"])  # must be a JSON string
        elif m["role"] == "tool":
            pending.discard(m["tool_call_id"])


def test_default_approval_list_matches_runtime_critical_tools():
    critical = {s["function"]["name"] for s in runtime.list_tools() if s["critical"]}
    assert critical == DEFAULT_APPROVAL_TOOLS


def test_write_and_run_a_script_end_to_end(monkeypatch):
    api = FakeModelAPI(monkeypatch, [
        calls(("c1", "write_file", {"path": "hello.py", "content": "print('hi')"})),
        calls(("c2", "run_python", {"path": "hello.py"})),
        text("Done: hello.py prints hi."),
    ])
    res = agent().run("t-1", "Write hello.py and run it.")

    assert res.ok and res.output == "Done: hello.py prints hi."
    assert (workspace() / "hello.py").read_text() == "print('hi')"
    last_request = api.requests[-1]
    assert last_request["messages"][-1] == {"role": "tool", "tool_call_id": "c2", "content": "hi\n"}
    for body in api.requests:
        assert_well_formed(body["messages"])
    sent_tools = [t["function"]["name"] for t in api.requests[0]["tools"]]
    assert ASK_HUMAN in sent_tools and "write_file" in sent_tools
    assert res.usage == {"prompt_tokens": 21, "completion_tokens": 9}

    logged = [(e["kind"], e["name"], e["ok"]) for e in events()]
    assert [k for k, _, _ in logged] == ["llm", "tool", "llm", "tool", "llm"]
    assert all(e["agent_id"] == "coder-1" and e["task_id"] == "t-1" for e in events())


def test_tool_subset_is_what_the_model_sees(monkeypatch):
    api = FakeModelAPI(monkeypatch, [text("ok")])
    agent(tools=["read_file", "list_dir"]).run("t-1", "look around")

    assert [t["function"]["name"] for t in api.requests[0]["tools"]] == ["read_file", "list_dir", ASK_HUMAN]
    assert all("critical" not in t for t in api.requests[0]["tools"])  # B strips its own flag


def test_git_push_pauses_before_reaching_runtime(monkeypatch):
    api = FakeModelAPI(monkeypatch, [calls(("p1", "git_push", {})), text("Not pushing.")])
    a = agent()
    res = a.run("t-1", "push your work")

    assert res.waiting_for_human and res.suspension.request.tool == "git_push"
    assert [e["kind"] for e in events()] == ["llm"]  # no failed needs_approval event logged

    done = a.resume(res.suspension, approved=False, answer="no remote configured yet")
    assert done.ok
    assert "declined" in api.requests[1]["messages"][-1]["content"]
    assert "no remote configured yet" in api.requests[1]["messages"][-1]["content"]


def test_ask_human_round_trip(monkeypatch):
    api = FakeModelAPI(monkeypatch, [
        calls(("q1", ASK_HUMAN, {"question": "Which file name should I use?"})),
        calls(("c1", "write_file", {"path": "notes.md", "content": "# Notes"})),
        text("Created notes.md."),
    ])
    a = agent()
    res = a.run("t-1", "Make a notes file.")
    assert res.waiting_for_human and res.output == "Which file name should I use?"

    done = a.resume(res.suspension, answer="notes.md")
    assert done.ok and (workspace() / "notes.md").exists()
    assert api.requests[1]["messages"][-1] == {"role": "tool", "tool_call_id": "q1", "content": "notes.md"}


def test_runtime_errors_reach_the_model_with_their_type(monkeypatch):
    api = FakeModelAPI(monkeypatch, [
        calls(("c1", "write_file", {"path": "../../escape.txt", "content": "x"}),
              ("c2", "write_file", {"file": "a.py"}),
              ("c3", "read_file", {"path": "missing.md"})),
        text("gave up"),
    ])
    agent().run("t-1", "go")

    replies = {m["tool_call_id"]: m["content"] for m in api.requests[1]["messages"] if m["role"] == "tool"}
    assert replies["c1"].startswith("[permission_denied]")
    assert replies["c2"].startswith("[invalid_args]")
    assert replies["c3"].startswith("[not_found]")
    assert not (config.SANDBOX_ROOT.parent / "escape.txt").exists()


def test_team_delegates_shares_files_and_logs_tasks(monkeypatch):
    api = FakeModelAPI(monkeypatch, [
        calls(("d1", "delegate", {"assignments": [{"agent": "dev-1",
                                                   "task": "Write hello.py and share it with pm."}]})),
        calls(("c1", "write_file", {"path": "hello.py", "content": "print('hi')"}),
              ("c2", "share_file", {"path": "hello.py", "to_agent": "pm"})),
        text("Wrote hello.py and shared it."),
        text("Done: dev-1 wrote hello.py."),
    ])
    team = Team(runtime, id_prefix="t")
    res = team.assign("Get a hello script written.")

    assert res.ok
    delegate_reply = api.requests[3]["messages"][-1]["content"]
    assert delegate_reply.startswith("dev-1 finished sub-task t-1.1")
    assert delegate_reply.endswith("Files shared back with you: inbox/dev-1/hello.py")
    assert (config.SANDBOX_ROOT / "pm" / "workspace" / "inbox" / "dev-1" / "hello.py").exists()

    tasks = [(e["name"], e["task_id"], e["agent_id"], e["ok"]) for e in events() if e["kind"] == "task"]
    assert tasks == [("subtask", "t-1.1", "dev-1", True), ("goal", "t-1", "pm", True)]
    goal = [e for e in events() if e["kind"] == "task"][-1]
    assert goal["ts"].endswith("Z") and goal["duration_ms"] >= 0
    assert goal["tokens"] == {"prompt_tokens": 14, "completion_tokens": 6}  # the PM's own two calls


def test_malformed_tool_arguments_currently_end_the_run(monkeypatch):
    # B's chat() json.loads the arguments, so one truncated JSON string raises there and
    # the whole run stops. Flip this test once B reports it as a tool error instead.
    FakeModelAPI(monkeypatch, [calls(("c1", "write_file", '{"path": "a.py", "content": "x'))])
    res = agent().run("t-1", "go")

    assert res.stop_reason == "llm_error" and "JSONDecodeError" in res.output
