"""Keep execution and acceptance separate, count each LLM call just once."""

from collections import Counter


def add_tokens(total, usage):
    """Cached prompt tokens are a subset, reported only by some providers."""
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        if key != "cached_tokens" or usage.get(key) is not None:
            total[key] = total.get(key, 0) + (usage.get(key) or 0)


def token_totals(events: list[dict]) -> dict:
    totals = {}
    for event in events:
        if event.get("kind") != "llm":
            continue
        stage = event.get("stage", "execution")
        add_tokens(totals.setdefault(stage, {}), event.get("tokens") or {})
    return totals


def summarize(records: list[dict]) -> dict:
    summary = {}
    for kind in ("goal", "subtask"):
        selected = [r for r in records if r.get("kind", "goal") == kind]
        total = len(selected)
        counts = Counter(r.get("acceptance_status", "unjudged") for r in selected)
        verified = sum(r.get("execution_ok", False) and r.get("acceptance_status") == "passed"
                       for r in selected)
        summary[kind] = {
            "assigned": total, "execution_succeeded": sum(bool(r.get("execution_ok")) for r in selected),
            "execution_success_rate": sum(bool(r.get("execution_ok")) for r in selected) / total if total else None,
            "confirmed_completed": verified,
            "confirmed_completion_rate": verified / total if total else None,
            "acceptance": {state: counts[state] for state in ("passed", "failed", "unjudged", "error")},
            "blocked": sum(r.get("stop_reason") == "blocked" for r in selected),
        }
    # Parent wall time contains delegation. Never add subtask wall times to it.
    summary["execution_wall_ms"] = sum(r.get("wall_ms", 0) for r in records if r.get("kind") == "goal")
    summary["active_ms_by_agent"] = {}
    for row in records:
        aid = row.get("agent_id", "unknown")
        summary["active_ms_by_agent"][aid] = (
            summary["active_ms_by_agent"].get(aid, 0) + row.get("active_ms", 0))
    summary["note"] = "Completion denominator includes unjudged, review errors and blocked goals."
    summary["execution_failure_modes"] = dict(Counter(
        r.get("stop_reason", "unknown") for r in records if not r.get("execution_ok")))
    return summary
