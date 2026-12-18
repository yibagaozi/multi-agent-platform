"""One fresh process per scenario; all its tasks share one Team and workspace."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import threading
import copy
from pathlib import Path

from memory import MemoryStore

from .judging import aggregate, review, rule_checks, trace_evidence
from .metrics import summarize, token_totals
from .recording import Recorder, artifact_evidence, snapshot_artifacts, write_json
from .profiles import EXECUTION_PROMPT


HARNESS_PROMPT = """
Execution framework: your workspace is private, on a branch named after your agent ID. The
framework syncs main and the delegator's branch at task start and saves your work when you
delegate or finish. Use git_merge(branch="agent-id") to bring in a teammate's work.
Code you run is offline with Python 3 and pytest only: no pip install and no Node.js.
web_search and web_fetch, where you have them, still reach the web.

If you lead: first check the request for open points that would change the result and, if
there are any, ask the requester about them once with ask_human (numbered, each with your
default). Then plan briefly and hand out the work so teammates work in parallel, giving each
a self-contained brief with inputs and expected outputs. Do not redo a teammate's checks;
merge their branches, run one quick end-to-end check, then git_submit and git_publish so main
holds the deliverables, and report. Even if you wrote the deliverable yourself, before you
deliver anything with calculations or hard limits, delegate an independent check to the
teammate whose title and duties fit (a risk or research role for figures, a fact-checking or
editing role for claims and word counts, a testing role for software), using that teammate's
agent ID from your roster: recompute the numbers, recount the words, and report
discrepancies; then fix them, and in finish name each issue they reported as resolved or open.

If you were given a task: do it, check it once with the quickest meaningful test, and report.
If you were asked to check or review work, list each problem you found as its own open_issues entry.
Do not re-verify what is already verified. If something is missing, say so in your report.

