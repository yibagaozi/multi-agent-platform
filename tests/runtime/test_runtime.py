"""Tests for the runtime module. Network calls are replaced with fakes."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests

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


@pytest.mark.parametrize("path, content, counts", [
    ("report.MD", "Two words\n| A | B |\n| --- | --- |\n| 1 | 2 |\nLast line\n",
     "5 lines, 19 words, 4 words outside Markdown tables"),
    ("table.md", "A | B\n:--- | ---:\n1 | 2\n\nA | unrelated",
     "5 lines, 12 words, 3 words outside Markdown tables"),
    ("notes.txt", "one\ttwo\n\nthree", "3 lines, 3 words, 3 words outside Markdown tables"),
    ("notes.TXT", "你好世界\n下一行", "2 lines, 2 words, 2 words outside Markdown tables, 7 non-whitespace characters"),
])
def test_write_file_approximate_counts(path, content, counts):
    result = run("write_file", path=path, content=content)
    assert result.ok and result.output == f"Wrote {path}\nApproximate counts: {counts}"


def test_count_failure_preserves_successful_write(monkeypatch):
    def fail(text):
        raise ValueError("unavailable")

    monkeypatch.setattr("runtime.tools.files._counts", fail)
    result = run("write_file", path="a.md", content="one")
    assert result.ok and result.output == "Wrote a.md"
    assert run("read_file", path="a.md").output == "one"


def test_no_counts_on_code_or_failed_edits():
    assert run("write_file", path="a.py", content="x = 1").output == "Wrote a.py"
    assert run("update_file", path="a.py", old="1", new="2").output == "Wrote a.py"
    assert run("write_file", path="a.md", content="one").ok
    failed = run("update_file", path="a.md", old="absent", new="two")
    assert not failed.ok and failed.output == "File unchanged.\nEdit 1: expected 1, found 0 matches (lines: none)"


def test_long_file_is_read_in_whole_line_parts():
    lines = [f"line {i:04d} " + "x" * 80 + "\n" for i in range(1, 301)]
    assert run("write_file", path="big.py", content="".join(lines)).ok
    parts, start = [], 1
    while True:
        output = run("read_file", path="big.py", start_line=start).output
        assert len(output) <= config.OUTPUT_LIMIT and "characters omitted" not in output
        body, _, note = output.partition("\n[Lines ")
        parts.append(body)
        if not note:
            break
        start = int(note.split("start_line=")[1].split(" ")[0])
    assert "".join(parts) == "".join(lines) and len(parts) > 1


def test_container_paths_reach_the_workspace_and_root_paths_get_a_hint():
    assert run("write_file", path="/workspace/notes/a.md", content="hi").ok
    assert run("read_file", path="notes/a.md").output == "hi"
    assert run("list_dir", path="/workspace").output == "notes/"
    denied = run("read_file", path="/BRIEF.md")
    assert denied.error_type == "permission_denied" and "relative to it" in denied.output


def test_errors_show_workspace_paths_not_host_paths():
    result = run("list_dir", path="missing/dir")
    assert result.error_type == "not_found" and "'missing/dir'" in result.output
    assert str(config.SANDBOX_ROOT) not in result.output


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
    assert sent["closed"] and response.finish_reason is None


@pytest.mark.parametrize("end_marker", ["data: [DONE]", "data:[DONE]", "data: [DONE]   "])
def test_stream_stops_at_done_without_waiting_for_server_disconnect(end_marker):
    class KeptOpenResponse:
        def iter_lines(self, decode_unicode):
            yield 'data: {"choices":[{"delta":{"content":"OK"}}]}'
            yield 'data: {"choices":[],"usage":{"completion_tokens":1}}'
            yield end_marker
            raise RuntimeError("Stream was read after its logical end")

    message, usage, _ = llm._collect(KeptOpenResponse())
    assert message["content"] == "OK" and usage["completion_tokens"] == 1


def test_extra_body_fields_reach_the_request(monkeypatch):
    monkeypatch.setattr(config, "LLM_EXTRA_BODY", {"thinking": {"type": "disabled"}})
    sent = fake_stream(monkeypatch, STREAM)
    runtime.chat([{"role": "user", "content": "hi"}])
    assert sent["json"]["thinking"] == {"type": "disabled"} and sent["json"]["stream"]


def test_search_goes_through_the_system_proxy(monkeypatch):
    from runtime.tools import web
    used = {}

    class FakeDDGS:
        def __init__(self, proxy=None, timeout=None):
            used["proxy"] = proxy

        def text(self, query, max_results):
            return [{"title": "t", "href": "https://a.b", "body": query}]

    monkeypatch.setattr(web, "DDGS", FakeDDGS)
    monkeypatch.delenv("DDGS_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    assert run("web_search", query="news").output.endswith("t\nhttps://a.b\nnews")
    assert used["proxy"] == "http://127.0.0.1:7890"


@pytest.mark.parametrize("error, ok, expected", [
    ("No results found.", True, "No results. Try fewer or more general words."),
    ("ConnectError: No route to host", False, "ConnectError: No route to host"),
])
def test_empty_search_is_not_a_network_error(monkeypatch, error, ok, expected):
    from ddgs.exceptions import DDGSException
    from runtime.tools import web

    class FakeDDGS:
        def __init__(self, proxy=None, timeout=None): pass
        def text(self, query, max_results): raise DDGSException(error)

    monkeypatch.setattr(web, "DDGS", FakeDDGS)
    result = run("web_search", query="news")
    assert result.ok == ok and expected in result.output
    assert result.error_type == (None if ok else "network_error")


def test_cut_off_reply_reports_its_finish_reason(monkeypatch):
    fake_stream(monkeypatch, [{"choices": [{"delta": {}, "finish_reason": "length"}]},
                              {"choices": [], "usage": {"completion_tokens": 8192}}])
    response = runtime.chat([{"role": "user", "content": "hi"}])
    assert response.content is None and response.tool_calls == []
    assert response.finish_reason == "length"


def test_reply_that_breaks_off_midway_is_asked_once_more(monkeypatch):
    attempts = []

    class Response:
        def raise_for_status(self): pass
        def close(self): pass
        def iter_lines(self, decode_unicode):
            yield 'data: {"choices":[{"delta":{"content":"par"}}]}'
            if len(attempts) < limit:
                raise requests.ConnectionError("Read timed out.")
            yield 'data: {"choices":[{"delta":{"content":"tial"}}]}'
            yield "data: [DONE]"

    monkeypatch.setattr(llm._session, "post", lambda url, **kw: attempts.append(1) or Response())
    limit = 2
    assert runtime.chat([{"role": "user", "content": "hi"}]).content == "partial"
    attempts.clear()
    limit = 3
    with pytest.raises(requests.ConnectionError):
        runtime.chat([{"role": "user", "content": "hi"}])
    assert len(attempts) == 2


@pytest.mark.parametrize("status,transient", [(400, False), (401, False), (429, True), (504, True)])
def test_failed_call_says_whether_asking_again_could_help(monkeypatch, status, transient):
    class Response:
        status_code = status
        def raise_for_status(self): raise requests.HTTPError(f"{status}", response=self)
        def close(self): pass

    monkeypatch.setattr(llm._session, "post", lambda url, **kw: Response())
    with pytest.raises(requests.HTTPError) as info:
        runtime.chat([{"role": "user", "content": "hi"}])
    assert info.value.transient is transient


def test_timeout_is_marked_transient(monkeypatch):
    def post(url, **kw):
        raise requests.ConnectionError("Read timed out.")
    monkeypatch.setattr(llm._session, "post", post)
    with pytest.raises(requests.ConnectionError) as info:
        runtime.chat([{"role": "user", "content": "hi"}])
    assert info.value.transient is True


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
     "https://api.deepseek.com/v1", "k2", "t2_deepseek-v4-1-flash-1017_fp8_1m"),
])
def test_config_reads_both_variable_names(env, url, key, model):
    names = ["LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "HKGAI_URL", "HKGAI_KEY", "HKGAI_MODEL_NAME"]
    clean = {k: v for k, v in os.environ.items() if k not in names} | env
    code = "from runtime import config; print(config.LLM_BASE_URL, config.LLM_API_KEY, config.LLM_MODEL)"
    project = Path(__file__).parents[2]
    done = subprocess.run([sys.executable, "-c", code], cwd=project, env=clean, capture_output=True, text=True, check=True)
    assert done.stdout.split() == [url, key, model]


@pytest.mark.parametrize('extra, expected', [
    ({'prompt_tokens_details': {'cached_tokens': 6}, 'cached_tokens': 8}, 6),
    ({'cached_tokens': 0}, 0),
    ({'prompt_cache_hit_tokens': 2}, 2),
    ({'prompt_tokens_details': None, 'cached_tokens': 4}, 4),
    ({'cached_tokens': None, 'prompt_cache_hit_tokens': 5}, 5),
    ({'prompt_tokens_details': {'cached_tokens': None}}, None),
])
def test_prompt_cache_usage_reaches_event_and_response(monkeypatch, extra, expected):
    chunks = json.loads(json.dumps(STREAM))
    chunks[-1]['usage'].update(extra)
    fake_stream(monkeypatch, chunks)
    response = runtime.chat([{'role': 'user', 'content': 'hi'}])
    event = json.loads(config.EVENT_LOG.read_text().splitlines()[-1])
    usage = {'prompt_tokens': 10, 'completion_tokens': 5}
    if expected is not None:
        usage['cached_tokens'] = expected
    assert event['tokens'] == response.usage == usage


@pytest.mark.parametrize('extra, expected', [
    ({'completion_tokens_details': {'reasoning_tokens': 4}}, 4),
    ({'completion_tokens_details': {'reasoning_tokens': 0}}, 0),
    ({'reasoning_tokens': 3}, 3),
    ({'completion_tokens_details': None}, None),
    ({'completion_tokens_details': {'reasoning_tokens': -1}}, None),
])
def test_reasoning_usage_is_reported_when_the_provider_gives_it(monkeypatch, extra, expected):
    chunks = json.loads(json.dumps(STREAM))
    chunks[-1]['usage'].update(extra)
    fake_stream(monkeypatch, chunks)
    response = runtime.chat([{'role': 'user', 'content': 'hi'}])
    event = json.loads(config.EVENT_LOG.read_text().splitlines()[-1])
    assert response.usage.get('reasoning_tokens') == event['tokens'].get('reasoning_tokens') == expected


def test_stalled_request_is_not_retried_by_the_connection_pool():
    # chat() and its caller decide about asking again; stacked read retries would multiply waits.
    assert llm._retry.read == 0


def test_update_file_exact_counts_and_atomic_diagnostics():
    path = 'report.txt'
    original = 'Hello, world!\nitem item\nitem\nlast line'
    assert run('write_file', path=path, content=original).ok
    failed = run('update_file', path=path, edits=[
        {'old': 'last', 'new': 'final'}, {'old': 'item', 'new': 'row'},
        {'old': 'Hello world!', 'new': 'Hi!'}])
    assert failed.error_type == 'invalid_args'
    assert 'Edit 2: expected 1, found 3 matches (lines: 2, 2, 3)' in failed.output
    assert 'Edit 3: expected 1, found 0' in failed.output and "closest line 1: 'Hello, world!'" in failed.output
    assert not run('update_file', path=path, old='item', new='row').ok
    assert run('read_file', path=path).output == original
    assert run('update_file', path=path, old='item', new='row', count=3).ok
    assert run('read_file', path=path).output == original.replace('item', 'row')


def test_ordered_batch_reuses_prior_output_and_nonoverlapping_matches():
    schema = next(s['function'] for s in runtime.list_tools() if s['function']['name'] == 'update_file')
    assert schema['parameters']['properties']['edits']['items']['required'] == ['old', 'new']
    assert run('write_file', path='a', content='aaaaa').ok
    assert run('update_file', path='a', edits=[
        {'old': 'aa', 'new': 'bb', 'count': 2}, {'old': 'bba', 'new': 'c'}]).ok
    assert run('read_file', path='a').output == 'bbc'


@pytest.mark.parametrize('args', [
    {'old': '', 'new': 'x'}, {'old': 'a', 'new': 'a'}, {'old': 'a'},
    {'old': 'a', 'new': 'b', 'count': True}, {'old': 'a', 'new': 'b', 'count': 0},
    {'edits': []}, {'edits': [42]}, {'edits': None}, {'edits': [{'old': 'a', 'new': None}]},
    {'old': 'a', 'new': 'b', 'edits': [{'old': 'a', 'new': 'b'}]},
    {'edits': [{'old': 'a', 'new': 'b'}, {'old': 'b', 'new': 'a'}]},
])
def test_invalid_edits_never_write(args):
    assert run('write_file', path='a', content='a').ok
    assert run('update_file', path='a', **args).error_type == 'invalid_args'
    assert run('read_file', path='a').output == 'a'


def test_update_file_keeps_line_endings():
    assert run("write_file", path="crlf.txt", content="one\r\ntwo\r\nthree\r\n").ok
    assert run("update_file", path="crlf.txt", old="one\ntwo", new="1\n2").ok
    assert run("update_file", path="crlf.txt", old="2\r\nthree", new="2\r\n3").ok
    assert "b'1\\r\\n2\\r\\n3\\r\\n'" in run("run_python", code="print(open('crlf.txt','rb').read())").output


def test_update_file_error_lists_stay_short():
    assert run("write_file", path="a", content="a\n" * 10000).ok
    failed = run("update_file", path="a", edits=[{"old": "a", "new": "b"}, {"old": "missing", "new": "x"}])
    assert "19, 20, 9980 more)" in failed.output and "Edit 2: expected 1, found 0" in failed.output


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_batch_skips_unchanged_pairs_and_preserves_line_endings(newline):
    path = 'bulletin.md'
    assert run('write_file', path=path, content=newline.join(['Title', 'Cost: 50', 'Total: 50'])).ok
    reply = run('update_file', path=path, edits=[
        {'old': 'Title\r\nCost', 'new': 'Title\nCost'},
        {'old': '50', 'new': '55 each', 'count': 2},
        {'old': 'Total: 55', 'new': 'Total: 55'},
    ])
    assert reply.ok
    assert reply.output.splitlines()[0] == 'Wrote bulletin.md'
    assert 'Approximate counts: 3 lines, 7 words, 7 words outside Markdown tables' in reply.output
    for i in (1, 3):
        assert f'Edit {i} skipped: old and new are identical' in reply.output
    target = runtime.create_sandbox('alice').workspace_dir / path
    assert target.read_bytes() == newline.join(['Title', 'Cost: 55 each', 'Total: 55 each']).encode()


@pytest.mark.parametrize('extra', [
    [], [{'old': 'Title', 'new': 'Title'}],
    [{'old': 'Title', 'new': 'Draft'}, {'old': '', 'new': ''}],
    [{'old': 'Title', 'new': 'Draft'}, {'old': 'Cost', 'new': 'Sum', 'count': 2}],
    [{'old': 'Title', 'new': 'Draft'}, {'old': 'Draft', 'new': 'Title'}],
])
def test_batch_with_unchanged_pairs_still_rejects_invalid_or_empty_changes(extra):
    assert run('write_file', path='doc', content='Title\nCost').ok
    pair = {'old': 'Title\r\nCost', 'new': 'Title\nCost'}
    assert not run('update_file', path='doc', **pair).ok
    assert not run('update_file', path='doc', edits=[pair, *extra]).ok
    assert run('read_file', path='doc').output == 'Title\nCost'
