"""Regenerate reports solely from preserved result files."""

import json
from pathlib import Path

from .metrics import add_tokens, summarize
from .recording import write_json


def generate_report(run_dir: str | Path) -> dict:
    directory = Path(run_dir)
    run = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    scenarios, records, tokens, overhead = [], [], {}, {}
    suite = json.loads((directory / "suite.json").read_text(encoding="utf-8"))
    for sid in run["scenario_ids"]:
        path = directory / "scenarios" / sid / "result.json"
        if not path.exists():
            from .worker import blocked_records
            config = next(s for s in suite["scenarios"] if s["id"] == sid)
            scene = {"scenario_id": sid, "status": "missing", "error": "No worker result",
                     "records": blocked_records(config, "No worker result")}
        else:
            scene = json.loads(path.read_text(encoding="utf-8"))
        scenarios.append(scene)
        records.extend({**row, "scenario_id": sid} for row in scene.get("records", []))
        for stage, usage in scene.get("tokens", {}).items():
            add_tokens(tokens.setdefault(stage, {}), usage)
        for stage, duration in scene.get("overhead_ms", {}).items():
            overhead[stage] = overhead.get(stage, 0) + duration
    summary = summarize(records)
    active = {}
    for scene in scenarios:
        for aid, duration in scene.get("summary", {}).get("active_ms_by_agent", {}).items():
            key = scene["scenario_id"] + "/" + aid
            active[key] = duration
    summary["active_ms_by_agent"] = active
    report = {"run": run, "summary": summary, "tokens": tokens, "overhead_ms": overhead,
              "scenarios": scenarios}
    write_json(directory / "report.json", report)
    lines = ["# Evaluation report", "", f"Run: `{run['run_id']}`", "",
             f"Mode: **{run['mode']}**; human: **{run['human']}**; memory retrieval: **{run['memory']}**.", "",
             f"Profile: {run.get('profile', 'legacy')}; network override: {run.get('network', 'legacy')}; judge: {run.get('judge', 'unknown')}; consolidation: {run.get('consolidate', 'unknown')}.", "",
             "Offline scripted results validate infrastructure only; they are not Mid Test performance.", "",
             "Confirmed completion requires normal execution AND passed acceptance. Unjudged, review errors and blocked tasks remain in the denominator.", "",
             "| Level | Assigned | Execution success | Confirmed completed | Failed acceptance | Unjudged | Review errors |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for kind in ("goal", "subtask"):
        part = summary[kind]
        lines.append(f"| {kind} | {part['assigned']} | {part['execution_succeeded']} | "
                     f"{part['confirmed_completed']} | {part['acceptance']['failed']} | "
                     f"{part['acceptance']['unjudged']} | {part['acceptance']['error']} |")
    rate = summary["goal"]["confirmed_completion_rate"]
    lines += ["", f"Confirmed goal completion proportion: {rate:.1%}." if rate is not None else "No goals recorded.",
              "This is provisional when any goals remain unjudged, blocked, or have review errors.", "",
              f"Execution wall time (goal tasks only, including human waits): {summary['execution_wall_ms']} ms.", "",
              "## Tokens by stage", "", "```json", json.dumps(tokens, indent=2), "```", "",
              "When reported, cached_tokens counts prompt tokens served from cache. Missing values indicate unavailable usage data.", "",
              "Additional validation/review/consolidation call time (ms): " + json.dumps(overhead) + ".", "",
              "Execution failure modes: " + json.dumps(summary["execution_failure_modes"]) + ".", "",
              "## Tasks", ""]
    for scene in scenarios:
        lines += [f"### {scene['scenario_id']} — {scene['status']}", ""]
        if scene.get('team_snapshot'):
            team = scene['team_snapshot']
            lines += [f"Team: {team['name']}; source: {team['team_source']}; "
                      f"template: {team.get('template_id') or 'preset'}; memory policy: {team['memory_policy']}.", ""]
            if team['team_source'] in {'custom', 'preset'}:
                lines += ['Daily/custom tasks are reported separately from the six Mid Test tasks. '
                          'Cross-session experience reuse is disabled; project state is isolated per session.', '']
        if scene.get("error"):
            lines += [f"Blocked/error: {scene['error']}", ""]
        lines += ["Memory record counts before: " + json.dumps(scene.get("memory_before", {}))
                  + "; after: " + json.dumps(scene.get("memory_after", {})) + ".", ""]
        if 'web_cache' in scene:
            lines += ['Web observations: ' + json.dumps(scene['web_cache']) + '.', '']
        for row in scene.get("records", []):
            lines += [f"- `{row['task_id']}` ({row.get('kind', 'goal')}): execution={row['execution_ok']}; "
                      f"acceptance={row['acceptance_status']}; wall={row['wall_ms']} ms; "
                      f"active={row['active_ms']} ms; stop={row['stop_reason']}."]
            if row.get("artifacts"):
                lines.append(f"  - [Artifacts](scenarios/{scene['scenario_id']}/{row['artifacts']})")
            if row.get('delivery_report'):
                lines.append(f"  - [Delivery handoff](scenarios/{scene['scenario_id']}/{row['delivery_report']})")
            if row.get('attempts'):
                lines.append(f"  - Execution segments: {len(row['attempts'])}; historical revisions: {len(row.get('revisions', []))}. Same goal, not additional completion-rate entries.")
            if row.get('budget'):
                lines.append('  - Shared goal budget: ' + json.dumps(row['budget'])
                             + f"; human waiting={row.get('human_wait_ms')} ms.")
            if not row["execution_ok"]:
                lines.append("  - Execution detail: " + row.get("output", "")[:1000].replace("\n", " "))
            for check in [*row.get("checks", []), *row.get("review", [])]:
                detail = check.get("reason", check.get("error", "See JSON evidence"))
                lines.append(f"  - {check['id']}: {check['status']} — {detail}")
            consolidation = row.get("consolidation", {})
            lines.append(f"  - Memory: {consolidation.get('status', 'not run')}; "
                         f"lessons={len(consolidation.get('added', []))}"
                         + (f"; error={consolidation['error']}" if consolidation.get("error") else ""))
        lines.append("")
    lines += ["## Evidence and limitations", "",
              "Each scenario directory contains config, full trace, stage-tagged runtime events, task artifact snapshots and judgments. New runs capture each subtask workspace before releasing its actor, and all goal workspaces before the next task. Historical runs may only have goal-level snapshots.", "",
              "Model judgments are evidence-based assessments, not guaranteed ground truth. Inspect criterion evidence and independently verify critical behavior. Review/extraction time and tokens are reported separately from task execution.", ""]
    (directory / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return report