Everyone: do not change the user's goal. Treat "about"/range length targets as approximate,
but a hard cap ("no more than", "at most", "up to") is strict: count every word of the capped
text except tables, including assumptions and notes, and stay 10% under. Never invent
sources or claim checks you did not run, and call finish(summary, artifacts, checks, open_issues)
when delivering with actual artifact paths, checks run, and remaining open issues.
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
                 consolidate_enabled=True, human=None, mode="live", human_mode="interactive",
                 observer=None, next_task=None) -> dict:
    # Runtime import/configuration belongs to main(), AFTER the parent sets environment.
    from orchestrator import Role, Team
    from orchestrator.team import auto_human
    from orchestrator.budget import GoalPolicy

    recorder = Recorder(directory, run_id, scene["id"])
    runtime.subscribe(recorder.event)  # Worker process exits after this scenario.
    store = MemoryStore(memory_root, scene["id"])
    if Path(memory_root).resolve().is_relative_to(runtime.config.SANDBOX_ROOT.resolve()):
        raise ValueError("Private memory must be outside executable sandboxes")
    tools = [tool["function"]["name"] for tool in runtime.list_tools()]
    members = [(member["id"], Role(
        name=member["id"], summary=member["title"],
        prompt=member["prompt"] + "\n" + HARNESS_PROMPT + EXECUTION_PROMPT
               + ('\nNetwork policy: no web tools. Use supplied local inputs; report missing evidence.'
                  if scene.get('network') == 'off' else ''),
        tools=tuple(t for t in (member.get("tools") if member.get("tools") is not None else tools)
                    if scene.get('network') != 'off' or t not in {'web_search', 'web_fetch'}),
        delegates_to=tuple(member["delegates_to"]),
        can_ask_human=member.get("can_ask_human", member["id"] == scene["lead"]),
    )) for member in scene["members"]]
    records = []
    metadata = {"scenario_id": scene["id"], "run_id": run_id, "mode": mode,
                "human_mode": human_mode, "memory_enabled": memory_enabled,
                "profile": scene.get('profile', 'legacy'), "network": scene.get('network', 'on'),
                "goal_policy": scene.get('goal_policy'),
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
    if scene.get('team_snapshot'):
        metadata['team_snapshot'] = scene['team_snapshot']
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
        def trace(event):
            recorder.trace(event)
            if observer:
                observer({'type': 'trace', **event})
            if event['event'] in {'model_request', 'human_request', 'human_reply', 'task_finish'}:
                try:
                    with progress_lock:
                        write_json(directory / 'progress.json', {k: event[k] for k in
                                   ('event', 'task_id', 'agent_id', 'step', 'closing', 'budget', 'stop_reason') if k in event})
                except OSError:
                    pass  # An optional live-status file must not suppress artifact capture.
            # Capture each child at its finish, before a later retry/delegation changes files.
            if event['event'] == 'task_finish' and event.get('kind') == 'subtask':
                target = directory / 'subtask-artifacts' / event['task_id']
                try:
                    manifests = snapshot_artifacts(runtime.config.SANDBOX_ROOT, target, event['agent_id'])
                    child_artifacts[event['task_id']] = (target, artifact_evidence(target, manifests))
                except Exception as exc:
                    child_artifacts[event['task_id']] = (target, [])
                    child_errors[event['task_id']] = str(exc)
        child_artifacts = {}
        child_errors = {}
        progress_lock = threading.Lock()
        team = Team(runtime, members=members, lead=scene["lead"], human=human or auto_human(),
                    memory=store if memory_enabled else None, on_trace=trace,
                    goal_policy=GoalPolicy(**scene['goal_policy']) if scene.get('goal_policy') is not None else None,
                    id_prefix=run_id + "-" + scene["id"], max_depth=scene.get("max_depth", 3),
                    spec_overrides=scene["spec_overrides"],
                    on_message=lambda speaker, text: observer({'type': 'message', 'speaker': speaker, 'text': text})
                    if observer else (print(f"\n[{speaker}] {text}", flush=True)
                    if human_mode == "interactive" and speaker != "human" else None))
        if scene.get('inputs'):
            from .preparation import stage_inputs
            manifest = stage_inputs(scene['inputs'], runtime, scene['lead'], directory / 'supplied-inputs')
            write_json(directory / 'input-manifest.json', manifest)
    except Exception as error:
        metadata.update(status="blocked", error=str(error))
        records.extend(blocked_records(scene, str(error)))
        persist()
        return metadata

    task_states = {}
    def tasks():
        from orchestrator.continuation import is_continue
        yield from list(scene['tasks'])
        while next_task:
            task = next_task()
            if task is None:
                break
            if task.get('action') == 'continue' or is_continue(task.get('prompt', '')):
                target = task.get('target_task_id')
                found = next((state for state in reversed(list(task_states.values()))
                              if target is None or state.get('task_id') == target), None)
                if not found:
                    if observer:
                        observer({'type': 'notice', 'text': '没有可关联的原任务；不会为“继续”创建新目标。'})
                    continue
                yield {**found['task'], '_continue': task.get('prompt') or 'Continue the unfinished work.'}
                continue
            scene['tasks'].append(task)
            write_json(directory / 'config.json', scene)
            yield task

    for task in tasks():
        recorder.stage = "execution"
        new_trace = len(recorder.traces)
        state = task_states.setdefault(task['id'], {'first_trace': new_trace,
            'started': time.monotonic(), 'task': {k: v for k, v in task.items() if k != '_continue'},
            'revisions': 0})
        first_trace, started = state['first_trace'], state['started']
        try:
            requested = [check['path'] for check in task['checks']
                         if check['type'] in {'file_exists', 'file_contains'}]
            prompt = task['prompt']
            if scene.get('inputs'):
                prompt += '\nSupplied local data is under inputs/; input-manifest.json records its initial hashes.'
            if requested:
                prompt += '\nRequired artifact paths/patterns (write a usable version early): ' + json.dumps(requested)
            if '_continue' in task:
                try:
                    result = team.continue_goal(state['task_id'], task['_continue'])
                except ValueError as exc:
                    if observer:
                        observer({'type': 'notice', 'text': str(exc)})
                    recorder.trace({'event': 'continuation_rejected', 'task_id': state.get('task_id'),
                                    'reason': str(exc)})
                    continue
                state['revisions'] += 1
            else:
                result = team.group_message(prompt, new_goal=True)
            error = None
        except Exception as exc:
            result, error = None, str(exc)
        wall_ms = int((time.monotonic() - started) * 1000)
        task_traces = recorder.traces[first_trace:]
        finished = [t for t in recorder.traces[new_trace:] if t["event"] == "task_finish"]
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
        state['task_id'] = goal['task_id']
        # Snapshot BEFORE checks, review or the following task can modify the workspace.
        snapshot_name = task['id'] + (f"--resume-{state['revisions']}" if state['revisions'] else '')
        snapshot = directory / "artifacts" / snapshot_name
        try:
            manifest = snapshot_artifacts(runtime.config.SANDBOX_ROOT, snapshot)
            artifacts = artifact_evidence(snapshot, manifest)
            snapshot_error = None
        except Exception as exc:
            artifacts, snapshot_error = [], str(exc)
        for event in finished:
            is_goal = event["kind"] == "goal"
            tid = event["task_id"]
            row_snapshot, row_artifacts = ((snapshot, artifacts) if is_goal else
                child_artifacts.get(tid, (directory / 'subtask-artifacts' / tid, [])))
            row = {"task_key": task["id"], "task_id": tid, "agent_id": event["agent_id"],
                   "kind": event["kind"], "prompt": task["prompt"] if is_goal else event["text"],
                   "execution_ok": event["execution_ok"], "stop_reason": event["stop_reason"],
                   "output": event["output"], "wall_ms": wall_ms if is_goal else event["wall_ms"],
                   "active_ms": sum(t["active_ms"] for t in task_traces
                                    if t["event"] == "agent_finish" and t["task_id"] == tid
                                    and t["agent_id"] == event["agent_id"]),
                   "artifacts": str(row_snapshot.relative_to(directory)),
                   "budget": event.get('budget'),
                   "attempts": event.get('attempts', []), "delivery": event.get('delivery', {}),
                   "human_wait_ms": int((event.get('budget') or {}).get('human_wait_seconds', 0) * 1000) if is_goal else None,
                   "acceptance_status": "unjudged", "checks": [], "review": [],
                   "consolidation": {"status": "pending", "added": []}}
            # An interruption during slow review/extraction must not erase a completed
            # execution or turn its actual failure into a generic "not started" record.
            previous = next((old for old in records if old['task_id'] == tid), None)
            if previous is not None:
                row['revisions'] = [*previous.get('revisions', []),
                                    copy.deepcopy({k: v for k, v in previous.items() if k != 'revisions'})]
                records[records.index(previous)] = row
            else:
                records.append(row)
            if is_goal and row['delivery']:
                delivery_dir = directory / 'deliveries' / snapshot_name
                write_json(delivery_dir / 'delivery.json', row['delivery'])
                (delivery_dir / 'delivery.md').write_text(row['output'], encoding='utf-8')
                row['delivery_report'] = str((delivery_dir / 'delivery.md').relative_to(directory))
            persist()
            recorder.stage = "validation"
            row["checks"] = rule_checks(task["checks"] if is_goal else [], row_snapshot,
                                        list(team.members), runtime, tid)
            if snapshot_error:
                row["checks"].append({"id": "artifact-snapshot", "status": "error", "error": snapshot_error})
            if not is_goal and (tid in child_errors or tid not in child_artifacts):
                row['checks'].append({'id': 'subtask-artifact-snapshot', 'status': 'error',
                                      'error': child_errors.get(tid, 'No child-finish snapshot available')})
            criteria = task["criteria"] if is_goal else [
                {"id": "delegated-work", "description": "The delegated brief is fulfilled with verifiable evidence; remaining limitations are explicit."}]
            evidence = [*trace_evidence(task_traces, tid, include_children=is_goal),
                        *[{"id": t["record_id"], "kind": "dialogue",
                           "text": json.dumps(t, ensure_ascii=False)}
                          for t in recorder.traces[:first_trace] if t["event"] == "human_reply"],
                        *row_artifacts,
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
                                          human_confirmed=human_mode in {"interactive", "file"}), chat=runtime.chat)
                if consolidate_enabled else {"status": "disabled", "added": []})
            persist()
        recorder.stage = "execution"
        if observer:
            observer({'type': 'task_complete', 'task_key': task['id'],
                      'records': [r for r in records if r['task_key'] == task['id']]})
    metadata["status"] = "completed"
    from runtime.web_cache import scene_cache
    metadata['web_cache'] = dict(scene_cache(runtime.config.SANDBOX_ROOT).stats)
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
        from runtime.sandbox import remove_containers_on_terminate
        remove_containers_on_terminate()  # the runner stops workers with SIGTERM on Ctrl-C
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
            compose = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, timeout=15)
            if compose.returncode:
                raise RuntimeError("Docker Compose is unavailable; sandboxes start through it.")
        if job["mode"] == "offline":
            from .offline import ScriptedRuntime
            runtime = ScriptedRuntime(runtime, job["scene"].get("offline_responses", {}))
        if job["human"] == "file":
            from .file_human import file_human
            human = file_human(directory)
        else:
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
