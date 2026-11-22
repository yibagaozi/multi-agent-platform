"""Tests for the runtime module. Network calls are replaced with fakes."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import runtime
from runtime import config, llm


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_MODE", "local")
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
    assert run("share_file", path="report.md", to_agent="../outside").error_type == "invalid_args"


def test_share_folder_keeps_its_structure_and_stays_out_of_commits():
    bob = runtime.create_sandbox("bob")
    run("write_file", path="pkg/a.py", content="a")
    run("write_file", path="pkg/sub/b.py", content="b")
    assert run("share_file", path="pkg", to_agent="bob").ok
    assert run("share_file", path="pkg/sub/b.py", to_agent="bob").ok
    inbox = bob.workspace_dir / "inbox/alice"
    assert (inbox / "pkg/a.py").read_text() == "a" and (inbox / "pkg/sub/b.py").read_text() == "b"
    assert not (inbox / ".git").exists()
    assert "No changes" in runtime.execute_tool("bob", "t-1", "git_submit", {"message": "x"}).output


def test_agent_ids_cannot_leave_the_sandbox_root():
    with pytest.raises(ValueError):
        runtime.create_sandbox("../escaped")
    assert runtime.execute_tool("../escaped", "t-1", "list_dir", {}).error_type == "invalid_args"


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
    assert len(tools) == 16
    assert [name for name, t in tools.items() if t["critical"]] == ["delete_file", "git_push"]
    params = tools["run_python"]["function"]["parameters"]
    assert params["required"] == []
    assert params["properties"]["args"]["type"] == "array"


STREAM = [
    {"choices": [{"delta": {"role": "assistant", "content": "Let me read it."}}]},
    {"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": '{"path": '}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"a.md"}'}}]}}]},
    {"choices": [{"delta": {"tool_calls": [
        {"index": 1, "id": "c2", "function": {"name": "list_dir", "arguments": "{}"}}]}}]},
    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
]


def fake_stream(monkeypatch, chunks):
    """Make the chat session answer with the given chunks and record what was sent."""
    class FakeResponse:
        def raise_for_status(self): pass
        def iter_lines(self, decode_unicode): return [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
        def close(self): sent["closed"] = True

    sent = {}
    monkeypatch.setattr(llm._session, "post", lambda url, **kw: sent.update(kw) or FakeResponse())
    return sent


def test_chat_rebuilds_streamed_tool_calls(monkeypatch):
    sent = fake_stream(monkeypatch, STREAM)
    response = runtime.chat([{"role": "user", "content": "hi"}], tools=runtime.list_tools())

    assert response.content == "Let me read it."
    assert response.tool_calls == [{"id": "c1", "name": "read_file", "args": {"path": "a.md"}},
                                   {"id": "c2", "name": "list_dir", "args": {}}]
    assert response.message["tool_calls"][0]["function"]["arguments"] == '{"path": "a.md"}'
    assert response.usage == {"prompt_tokens": 10, "completion_tokens": 5}
    assert sent["json"]["stream"] and sent["json"]["max_tokens"] == config.LLM_MAX_TOKENS
    assert all("critical" not in t for t in sent["json"]["tools"])
    assert sent["closed"]


@pytest.mark.parametrize("end_marker", ["data: [DONE]", "data:[DONE]", "data: [DONE]   "])
def test_stream_stops_at_done_without_waiting_for_server_disconnect(end_marker):
    class KeptOpenResponse:
        def iter_lines(self, decode_unicode):
            yield 'data: {"choices":[{"delta":{"content":"OK"}}]}'
            yield 'data: {"choices":[],"usage":{"completion_tokens":1}}'
            yield end_marker
            raise RuntimeError("Stream was read after its logical end")

    message, usage = llm._collect(KeptOpenResponse())
    assert message["content"] == "OK" and usage["completion_tokens"] == 1


def test_malformed_arguments_come_back_as_the_raw_string(monkeypatch):
    chunks = json.loads(json.dumps(STREAM))
    chunks[2]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] = '"a.md'
    fake_stream(monkeypatch, chunks)
    broken = runtime.chat([{"role": "user", "content": "hi"}]).tool_calls[0]
    assert broken["args"] == '{"path": "a.md'
    assert runtime.execute_tool("alice", "t-1", broken["name"], broken["args"]).error_type == "invalid_args"


def test_failing_subscriber_does_not_break_the_call():
    runtime.subscribe(lambda event: 1 / 0)
    try:
        assert run("list_dir").ok
    finally:
        runtime.events._subscribers.pop()


def test_long_output_keeps_both_ends():
    output = run("run_python", code="print('head' + 'x' * 20000 + 'tail')").output
    assert output.startswith("head") and output.rstrip().endswith("tail")
    assert "characters omitted" in output and len(output) < config.OUTPUT_LIMIT + 100


@pytest.mark.parametrize("env, url, key, model", [
    ({"HKGAI_URL": "https://api1.hkgai.net/", "HKGAI_KEY": "k1", "HKGAI_MODEL_NAME": "m1"},
     "https://api1.hkgai.net/v1", "k1", "m1"),
    ({"LLM_BASE_URL": "https://api.deepseek.com", "LLM_API_KEY": "k2", "HKGAI_KEY": "k1"},
     "https://api.deepseek.com/v1", "k2", "t2_hkgai-v3_fp8_1m_e7"),
])
def test_config_reads_both_variable_names(env, url, key, model):
    names = ["LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "HKGAI_URL", "HKGAI_KEY", "HKGAI_MODEL_NAME"]
    clean = {k: v for k, v in os.environ.items() if k not in names} | env
    code = "from runtime import config; print(config.LLM_BASE_URL, config.LLM_API_KEY, config.LLM_MODEL)"
    project = Path(__file__).parents[2]
    done = subprocess.run([sys.executable, "-c", code], cwd=project, env=clean, capture_output=True, text=True, check=True)
    assert done.stdout.split() == [url, key, model]
