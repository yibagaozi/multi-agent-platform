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
