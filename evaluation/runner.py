"""Scenario process isolation and paired memory-retrieval experiments."""

import json
import hashlib
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from memory.store import snapshot_memory

from .config import load_suite
from .environment import read_env_file
from .metrics import summarize
from .recording import write_json
from .report import generate_report

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def run_suite(suite_path: str | Path, *, out: str | Path = ".evaluation/runs",
              memory_root: str | Path = ".evaluation/memory", human="interactive",
              memory="on", mode="live", sandbox="docker", judge="on", consolidate="on",
              workspace_root: str | Path | None = None, env_file: str | Path | None = None,
              parallel: bool = False, profile='standard', network=None) -> Path:
    suite = load_suite(suite_path)
    from .profiles import apply_profile
    suite = apply_profile(suite, profile, network)
    environment = read_env_file(env_file) if env_file else {}
    if mode == "offline" and sandbox != "local":
        raise ValueError("Offline regression requires --sandbox local")
    if parallel and human == "interactive":
        raise ValueError("Parallel scenarios need --human unattended: they cannot share one terminal")
    run_id = "run-" + uuid.uuid4().hex[:16]
    directory = Path(out).resolve() / run_id
    directory.mkdir(parents=True, exist_ok=False)
    memory_root = Path(memory_root).resolve()
    # Do not nest executable Git repositories inside arbitrarily deep report paths.
    # Git for Windows has a hard GIT_DIR length limit even with core.longpaths=true.
    workspace_root = Path(workspace_root or PROJECT_ROOT / ".evaluation/workspaces").resolve()
    # The seed is saved before learning. Reports never include API credentials.
    snapshot_memory(memory_root, directory / "initial_memory")
    settings = {"run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat(),
                "mode": mode, "human": human, "memory": memory, "sandbox": sandbox,
                "judge": judge, "consolidate": consolidate,
                "profile": profile, "network": network or 'scenario-config',
                "workspace_root": str(workspace_root),
                "scenario_ids": [s["id"] for s in suite["scenarios"]]}
    write_json(directory / "run.json", settings)
    write_json(directory / "suite.json", suite)
    running = []  # parallel workers, waited for after all have started
    for scene in suite["scenarios"]:
        scene_dir = directory / "scenarios" / scene["id"]
        scene_dir.mkdir(parents=True)
        job = {**settings, "scene": scene, "directory": str(scene_dir),
               "memory_root": str(memory_root)}
        job_path = scene_dir / "job.json"
        write_json(job_path, job)
        scene_hash = hashlib.sha256(scene["id"].encode()).hexdigest()[:8]
        sandbox_path = workspace_root / run_id / scene_hash
        env = dict({**os.environ, **environment}, SANDBOX_ROOT=str(sandbox_path),
                   EVENT_LOG=str(scene_dir / "runtime-events.jsonl"), SANDBOX_MODE=sandbox,
                   PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        if os.name == "nt":
            # Nested comparison/run directories exceed Git for Windows' default path
            # limit. Scope this override to the worker, preserving any caller overrides.
            count = int(env.get("GIT_CONFIG_COUNT", "0"))
            env[f"GIT_CONFIG_KEY_{count}"] = "core.longpaths"
            env[f"GIT_CONFIG_VALUE_{count}"] = "true"
            env["GIT_CONFIG_COUNT"] = str(count + 1)
        command = [sys.executable, "-m", "evaluation.worker", "--job", str(job_path)]
        if parallel:
            # Each worker has its own sandbox root, containers and logs, so scenarios can overlap.
            running.append((scene, scene_dir, subprocess.Popen(command, cwd=PROJECT_ROOT, env=env)))
            continue
        try:
            # Inherit stdin/stdout: parallel requests are serialized by Team's human lock.
            finished = subprocess.run(command, cwd=PROJECT_ROOT, env=env)
            reason = f"Worker exited with code {finished.returncode}"
        except KeyboardInterrupt:
            reason = "Worker interrupted by user"
            _missing_result(scene_dir, scene, reason)
            # Do not silently continue into more API work after an interruption.
            for pending in suite["scenarios"][suite["scenarios"].index(scene) + 1:]:
                pending_dir = directory / "scenarios" / pending["id"]
                pending_dir.mkdir(parents=True, exist_ok=True)
                _missing_result(pending_dir, pending, "Run interrupted before scenario")
            break
        except OSError as exc:
            reason = str(exc)
        _missing_result(scene_dir, scene, reason)
    try:
        for scene, scene_dir, worker in running:
            _missing_result(scene_dir, scene, f"Worker exited with code {worker.wait()}")
    except KeyboardInterrupt:
        for scene, scene_dir, worker in running:
            worker.terminate()
            worker.wait()
            _missing_result(scene_dir, scene, "Worker interrupted by user")
    settings["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_json(directory / "run.json", settings)
    snapshot_memory(memory_root, directory / "final_memory")
    generate_report(directory)
    return directory


def _missing_result(directory, scene, reason):
    path = directory / "result.json"
    if path.exists():
        # A killed worker can leave a partial result: retain it and add missing goals.
        result = json.loads(path.read_text(encoding="utf-8"))
        if result.get("status") != "running":
            return
    else:
        result = {"scenario_id": scene["id"], "records": []}
    from .worker import blocked_records
    completed = {r["task_key"] for r in result["records"] if r["kind"] == "goal"}
    result["records"].extend(r for r in blocked_records(scene, reason) if r["task_key"] not in completed)
    result.update(status="blocked", error=reason, summary=summarize(result["records"]))
    write_json(path, result)


def compare_suite(suite_path, *, out=".evaluation/comparisons", memory_root=".evaluation/memory", **options):
    directory = Path(out).resolve() / ("comparison-" + uuid.uuid4().hex[:16])
    seed = directory / "seed"
    snapshot_memory(memory_root, seed)
    runs = {}
    for setting in ("off", "on"):
        isolated_memory = directory / f"memory-{setting}"
        snapshot_memory(seed, isolated_memory)
        runs[setting] = run_suite(suite_path, out=directory, memory_root=isolated_memory,
                                  memory=setting, **options)
    reports = {key: json.loads((path / "report.json").read_text(encoding="utf-8"))
               for key, path in runs.items()}
    result = {"runs": {key: str(value) for key, value in runs.items()},
              "summaries": {key: value["summary"] for key, value in reports.items()},
              "note": "Both arms start with the same memory snapshot and preserve intra-scenario history. Only long-term retrieval is disabled in the off arm. Human replies, search results and model sampling may differ; inspect traces before attributing causality."}
    paired = {}
    for arm, report in reports.items():
        for scene in report["scenarios"]:
            for row in scene.get("records", []):
                if row["kind"] == "goal":
                    key = scene["scenario_id"] + "/" + row["task_key"]
                    paired.setdefault(key, {})[arm] = {
                        "execution_ok": row["execution_ok"], "acceptance_status": row["acceptance_status"],
                        "wall_ms": row["wall_ms"]}
    result["paired_goals"] = paired
    write_json(directory / "comparison.json", result)
    (directory / "comparison.md").write_text(
        "# Memory retrieval comparison\n\n" + result["note"] + "\n\n"
        + "\n".join(f"- {key}: [{path.name}]({path.name}/report.md)" for key, path in runs.items())
        + "\n", encoding="utf-8")
    return directory
