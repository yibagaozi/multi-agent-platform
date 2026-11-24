"""One fresh process per scenario; all its tasks share one Team and workspace."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

from memory import MemoryStore

from .judging import aggregate, review, rule_checks, trace_evidence
from .metrics import summarize, token_totals
from .recording import Recorder, artifact_evidence, snapshot_artifacts, write_json


HARNESS_PROMPT = """
Execution framework: your workspace is private, on a branch named after your agent ID. The
framework syncs main and the delegator's branch at task start and saves your work when you
delegate or finish. Use git_merge(branch="agent-id") to bring in a teammate's work.
Code you run is offline with Python 3 and pytest only: no pip install and no Node.js.
web_search and web_fetch, where you have them, still reach the web.

If you lead: plan briefly, then hand out the work so teammates work in parallel, giving each
a self-contained brief with inputs and expected outputs. Do not redo a teammate's checks;
merge their branches, run one quick end-to-end check, then git_submit and git_publish so main
holds the deliverables, and report.

If you were given a task: do it, check it once with the quickest meaningful test, and report.
Do not re-verify what is already verified. If something is missing, say so in your report.

Everyone: do not change the user's goal, treat length targets as approximate, never invent
sources or claim checks you did not run, and finish with artifact paths, how to use them,
what you checked and what is left.
"""


def blocked_records(scene, reason):
    return [{"task_key": task["id"], "task_id": task["id"], "agent_id": scene["lead"],
             "kind": "goal", "prompt": task["prompt"], "execution_ok": False,
             "stop_reason": "blocked", "output": reason, "wall_ms": 0, "active_ms": 0,
             "acceptance_status": "unjudged", "checks": [], "review": []}
            for task in scene["tasks"]]


def _memory_evidence(traces, record, assessment, *, human_confirmed=True):
    tid, aid = record["task_id"], record["agent_id"]
    evidence = []
    for trace in traces:
        if trace.get("task_id") != tid or trace.get("agent_id") != aid:
            continue
        kind = None
        if trace["event"] == "tool_result" and not trace["ok"]:
            kind = "error"
        elif (human_confirmed and trace["event"] == "human_reply"
              and trace.get("kind") == "question" and trace.get("answer")):
            kind = "human"
        elif trace["event"] == "agent_finish":
            kind = "error" if not trace["ok"] else "observation"
        if kind:
            evidence.append({"id": trace["record_id"], "kind": kind,
                             "text": json.dumps(trace, ensure_ascii=False)[:12000]})
    if assessment == "passed":
        evidence.append({"id": "acceptance", "kind": "acceptance",
                         "text": json.dumps({"checks": record["checks"], "review": record["review"]},
                                            ensure_ascii=False)})
    elif record["acceptance_status"] == "failed":
        evidence.append({"id": "acceptance-failure", "kind": "error",
                         "text": json.dumps({"checks": record["checks"], "review": record["review"]},
                                            ensure_ascii=False)})
    return evidence


def run_scenario(scene: dict, runtime, directory: Path, *, run_id: str,
                 memory_root: Path, memory_enabled=True, judge_enabled=True,
                 consolidate_enabled=True, human=None, mode="live", human_mode="interactive") -> dict:
    # Runtime import/configuration belongs to main(), AFTER the parent sets environment.
    from orchestrator import Role, Team
    from orchestrator.team import auto_human

    recorder = Recorder(directory, run_id, scene["id"])
    runtime.subscribe(recorder.event)  # Worker process exits after this scenario.
    store = MemoryStore(memory_root, scene["id"])
    if Path(memory_root).resolve().is_relative_to(runtime.config.SANDBOX_ROOT.resolve()):
        raise ValueError("Private memory must be outside executable sandboxes")
    tools = [tool["function"]["name"] for tool in runtime.list_tools()]
    members = [(member["id"], Role(
        name=member["id"], summary=member["title"],
        prompt=member["prompt"] + "\n" + HARNESS_PROMPT,
        tools=tuple(member.get("tools") if member.get("tools") is not None else tools),
        delegates_to=tuple(member["delegates_to"]),
        can_ask_human=member.get("can_ask_human", member["id"] == scene["lead"]),
    )) for member in scene["members"]]
    records = []
    metadata = {"scenario_id": scene["id"], "run_id": run_id, "mode": mode,
                "human_mode": human_mode, "memory_enabled": memory_enabled,
                "model": {"name": runtime.config.LLM_MODEL if mode == "live" else "offline-script",
                          "sandbox_mode": runtime.config.SANDBOX_MODE,
                          "sandbox_root": str(runtime.config.SANDBOX_ROOT),
                          "temperature": scene["spec_overrides"].get("temperature", 0.7),
                          "max_tokens": runtime.config.LLM_MAX_TOKENS,
                          "timeout_s": runtime.config.LLM_TIMEOUT_S,
                          "review_temperature": 0, "consolidation_temperature": 0,
                          "spec_overrides": scene["spec_overrides"]},
                "status": "running", "records": records}
    metadata["memory_before"] = {aid: len(store.list(aid)) for aid, _ in members}
    write_json(directory / "config.json", scene)

    def persist():
        metadata["summary"] = summarize(records)
        # Include retries and lead consultations, without counting pause snapshots twice.
        active = {}
        for event in recorder.traces:
            if event["event"] == "agent_finish":
                aid = event["agent_id"]
                active[aid] = active.get(aid, 0) + event["active_ms"]
        metadata["summary"]["active_ms_by_agent"] = active
        metadata["tokens"] = token_totals(recorder.events)
        metadata["overhead_ms"] = {}
        for event in recorder.events:
            stage = event["stage"]
            if stage != "execution" and event.get("kind") in {"llm", "tool"}:
                metadata["overhead_ms"][stage] = (
                    metadata["overhead_ms"].get(stage, 0) + event["duration_ms"])
        metadata["memory_after"] = {aid: len(store.list(aid)) for aid, _ in members}
        write_json(directory / "result.json", metadata)

    try:
        if mode == "live" and not runtime.config.LLM_API_KEY:
            raise RuntimeError("Missing HKGAI_KEY or LLM_API_KEY; live execution not started")
        team = Team(runtime, members=members, lead=scene["lead"], human=human or auto_human(),
                    memory=store if memory_enabled else None, on_trace=recorder.trace,
                    id_prefix=run_id + "-" + scene["id"], max_depth=scene.get("max_depth", 3),
                    spec_overrides=scene["spec_overrides"],
                    on_message=lambda speaker, text: print(f"\n[{speaker}] {text}", flush=True)
                    if human_mode == "interactive" and speaker != "human" else None)
    except Exception as error:
        metadata.update(status="blocked", error=str(error))
        records.extend(blocked_records(scene, str(error)))
        persist()
        return metadata

    for task in scene["tasks"]:
        recorder.stage = "execution"
        first_trace = len(recorder.traces)
        started = time.monotonic()
        try:
            result = team.group_message(task["prompt"])
            error = None
        except Exception as exc:
            result, error = None, str(exc)
        wall_ms = int((time.monotonic() - started) * 1000)
        task_traces = recorder.traces[first_trace:]
        finished = [t for t in task_traces if t["event"] == "task_finish"]
        goal = next((t for t in finished if t["kind"] == "goal"), None)
        if goal is None:
            started_goal = next((t for t in task_traces if t["event"] == "task_start" and t["kind"] == "goal"), {})
            goal = {"task_id": started_goal.get("task_id", f"{run_id}-{task['id']}"),
                    "agent_id": scene["lead"], "kind": "goal", "text": task["prompt"],
                    "execution_ok": bool(result and result.ok),
                    "stop_reason": result.stop_reason if result else "crash",
                    "output": result.output if result else error or "No goal result",
                    "wall_ms": wall_ms, "active_ms": result.duration_ms if result else 0}
            finished.append(goal)
        # Snapshot BEFORE checks, review or the following task can modify the workspace.
        snapshot = directory / "artifacts" / task["id"]
        try:
            manifest = snapshot_artifacts(runtime.config.SANDBOX_ROOT, snapshot)
            artifacts = artifact_evidence(snapshot, manifest)
            snapshot_error = None
        except Exception as exc:
            artifacts, snapshot_error = [], str(exc)
        for event in finished:
            is_goal = event["kind"] == "goal"
            tid = event["task_id"]
            row = {"task_key": task["id"], "task_id": tid, "agent_id": event["agent_id"],
                   "kind": event["kind"], "prompt": task["prompt"] if is_goal else event["text"],
                   "execution_ok": event["execution_ok"], "stop_reason": event["stop_reason"],
                   "output": event["output"], "wall_ms": wall_ms if is_goal else event["wall_ms"],
                   "active_ms": sum(t["active_ms"] for t in task_traces
                                    if t["event"] == "agent_finish" and t["task_id"] == tid
                                    and t["agent_id"] == event["agent_id"]),
                   "artifacts": str(snapshot.relative_to(directory)),
                   "acceptance_status": "unjudged", "checks": [], "review": [],
                   "consolidation": {"status": "pending", "added": []}}
            # An interruption during slow review/extraction must not erase a completed
            # execution or turn its actual failure into a generic "not started" record.
            records.append(row)
            persist()
            recorder.stage = "validation"
            row["checks"] = rule_checks(task["checks"] if is_goal else [], snapshot,
                                        list(team.members), runtime, tid)
            if snapshot_error:
                row["checks"].append({"id": "artifact-snapshot", "status": "error", "error": snapshot_error})
            criteria = task["criteria"] if is_goal else [
                {"id": "delegated-work", "description": "The delegated brief is fulfilled with verifiable evidence; remaining limitations are explicit."}]
            evidence = [*trace_evidence(task_traces, tid, include_children=is_goal),
                        *[{"id": t["record_id"], "kind": "dialogue",
                           "text": json.dumps(t, ensure_ascii=False)}
                          for t in recorder.traces[:first_trace] if t["event"] == "human_reply"],
                        *artifacts,
                        *[{"id": c["id"], "kind": "rule", "text": json.dumps(c, ensure_ascii=False)}
                          for c in row["checks"]]]
            recorder.stage = "review"
            row["review"] = review(criteria, task=row["prompt"], evidence=evidence,
                                   chat=runtime.chat, task_id=tid, enabled=judge_enabled)
            row["acceptance_status"] = aggregate([*row["checks"], *row["review"]])
            persist()
            recorder.stage = "consolidation"
            learning_status = row["acceptance_status"] if row["execution_ok"] else "failed"
            row["consolidation"] = (store.consolidate(
                row["agent_id"], tid, acceptance=learning_status,
                evidence=_memory_evidence(task_traces, row, learning_status,
                                          human_confirmed=human_mode == "interactive"), chat=runtime.chat)
                if consolidate_enabled else {"status": "disabled", "added": []})
            persist()
        recorder.stage = "execution"
    metadata["status"] = "completed"
    persist()
    return metadata


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    args = parser.parse_args(argv)
    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    directory = Path(job["directory"])
    # Parent passes fresh SANDBOX_ROOT / EVENT_LOG before this first runtime import.
    try:
        import runtime
        from orchestrator.cli import terminal_human
        from orchestrator.team import auto_human
        if job["mode"] == "live" and runtime.config.LLM_API_KEY and runtime.config.SANDBOX_MODE == "docker":
            # Runtime's automatic image build has no timeout. Require a prebuilt image
            # here so setup failures become bounded, reviewable blocked results.
            info = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                                  capture_output=True, text=True, timeout=15)
            if info.returncode:
                raise RuntimeError("Docker is unavailable: " + info.stderr.strip())
            image = subprocess.run(["docker", "image", "inspect", runtime.config.SANDBOX_IMAGE],
                                   capture_output=True, text=True, timeout=15)
            if image.returncode:
                raise RuntimeError("Sandbox image missing. Build it first: docker build -t "
                                   + runtime.config.SANDBOX_IMAGE + " -f runtime/Dockerfile .")
        if job["mode"] == "offline":
            from .offline import ScriptedRuntime
            runtime = ScriptedRuntime(runtime, job["scene"].get("offline_responses", {}))
        human = terminal_human if job["human"] == "interactive" else auto_human()
        result = run_scenario(job["scene"], runtime, directory, run_id=job["run_id"],
                              memory_root=Path(job["memory_root"]), memory_enabled=job["memory"] == "on",
                              judge_enabled=job["judge"] == "on", consolidate_enabled=job["consolidate"] == "on",
                              human=human, mode=job["mode"], human_mode=job["human"])
    except Exception as error:
        result = {"scenario_id": job["scene"]["id"], "status": "blocked", "error": str(error),
                  "records": blocked_records(job["scene"], str(error))}
        write_json(directory / "result.json", result)
    return 0 if result["status"] == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
