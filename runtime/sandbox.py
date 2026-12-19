"""Per-agent sandboxes.

Every agent has a memory folder and a workspace cloned from the shared team repository,
working on a branch named after the agent. In docker mode every agent also has a container
without network access that sees only its own workspace and the team repository, and every
command the agent runs executes inside it.
"""

import atexit
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import config
from .schema import SandboxInfo

# Generated files, and files received from other agents, never enter the team repository.
IGNORED = "__pycache__/\n.pytest_cache/\ninbox/\n"
# Environment variables holding the API key, kept away from agent code.
SECRETS = {"LLM_API_KEY", "HKGAI_KEY"}
DOCKERFILE = Path(__file__).with_name("Dockerfile")

# Containers this process started or found running, so each tool call skips the check.
_running: set[str] = set()
# Agents starting in parallel must not each create their own team repository.
_setup_lock = threading.Lock()


def create_sandbox(agent_id: str) -> SandboxInfo:
    """Create the sandbox if missing and return its paths. Safe to call repeatedly."""
    folder = root(agent_id)
    info = SandboxInfo(agent_id, folder / "workspace", folder / "memory")
    info.workspace_dir.mkdir(parents=True, exist_ok=True)
    info.memory_dir.mkdir(exist_ok=True)
    with _setup_lock:
        if not (team_repo() / "HEAD").exists():
            _init_team_repo()
        # Only an empty workspace is cloned into, so nothing the agent wrote is ever replaced.
        if not any(info.workspace_dir.iterdir()):
            _clone(info)
    if config.SANDBOX_MODE == "docker":
        _start_container(info)
    return info


def root(agent_id: str) -> Path:
    """The folder of one agent. The ID also names its container and its branch."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", agent_id):
        raise ValueError(f"Agent IDs use letters, digits, underscores and hyphens: {agent_id!r}")
    return config.SANDBOX_ROOT / agent_id


def team_repo() -> Path:
    return config.SANDBOX_ROOT / "team.git"


def memory_dir(agent_id: str) -> Path:
    path = root(agent_id) / "memory"
    path.mkdir(parents=True, exist_ok=True)
    return path


def command(agent_id: str, args: tuple[str, ...]) -> list[str]:
    """The command line that runs args inside the agent's sandbox."""
    if config.SANDBOX_MODE == "docker":
        return ["docker", "exec", "--workdir", "/workspace", _container(agent_id), *args]
    return list(args)


def python() -> str:
    """The interpreter that agent code runs with."""
    return "python" if config.SANDBOX_MODE == "docker" else sys.executable


def stop_processes(agent_id: str) -> None:
    """Kill every process left in the container, such as children of a command that timed out."""
    if config.SANDBOX_MODE == "docker":
        _docker("restart", "--time", "0", _container(agent_id))


def destroy_sandbox(agent_id: str, keep_memory: bool = True) -> None:
    if config.SANDBOX_MODE == "docker":
        subprocess.run(["docker", "rm", "--force", _container(agent_id)], capture_output=True)
        _running.discard(_container(agent_id))
    folder = root(agent_id)
    shutil.rmtree(folder / "workspace" if keep_memory else folder, ignore_errors=True)


def reset_sandbox(agent_id: str, keep_memory: bool = True) -> None:
    """Give the agent a fresh clone of the team repository."""
    folder = root(agent_id)
    _empty(folder / "workspace")
    if not keep_memory:
        _empty(folder / "memory")
    create_sandbox(agent_id)


def reset_all(keep_memory: bool = True) -> None:
    """Return the team repository to its initial commit and reset every sandbox."""
    with _setup_lock:
        _empty(team_repo())
        _init_team_repo()
    for workspace in config.SANDBOX_ROOT.glob("*/workspace"):
        reset_sandbox(workspace.parent.name, keep_memory)


def _init_team_repo() -> None:
    """A bare repository whose main branch holds one empty commit."""
    team = team_repo()
    team.mkdir(parents=True, exist_ok=True)
    _git("init", "--quiet", "--bare", "--initial-branch=main", cwd=team)
    # Name the repository: with safe.bareRepository=explicit in the user's git config, git
    # refuses a bare repository it only finds through the working directory.
    bare = ["--git-dir", str(team)]
    tree = _git(*bare, "mktree", cwd=team, input="")
    identity = ["-c", "user.name=team", "-c", "user.email=team@agents.local"]
    commit = _git(*bare, *identity, "commit-tree", tree, "-m", "Initial commit", cwd=team)
    _git(*bare, "update-ref", "refs/heads/main", commit, cwd=team)


