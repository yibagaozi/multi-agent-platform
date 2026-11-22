"""The agent loop running on module B's real runtime.

Tools, sandboxes, the team repository, the event log and chat()'s request/response handling
are all B's real code. Only the HTTP call to the model is replaced, so these run offline and
free. Sandboxes run in local mode here; B's own tests cover the Docker containers.
"""

import copy
import json
import subprocess

import pytest

import runtime
from orchestrator import ASK_HUMAN, DEFAULT_APPROVAL_TOOLS, Agent, AgentSpec, Team
from runtime import config, llm, sandbox


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_MODE", "local")
    monkeypatch.setattr(config, "SANDBOX_ROOT", tmp_path / "sandboxes")
    monkeypatch.setattr(config, "EVENT_LOG", tmp_path / "events.jsonl")


class FakeModelAPI:
    """Streams scripted assistant messages back and records every request body sent."""

    def __init__(self, monkeypatch, replies):
        self._replies = list(replies)
        self.requests: list[dict] = []
        monkeypatch.setattr(llm._session, "post", self._post)

    def _post(self, url, **kwargs):
        # Copy: the body holds the loop's live messages list, which keeps growing.
        self.requests.append(copy.deepcopy(kwargs["json"]))
        return _Stream(self._replies.pop(0))


class _Stream:
    """A server-sent-events reply: the message as one delta, then the usage, then [DONE]."""

    def __init__(self, message):
        delta = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **call} for i, call in enumerate(message["tool_calls"])]
        self._chunks = [{"choices": [{"delta": delta}]},
                        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}]

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_lines(self, decode_unicode=False):
        return [f"data: {json.dumps(chunk)}" for chunk in self._chunks] + ["data: [DONE]"]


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


def workspace(agent_id="coder-1"):
    return config.SANDBOX_ROOT / agent_id / "workspace"


def events():
    if not config.EVENT_LOG.exists():
        return []
    return [json.loads(line) for line in config.EVENT_LOG.read_text(encoding="utf-8").splitlines()]


def team_repo(*args):
    return subprocess.run(["git", "--git-dir", str(sandbox.team_repo()), *args], capture_output=True,
                          text=True, check=True).stdout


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


def test_malformed_tool_arguments_go_back_to_the_model(monkeypatch):
    # B hands back arguments that were not valid JSON as the raw string, so the run carries on.
    api = FakeModelAPI(monkeypatch, [calls(("c1", "write_file", '{"path": "a.py", "content": "x')),
                                     calls(("c2", "write_file", {"path": "a.py", "content": "x"})),
                                     text("Wrote a.py.")])
    res = agent().run("t-1", "go")

    assert res.ok and (workspace() / "a.py").read_text() == "x"
    reply = api.requests[1]["messages"][-1]
    assert reply["tool_call_id"] == "c1" and reply["content"].startswith("[invalid_args] The arguments")
    for body in api.requests:
        assert_well_formed(body["messages"])


def test_team_moves_code_through_the_team_repository(monkeypatch):
    api = FakeModelAPI(monkeypatch, [
        calls(("d1", "delegate", {"assignments": [{"agent": "dev-1", "task": "Write add.py"}]})),
        calls(("c1", "write_file", {"path": "add.py", "content": "def add(a, b):\n    return a + b\n"})),
        text("Wrote add.py."),
        calls(("d2", "delegate", {"assignments": [{"agent": "qa", "task": "Test dev-1's add.py and publish it."}]})),
        calls(("q1", "git_merge", {"branch": "dev-1"}),
              ("q2", "write_file", {"path": "test_add.py",
                                    "content": "from add import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"})),
        calls(("q3", "run_tests", {})),
        calls(("q4", "git_submit", {"message": "Test add"}), ("q5", "git_publish", {})),
        text("1 passed; published."),
        text("add.py is on main and its test passes."),
    ])
    team = Team(runtime, id_prefix="t")
    res = team.assign("Get an add function written and tested.")

    assert res.ok
    # dev-1 never called git: the team saved its work and told the PM which branch to merge.
    after_dev = api.requests[3]["messages"][-1]["content"]
    assert after_dev.startswith("dev-1 finished sub-task t-1.1:\nWrote add.py.")
    assert after_dev.endswith('git_merge(branch="dev-1") brings it in.')
    assert "t-1.1: Write add.py" in team_repo("log", "--format=%s", "dev-1")
    qa_saw = {m["tool_call_id"]: m["content"] for m in api.requests[7]["messages"] if m["role"] == "tool"}
    assert "1 passed" in qa_saw["q3"] and qa_saw["q5"] == "Published your branch to main."
    assert team_repo("ls-tree", "-r", "--name-only", "main").split() == ["add.py", "test_add.py"]

    tasks = [(e["name"], e["task_id"], e["agent_id"], e["ok"]) for e in events() if e["kind"] == "task"]
    assert tasks == [("subtask", "t-1.1", "dev-1", True), ("subtask", "t-1.2", "qa", True),
                     ("goal", "t-1", "pm", True)]
    bookkeeping = [(e["agent_id"], e["task_id"], e["name"]) for e in events()
                   if e["kind"] == "tool" and e["name"] in ("git_sync", "git_submit")]
    assert bookkeeping[:4] == [("pm", "t-1", "git_sync"), ("pm", "t-1", "git_submit"),
                               ("dev-1", "t-1.1", "git_sync"), ("dev-1", "t-1.1", "git_submit")]
    goal = [e for e in events() if e["kind"] == "task"][-1]
    assert goal["ts"].endswith("Z") and goal["duration_ms"] >= 0
    assert goal["tokens"] == {"prompt_tokens": 21, "completion_tokens": 9}  # the PM's own three calls


def test_what_qa_publishes_reaches_the_next_task(monkeypatch):
    FakeModelAPI(monkeypatch, [
        calls(("c1", "write_file", {"path": "notes.md", "content": "v1"}),
              ("c2", "git_submit", {"message": "Add notes"}), ("c3", "git_publish", {})),
        text("Published notes.md."),
        text("I can see notes.md."),
    ])
    team = Team(runtime, id_prefix="t")
    assert team.direct_message("qa", "Publish a notes file.").ok
    assert team.direct_message("dev-1", "What is in your workspace?").ok
    assert (workspace("dev-1") / "notes.md").read_text() == "v1"  # brought in when its task began


def test_a_teammate_starts_from_the_delegators_files(monkeypatch):
    FakeModelAPI(monkeypatch, [
        calls(("c1", "write_file", {"path": "pkg/__init__.py", "content": "from .core import run\n"}),
              ("d1", "delegate", {"assignments": [{"agent": "dev-1", "task": "Write pkg/core.py"}]})),
        text("I can see pkg/__init__.py already."),
        text("Done."),
    ])
    Team(runtime, id_prefix="t").assign("Build pkg")
    # The PM never submitted or published; its file reached dev-1 through its branch.
    assert (workspace("dev-1") / "pkg" / "__init__.py").read_text() == "from .core import run\n"
