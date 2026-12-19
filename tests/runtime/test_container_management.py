"""Compose grouping and cleanup ownership boundaries, without a Docker daemon."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from runtime import config, sandbox
from scripts.cleanup_sandbox_containers import owned_stopped


def test_compose_keeps_the_team_together_and_preserves_sandbox_settings(tmp_path, monkeypatch):
    root = tmp_path / "sandboxes"
    root.mkdir()
    monkeypatch.setattr(config, "SANDBOX_ROOT", root)
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    calls = []
    monkeypatch.setattr(sandbox, "_docker", lambda *a, **k: calls.append(a))
    for agent in ("lead", "member1", "member2", "member3"):
        info = SimpleNamespace(agent_id=agent, workspace_dir=root / agent / "workspace")
        sandbox._create_container(info, sandbox._container(agent))
    manifest = root / "compose.json"
    definition = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(definition["services"]) == {"lead", "member1", "member2", "member3"}
    assert len({call[2] for call in calls}) == 1
    assert definition["name"].startswith("multi-agent-platform-")
    for agent, service in definition["services"].items():
        assert service["container_name"] == sandbox._container(agent)
        assert service["network_mode"] == "none"
        assert service["environment"] == {"HOME": "/tmp"}
        assert service["volumes"] == [
            {"type": "bind", "source": str(root / agent / "workspace"), "target": "/workspace"},
            {"type": "bind", "source": str(root / "team.git"), "target": "/team.git"},
        ]
    assert all(call[:2] == ("compose", "--project-name") for call in calls)
    assert all(call[3:8] == ("--file", str(manifest), "up", "--detach", "--no-deps") for call in calls)


def container(project):
    root = project / ".evaluation" / "chat-123" / "workspace"
    digest = hashlib.sha1(str(root).encode()).hexdigest()[:8]
    return {"name": f"agent-{digest}-lead", "image": "multi-agent-sandbox", "state": "exited",
            "mounts": [{"type": "bind", "source": str(root / "lead" / "workspace"), "target": "/workspace"},
                       {"type": "bind", "source": str(root / "team.git"), "target": "/team.git"}]}


def test_cleanup_accepts_only_verified_stopped_sandbox(tmp_path):
    assert owned_stopped(container(tmp_path), tmp_path)


@pytest.mark.parametrize("state", ["running", "paused", "restarting", "created", "dead"])
def test_cleanup_preserves_non_exited_containers(tmp_path, state):
    candidate = container(tmp_path)
    candidate["state"] = state
    assert not owned_stopped(candidate, tmp_path)


def test_cleanup_preserves_other_projects_even_with_same_image(tmp_path):
    assert not owned_stopped(container(tmp_path / "other-project"), tmp_path / "this-project")
    assert not owned_stopped(container(tmp_path / "this-project-copy"), tmp_path / "this-project")


@pytest.mark.parametrize("change", ["image", "hash", "role", "team", "missing_mount", "extra_mount"])
def test_cleanup_refuses_inconsistent_ownership(tmp_path, change):
    candidate = container(tmp_path)
    if change == "image":
        candidate["image"] = "kindest/node:v1.36.4"
    elif change == "hash":
        candidate["name"] = "agent-00000000-lead"
    elif change == "role":
        candidate["name"] += "-other"
    elif change == "team":
        candidate["mounts"][1]["source"] = str(tmp_path.parent / "team.git")
    elif change == "missing_mount":
        candidate["mounts"].pop()
    else:
        candidate["mounts"].append({"type": "bind", "source": str(tmp_path.parent), "target": "/extra"})
    assert not owned_stopped(candidate, tmp_path)


def test_sigterm_removes_this_process_containers_before_exiting(monkeypatch):
    handlers, removed, exits = {}, [], []
    monkeypatch.setattr(sandbox.signal, 'signal', lambda sig, handler: handlers.__setitem__(sig, handler))
    monkeypatch.setattr(sandbox, '_remove_containers', lambda: removed.append(True))
    monkeypatch.setattr(sandbox.os, '_exit', exits.append)
    sandbox.remove_containers_on_terminate()
    handlers[sandbox.signal.SIGTERM](sandbox.signal.SIGTERM, None)
    assert removed == [True] and exits == [128 + sandbox.signal.SIGTERM]


@pytest.mark.parametrize("image, expected", [
    ("multi-agent-sandbox:2", True), ("multi-agent-sandbox:dev-2.1", True),
    ("multi-agent-sandbox-safe", False), ("other/multi-agent-sandbox:2", False),
    ("multi-agent-sandbox:", False),
])
def test_cleanup_matches_only_sandbox_repository(tmp_path, image, expected):
    assert owned_stopped({**container(tmp_path), "image": image}, tmp_path) is expected


NO_IMAGE = SimpleNamespace(returncode=1, stderr="Error response from daemon: No such image: x")


def test_missing_default_image_is_built_with_git_trusting_the_mounts(monkeypatch):
    builds = []

    def run(command, **kwargs):
        if command[1:3] == ["image", "inspect"]:
            return NO_IMAGE
        builds.append((command, kwargs["input"]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(config, "SANDBOX_IMAGE", config.DEFAULT_SANDBOX_IMAGE)
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    sandbox.ensure_image()
    assert builds == [(["docker", "build", "--tag", "multi-agent-sandbox:2", "-"], sandbox.DOCKERFILE.read_text())]
    assert 'git config --system --add safe.directory "*"' in builds[0][1]


def test_stopped_docker_is_not_reported_as_a_missing_image(monkeypatch):
    def run(command, **kwargs):
        assert command[1] != "build"
        return SimpleNamespace(returncode=1, stderr="Cannot connect to the Docker daemon")

    monkeypatch.setattr(config, "SANDBOX_IMAGE", "course/custom:v1")
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="unavailable: Cannot connect"):
        sandbox.ensure_image()


@pytest.mark.parametrize("image, missing", [
    ("multi-agent-sandbox:2", False), ("course/custom:v1", False), ("course/custom:v1", True),
])
def test_prebuilt_or_custom_image_never_builds(monkeypatch, image, missing):
    def run(command, **kwargs):
        assert command == ["docker", "image", "inspect", image]
        return NO_IMAGE if missing else SimpleNamespace(returncode=0)

    monkeypatch.setattr(config, "SANDBOX_IMAGE", image)
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    if missing:
        with pytest.raises(RuntimeError, match="Sandbox image missing: course/custom:v1"):
            sandbox.ensure_image()
    else:
        sandbox.ensure_image()


def test_image_build_error_includes_docker_diagnostic(monkeypatch):
    def run(command, **kwargs):
        if command[1] == "build":
            raise sandbox.subprocess.CalledProcessError(1, command, stderr="base image unavailable")
        return NO_IMAGE

    monkeypatch.setattr(config, "SANDBOX_IMAGE", config.DEFAULT_SANDBOX_IMAGE)
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="multi-agent-sandbox:2.*base image unavailable"):
        sandbox.ensure_image()
