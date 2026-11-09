"""Tests for the runtime module. Network calls are replaced with fakes."""

import json

import pytest

import runtime
from runtime import config, llm


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_ROOT", tmp_path / "sandboxes")
    monkeypatch.setattr(config, "EVENT_LOG", tmp_path / "events.jsonl")


def run(name, approved=False, timeout_s=60, **args):
    return runtime.execute_tool("alice", "t-1", name, args, timeout_s, approved)


def test_file_roundtrip():
    assert run("write_file", path="notes/a.md", content="hello world").ok
    assert run("update_file", path="notes/a.md", old="world", new="team").ok
    assert run("read_file", path="notes/a.md").output == "hello team"
    assert run("list_dir").output == "notes/"


@pytest.mark.parametrize("name, args, expected", [
    ("read_file", {"path": "missing.md"}, "not_found"),
    ("read_file", {"path": "../../secret.txt"}, "permission_denied"),
    ("read_file", {}, "invalid_args"),
    ("no_such_tool", {}, "invalid_args"),
    ("delete_file", {"path": "a.md"}, "needs_approval"),
    ("run_python", {"code": "1 / 0"}, "runtime_error"),
])
def test_error_types(name, args, expected):
    assert run(name, **args).error_type == expected


def test_critical_tool_runs_once_approved():
    run("write_file", path="a.md", content="x")
    assert run("delete_file", approved=True, path="a.md").ok
    assert run("list_dir").output == ""


def test_run_python_and_timeout():
    assert run("run_python", code="print(6 * 7)").output.strip() == "42"
    run("write_file", path="echo.py", content="import sys; print(sys.argv[1])")
    assert run("run_python", path="echo.py", args=["hi"]).output.strip() == "hi"
    assert run("run_python", timeout_s=1, code="import time; time.sleep(5)").error_type == "timeout"


def test_run_tests():
    run("write_file", path="test_ok.py", content="def test_ok():\n    assert True\n")
    assert "1 passed" in run("run_tests").output


def test_git_commit_stays_in_workspace():
    run("write_file", path="a.md", content="x")
    assert run("git_commit", message="first").ok
    assert (runtime.create_sandbox("alice").workspace_dir / ".git").is_dir()
    assert run("git_push").error_type == "needs_approval"


def test_share_file():
    bob = runtime.create_sandbox("bob")
    run("write_file", path="report.md", content="done")
    assert run("share_file", path="report.md", to_agent="bob").ok
    assert (bob.workspace_dir / "inbox/alice/report.md").read_text() == "done"
    assert run("share_file", path="report.md", to_agent="nobody").error_type == "not_found"


def test_reset_keeps_memory():
    box = runtime.create_sandbox("alice")
    (box.memory_dir / "lessons.json").write_text("[]")
    run("write_file", path="a.md", content="x")
    runtime.reset_all()
    assert run("list_dir").output == ""
    assert (box.memory_dir / "lessons.json").exists()
    runtime.reset_all(keep_memory=False)
    assert not (box.memory_dir / "lessons.json").exists()


def test_events_are_logged_and_published():
    seen = []
    runtime.subscribe(seen.append)
    run("read_file", path="missing.md")
    event = json.loads(config.EVENT_LOG.read_text().splitlines()[-1])
    assert event == seen[-1]
    assert (event["kind"], event["name"], event["error_type"]) == ("tool", "read_file", "not_found")
    assert (event["agent_id"], event["task_id"]) == ("alice", "t-1")


def test_tool_schemas():
    tools = {t["function"]["name"]: t for t in runtime.list_tools()}
    assert len(tools) == 12
    assert [name for name, t in tools.items() if t["critical"]] == ["delete_file", "git_push"]
    params = tools["run_python"]["function"]["parameters"]
    assert params["required"] == []
    assert params["properties"]["args"]["type"] == "array"


def test_chat_parses_tool_calls(monkeypatch):
    call = {"id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a.md"}'}}
    reply = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

    class FakeResponse:
        def raise_for_status(self): pass
        def json(self): return reply

    sent = {}
    monkeypatch.setattr(llm._session, "post", lambda url, **kw: sent.update(kw) or FakeResponse())
    response = runtime.chat([{"role": "user", "content": "hi"}], tools=runtime.list_tools())

    assert response.tool_calls == [{"id": "c1", "name": "read_file", "args": {"path": "a.md"}}]
    assert response.usage == {"prompt_tokens": 10, "completion_tokens": 5}
    assert all("critical" not in t for t in sent["json"]["tools"])
