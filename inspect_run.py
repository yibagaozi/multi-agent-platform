"""Summarise an evaluation run: task outcomes, tool use, loops and stalls, per scenario.

Run from the project root, during or after a run:
    python3 inspect_run.py                          the newest run under .evaluation/runs
    python3 inspect_run.py .evaluation/runs/<id>    a given run
"""

import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

LOOP_AT = 3


def main() -> None:
    run = Path(sys.argv[1]) if len(sys.argv) > 1 else max(Path(".evaluation/runs").glob("run-*"),
                                                          key=lambda p: p.stat().st_mtime)
    print(f"Run {run.name}")
    for scene in sorted((run / "scenarios").iterdir()):
        trace = scene / "trace.jsonl"
        events = [json.loads(line) for line in trace.open(encoding="utf-8")] if trace.exists() else []
        print(f"\n######## {scene.name}  {len(events)} trace events")
        if events:
            tasks(scene, events)
            timing(scene, events)
            tools(events)
            loops(events)
            people(events)


def tasks(scene: Path, events: list[dict]) -> None:
    """One line per finished task, with the judged result once the review has run."""
    result = scene / "result.json"
    judged = {r["task_id"]: r for r in json.loads(result.read_text(encoding="utf-8")).get("records", [])} \
        if result.exists() else {}
    started = {e["task_id"] for e in events if e["event"] == "task_start"}
    finished = [e for e in events if e["event"] == "task_finish"]
    print("\nTasks")
    for e in finished:
        row = judged.get(e["task_id"], {})
        verdict = row.get("acceptance_status", "not judged yet")
        criteria = ", ".join(f"{c.get('id')}={c.get('status')}" for c in row.get("review", []))
        print(f"  {e['kind']:8} {e['agent_id']:14} {short(e['task_id']):12} {e['stop_reason']:16} "
              f"{e['wall_ms'] / 1000:7.0f}s  {verdict}  {criteria}")
    for task_id in sorted(started - {e["task_id"] for e in finished}):
        print(f"  {'':8} {'':14} {short(task_id):12} still running or interrupted")
    print("  Stop reasons:", dict(Counter(e["stop_reason"] for e in finished)))
    usage = [e.get("usage") or {} for e in events if e["event"] == "model_response"]
    print(f"  Model calls: {len(usage)}, tokens in {sum(u.get('prompt_tokens', 0) for u in usage)}, "
          f"out {sum(u.get('completion_tokens', 0) for u in usage)}")


def timing(scene: Path, events: list[dict]) -> None:
    """Where the time went: model calls, tool calls and waiting for the human, per stage."""
    log = scene / "events.jsonl"
    calls = [json.loads(line) for line in log.open(encoding="utf-8")] if log.exists() else []
    print("\nTime spent")
    totals = defaultdict(lambda: [0, 0])
    for c in calls:
        totals[(c.get("stage", "?"), c["kind"])][0] += 1
        totals[(c.get("stage", "?"), c["kind"])][1] += c["duration_ms"]
    for (stage, kind), (count, ms) in sorted(totals.items()):
        print(f"  {stage:13} {kind:5} {count:4} calls  {ms / 1000:7.0f}s total  {ms / max(count, 1) / 1000:5.1f}s each")
    prompts = [c["tokens"]["prompt_tokens"] for c in calls if c["kind"] == "llm" and c.get("tokens")]
    if prompts:
        print(f"  Prompt size per model call: average {sum(prompts) // len(prompts)} tokens, "
              f"largest {max(prompts)}")
    for agent, ms in sorted(per_agent(calls).items(), key=lambda item: -item[1]):
        print(f"  model time of {agent:14} {ms / 1000:6.0f}s")
    asked = {e["call_id"]: e for e in events if e["event"] == "human_request"}
    waits = [stamp(e) - stamp(asked[e["call_id"]]) for e in events
             if e["event"] == "human_reply" and e.get("call_id") in asked]
    print(f"  Waiting for the human: {sum(waits):.0f}s over {len(waits)} answers")


def per_agent(calls: list[dict]) -> dict:
    totals = defaultdict(int)
    for c in calls:
        if c["kind"] == "llm" and c.get("stage", "execution") == "execution":
            totals[c["agent_id"]] += c["duration_ms"]
    return totals


def stamp(event: dict) -> float:
    return datetime.fromisoformat(event["ts"].replace("Z", "+00:00")).timestamp()


def tools(events: list[dict]) -> None:
    """Calls and failures per tool, then the failed calls themselves."""
    results = [e for e in events if e["event"] == "tool_result"]
    print(f"\nTool calls: {len(results)}")
    for name, count in Counter(e["name"] for e in results).most_common():
        failures = Counter(e["error_type"] for e in results if e["name"] == name and not e["ok"])
        print(f"  {name:14} {count:4}   failed: {sum(failures.values())} {dict(failures) or ''}")
    for e in [e for e in results if not e["ok"] and e["error_type"] != "needs_approval"][:10]:
        print(f"  failed {e['record_id']} {e['agent_id']} {e['name']}: {output(e)[:120]!r}")


def loops(events: list[dict]) -> None:
    """Runs of the same call with the same arguments and the same result by one agent."""
    print(f"\nRepeated identical calls, {LOOP_AT} or more in a row")
    found, last, run = False, None, []
    for e in [e for e in events if e["event"] == "tool_result"] + [None]:
        key = e and (e["agent_id"], e["task_id"], e.get("attempt_id"), e["name"],
                     json.dumps(e["args"], sort_keys=True), output(e))
        if key is not None and key == last:
            run.append(e)
            continue
        if len(run) >= LOOP_AT:
            found = True
            first = run[0]
            print(f"  {first['agent_id']} {first['name']} x{len(run)} in {short(first['task_id'])}, "
                  f"{first['record_id']} to {run[-1]['record_id']}: {output(first)[:80]!r}")
        last, run = key, [e]
    if not found:
        print("  none")


def people(events: list[dict]) -> None:
    """Questions to the human and delegation between agents."""
    asks = [e for e in events if e["event"] == "human_request"]
    print(f"\nHuman requests: {len(asks)}  "
          f"{dict(Counter(e['kind'] for e in asks))}")
    for e in asks:
        print(f"  {e['record_id']} {e['agent_id']}: {str(e.get('prompt'))[:100]!r}")
    print(f"Delegations: {sum(e['event'] == 'tool_result' and e['name'] == 'delegate' for e in events)}")


def output(event: dict) -> str:
    message = event.get("message")
    return str(message.get("content") if isinstance(message, dict) else message)


def short(task_id: str) -> str:
    """The part of a task ID after the scenario, such as 1.2.1."""
    return task_id.rsplit("-", 1)[-1]


if __name__ == "__main__":
    main()
