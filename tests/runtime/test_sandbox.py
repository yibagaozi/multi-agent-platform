"""Tests for the sandboxes and the team repository, run in local mode and, when Docker is up, in containers."""

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

import runtime
from runtime import config, sandbox


def docker_ready() -> bool:
    return shutil.which("docker") is not None and \
        subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not docker_ready(), reason="Docker is not running")


@pytest.fixture(autouse=True, params=["local", pytest.param("docker", marks=needs_docker)])
def mode(request, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_MODE", request.param)
    monkeypatch.setattr(config, "SANDBOX_ROOT", tmp_path / "sandboxes")
    monkeypatch.setattr(config, "EVENT_LOG", tmp_path / "events.jsonl")
    yield request.param
    for workspace in config.SANDBOX_ROOT.glob("*/workspace"):
        runtime.destroy_sandbox(workspace.parent.name)


def call(agent, tool, approved=False, timeout_s=60, **args):
    return runtime.execute_tool(agent, "t-1", tool, args, timeout_s, approved)


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def workspace(agent):
    return runtime.create_sandbox(agent).workspace_dir


def test_agents_exchange_code_through_the_team_repository():
    call("dev-1", "write_file", path="add.py", content="def add(a, b):\n    return a + b\n")
    call("dev-1", "write_file", path="test_add.py", content="from add import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    call("dev-2", "write_file", path="mul.py", content="def mul(a, b):\n    return a * b\n")
    call("dev-2", "write_file", path="test_mul.py", content="from mul import mul\n\ndef test_mul():\n    assert mul(2, 3) == 6\n")
    assert call("dev-1", "git_submit", message="Add add").ok
    assert call("dev-2", "git_submit", message="Add mul").ok

    assert call("qa", "git_merge", branch="dev-1").ok
    assert call("qa", "git_merge", branch="dev-2").ok
    assert "2 passed" in call("qa", "run_tests").output
    assert call("qa", "git_publish").ok

    assert call("dev-1", "git_sync").ok
    assert (workspace("dev-1") / "mul.py").exists()
    # Python caches written by the test run stay out of the shared history.
    assert "__pycache__" not in git("ls-tree", "-r", "--name-only", "main", cwd=sandbox.team_repo())


def test_nested_script_and_test_paths_work_in_both_modes():
    assert call("dev-1", "write_file", path="pkg/hello.py", content="print(42)").ok
    result = call("dev-1", "run_python", path="pkg/hello.py")
    assert result.ok and result.output.strip() == "42"
    assert call("dev-1", "write_file", path="pkg/test_ok.py",
                content="def test_ok():\n    assert 2 + 2 == 4\n").ok
    result = call("dev-1", "run_tests", path="pkg")
    assert result.ok and "1 passed" in result.output

def test_conflicting_merge_is_undone_and_names_the_files():
    call("dev-1", "write_file", path="notes.md", content="from dev-1\n")
    call("dev-2", "write_file", path="notes.md", content="from dev-2\n")
    call("dev-1", "git_submit", message="Notes")
    call("dev-2", "git_submit", message="Notes")

    assert call("qa", "git_merge", branch="dev-1").ok
    result = call("qa", "git_merge", branch="dev-2")
    assert (result.error_type, "notes.md" in result.output) == ("runtime_error", True)
    assert git("status", "--porcelain", cwd=workspace("qa")) == ""
    assert (workspace("qa") / "notes.md").read_text() == "from dev-1\n"


def test_publish_refuses_when_main_has_moved_on():
    # dev-2 clones before dev-1 publishes, so its branch falls behind main.
    workspace("dev-2")
    call("dev-1", "write_file", path="a.md", content="a")
    call("dev-1", "git_submit", message="a")
    assert call("dev-1", "git_publish").ok

    call("dev-2", "write_file", path="b.md", content="b")
    call("dev-2", "git_submit", message="b")
    refused = call("dev-2", "git_publish")
    assert refused.error_type == "runtime_error" and "git_sync" in refused.output
    assert call("dev-2", "git_sync").ok
    assert call("dev-2", "git_publish").ok


def test_submit_without_changes_succeeds():
    result = call("dev-1", "git_submit", message="nothing")
    assert result.ok and "No changes" in result.output


def test_reset_all_returns_the_team_repository_to_its_initial_commit():
    call("dev-1", "write_file", path="a.md", content="a")
    call("dev-1", "git_submit", message="a")
    call("dev-1", "git_publish")
    runtime.reset_all()

    team = sandbox.team_repo()
    assert git("log", "--format=%s", "main", cwd=team).split("\n")[:-1] == ["Initial commit"]
    assert git("branch", "--format=%(refname:short)", cwd=team).split() == ["main"]
    assert call("dev-1", "list_dir").output == ""
    assert git("branch", "--show-current", cwd=workspace("dev-1")).strip() == "dev-1"


def test_push_sends_the_workspace_and_never_the_enclosing_project(tmp_path):
    # The sandboxes live inside an outer project that has its own history.
    git("init", "--quiet", "--initial-branch=main", cwd=tmp_path)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "--allow-empty", "-m", "outer project", cwd=tmp_path)
    remote = tmp_path / "remote.git"
    git("init", "--quiet", "--bare", str(remote), cwd=tmp_path)
    url = remote.as_uri()

    call("dev-1", "write_file", path="app.py", content="print('hi')\n")
    call("dev-1", "git_submit", message="Add app")
    assert call("dev-1", "git_push", approved=True, remote=url).ok
    assert git("log", "--format=%s", "main", cwd=remote).split("\n")[:-1] == ["Add app", "Initial commit"]

    # Agent code removes the repository. The push must then refuse instead of climbing upward.
    call("dev-1", "run_python", code="import shutil; shutil.rmtree('.git')")
    result = call("dev-1", "git_push", approved=True, remote=url, branch="other")
    assert result.error_type == "runtime_error"
    assert git("branch", "--format=%(refname:short)", cwd=remote).split() == ["main"]


def test_planted_hook_never_runs_on_the_host(tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "--quiet", "--bare", str(remote), cwd=tmp_path)
    marker = tmp_path / "hook-ran"
    call("dev-1", "write_file", path=".git/hooks/pre-push", content=f"#!/bin/sh\ntouch {marker}\n")
    call("dev-1", "run_python", code="import os; os.chmod('.git/hooks/pre-push', 0o755)")

    assert call("dev-1", "git_push", approved=True, remote=remote.as_uri()).ok
    assert not marker.exists()
    # A plain push from the workspace would have run it.
    git("push", "--quiet", remote.as_uri(), "HEAD:plain", cwd=workspace("dev-1"))
    assert marker.exists()


def test_api_key_never_reaches_agent_code(monkeypatch):
    monkeypatch.setenv("HKGAI_KEY", "s3cret-key")
    monkeypatch.setenv("LLM_API_KEY", "s3cret-key")
    output = call("dev-1", "run_python", code="import os; print(dict(os.environ))").output
    assert "s3cret-key" not in output


def test_files_written_by_agent_code_stay_editable_from_the_host():
    call("dev-1", "run_python", code="open('out.txt', 'w').write('one')")
    assert call("dev-1", "update_file", path="out.txt", old="one", new="two").ok
    assert call("dev-1", "read_file", path="out.txt").output == "two"


@needs_docker
def test_code_in_a_container_cannot_read_host_files(mode, tmp_path):
    if mode != "docker":
        pytest.skip("Only containers isolate agent code")
    secret = tmp_path / "secret.txt"
    secret.write_text("s3cret")
    call("bob", "write_file", path="private.md", content="bob only")
    for target in (secret, workspace("bob") / "private.md"):
        result = call("dev-1", "run_python", code=f"print(open({str(target)!r}).read())")
        assert result.error_type == "runtime_error" and "s3cret" not in result.output


@needs_docker
def test_code_in_a_container_has_no_network(mode):
    if mode != "docker":
        pytest.skip("Only containers cut the network")
    # Without network the routing table is empty. Some kernels still list idle tunnel devices.
    routes = call("dev-1", "run_python", code="print(open('/proc/net/route').read().splitlines()[1:])")
    assert routes.output.strip() == "[]"
    code = "import socket; socket.create_connection(('1.1.1.1', 80), timeout=3)"
    assert call("dev-1", "run_python", code=code).error_type == "runtime_error"


@needs_docker
def test_timeout_kills_processes_left_in_the_container(mode):
    if mode != "docker":
        pytest.skip("Only containers are restarted on timeout")
    code = "import subprocess, time; subprocess.Popen(['sleep', '120']); time.sleep(120)"
    assert call("dev-1", "run_python", timeout_s=2, code=code).error_type == "timeout"
    listing = "import os; print([open(f'/proc/{p}/cmdline').read() for p in os.listdir('/proc') if p.isdigit()])"
    assert "120" not in call("dev-1", "run_python", code=listing).output


def test_agents_starting_in_parallel_share_one_initial_commit():
    agents = [f"dev-{n}" for n in range(4)]
    with ThreadPoolExecutor() as pool:
        list(pool.map(runtime.create_sandbox, agents))
    roots = {git("rev-list", "--max-parents=0", "HEAD", cwd=workspace(agent)).strip() for agent in agents}
    assert len(roots) == 1