def _clone(info: SandboxInfo) -> None:
    """Clone the team repository into the empty workspace and branch off main."""
    workspace, name = info.workspace_dir, info.agent_id
    _git("clone", "--quiet", str(team_repo()), ".", cwd=workspace)
    # Inside the container the team repository is mounted at /team.git.
    origin = "/team.git" if config.SANDBOX_MODE == "docker" else str(team_repo())
    _git("remote", "set-url", "origin", origin, cwd=workspace)
    _git("config", "user.name", name, cwd=workspace)
    _git("config", "user.email", f"{name}@agents.local", cwd=workspace)
    _git("switch", "--quiet", "--create", name, cwd=workspace)
    exclude = workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(IGNORED, encoding="utf-8")


def _container(agent_id: str) -> str:
    # The sandbox root is part of the name, so separate checkouts and test runs never share one.
    digest = hashlib.sha1(str(config.SANDBOX_ROOT).encode()).hexdigest()[:8]
    return f"agent-{digest}-{agent_id}"


def _start_container(info: SandboxInfo) -> None:
    # Compose services share one manifest; parallel agents must not overwrite it.
    with _setup_lock:
        _ensure_container(info)


def _ensure_container(info: SandboxInfo) -> None:
    name = _container(info.agent_id)
    if name in _running:
        return
    try:
        state = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                               capture_output=True, text=True)
        if state.returncode:
            _create_container(info, name)
        elif state.stdout.strip() != "true":
            _docker("start", name)
    except (OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", None) or error
        raise RuntimeError(f"Docker sandbox unavailable: {detail}. "
                           "Start Docker with Docker Compose available, or set SANDBOX_MODE=local.") from error
    _running.add(name)


def ensure_image() -> None:
    """Build the bundled image if it is missing. A custom SANDBOX_IMAGE is never built here.

    Scenario workers may call this at the same time: they build the same Dockerfile to the same
    tag, so an overlapping build repeats work at worst.
    """
    image = config.SANDBOX_IMAGE
    by_hand = f"docker build -t {image} -f runtime/Dockerfile ."
    try:
        found = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True, timeout=15)
        if found.returncode == 0:
            return
        if "no such image" not in found.stderr.lower():  # e.g. the daemon is not running
            raise RuntimeError(f"Docker sandbox unavailable: {found.stderr.strip()}")
        if image != config.DEFAULT_SANDBOX_IMAGE:
            raise RuntimeError(f"Sandbox image missing: {image}. Build or pull it first, or unset SANDBOX_IMAGE.")
        subprocess.run(["docker", "build", "--tag", image, "-"], input=DOCKERFILE.read_text(),
                       text=True, capture_output=True, check=True, timeout=600)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Timed out preparing sandbox image {image}. Build it by hand: {by_hand}") from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or str(error)).strip()
        raise RuntimeError(f"Could not build sandbox image {image}: {detail[-1500:]}") from error


def _create_container(info: SandboxInfo, name: str) -> None:
    ensure_image()
    # Running as the host user keeps files the agent creates editable from the host.
    manifest = config.SANDBOX_ROOT / "compose.json"
    project = "multi-agent-platform-" + hashlib.sha1(str(config.SANDBOX_ROOT).encode()).hexdigest()[:8]
    definition = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {
        "name": project, "services": {}}
    service = {
        "image": config.SANDBOX_IMAGE,
        "container_name": name,
        "network_mode": "none",
        "environment": {"HOME": "/tmp"},
        "working_dir": "/workspace",
        "command": ["sleep", "infinity"],
        "volumes": [
            {"type": "bind", "source": str(info.workspace_dir), "target": "/workspace"},
            {"type": "bind", "source": str(team_repo()), "target": "/team.git"},
        ],
        "labels": {"multi-agent-platform.sandbox-root": str(config.SANDBOX_ROOT)},
    }
    if hasattr(os, "getuid"):
        service["user"] = f"{os.getuid()}:{os.getgid()}"
    definition["services"][info.agent_id] = service
    manifest.write_text(json.dumps(definition, ensure_ascii=False, indent=2), encoding="utf-8")
    _docker("compose", "--project-name", project, "--file", str(manifest),
            "up", "--detach", "--no-deps", info.agent_id)


@atexit.register
def _remove_containers() -> None:
    # Containers last as long as the process that uses them. Workspaces stay on disk.
    if _running:
        subprocess.run(["docker", "rm", "--force", *_running], capture_output=True)


def remove_containers_on_terminate() -> None:
    """Make SIGTERM remove this process's containers; atexit alone does not run on it.

    Exits at once rather than raising SystemExit, which would wait for agent threads first.
    Call from the main thread of a worker process.
    """
    def terminate(signum, _frame):
        _remove_containers()
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)


def _docker(*args: str, input: str | None = None) -> None:
    subprocess.run(["docker", *args], input=input, capture_output=True, text=True, check=True)


def _git(*args: str, cwd: Path, input: str | None = None) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, input=input, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _empty(folder: Path) -> None:
    """Remove everything inside a folder but keep the folder, which a container may have mounted."""
    if not folder.exists():
        return
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
