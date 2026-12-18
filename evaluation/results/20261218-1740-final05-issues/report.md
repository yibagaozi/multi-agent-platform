# Evaluation report

Run: `run-95944b957e1a4375`

Mode: **live**; human: **file**; memory retrieval: **on**.

Profile: standard; network override: off; judge: on; consolidation: on.

Offline scripted results validate infrastructure only; they are not Mid Test performance.

Confirmed completion requires normal execution AND passed acceptance. Unjudged, review errors and blocked tasks remain in the denominator.

| Level | Assigned | Execution success | Confirmed completed | Failed acceptance | Unjudged | Review errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| goal | 1 | 1 | 1 | 0 | 0 | 0 |
| subtask | 2 | 2 | 2 | 0 | 0 | 0 |

Confirmed goal completion proportion: 100.0%.
This is provisional when any goals remain unjudged, blocked, or have review errors.

Execution wall time (goal tasks only, including human waits): 146649 ms.

## Tokens by stage

```json
{
  "execution": {
    "prompt_tokens": 474241,
    "completion_tokens": 44056,
    "cached_tokens": 421248
  },
  "review": {
    "prompt_tokens": 88185,
    "completion_tokens": 6140,
    "cached_tokens": 1408
  },
  "consolidation": {
    "prompt_tokens": 14134,
    "completion_tokens": 2707,
    "cached_tokens": 768
  }
}
```

When reported, cached_tokens counts prompt tokens served from cache. Missing values indicate unavailable usage data.

Additional validation/review/consolidation call time (ms): {"review": 25576, "consolidation": 11174}.

Execution failure modes: {}.

## Tasks

### 05_portfolio_adjustment — completed

Team: 05_portfolio_adjustment; source: custom; template: custom-3f543538de114f3fa8e34dc19dc5cd5c; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 5, "member1": 0, "member2": 2, "member3": 1}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-95944b957e1a4375-05_portfolio_adjustment-1.1` (subtask): execution=True; acceptance=passed; wall=26695 ms; active=26161 ms; stop=final_answer.
  - [Artifacts](scenarios/05_portfolio_adjustment/subtask-artifacts/run-95944b957e1a4375-05_portfolio_adjustment-1.1)
  - Shared goal budget: {"model_calls_used": 24, "model_calls_left": 136, "active_seconds_left": 503.91, "subtasks_used": 2, "web_calls_used": 0, "human_wait_seconds": 6.01, "phase": "execution", "base_model_calls": 24, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The Python recomputation in trace-59 supports the delivered report: it finds B cash 300,451 vs file 300,500, B total 999,451 vs 999,500, and B surplus 451 vs 500, with exact locations in proposal.md; it also confirms the current portfolio under stress has a 100,000 cash shortfall, the gross tuition sale is 100,100.1, and all other checked figures match. The report artifact is 339 words (<400), explicitly marks R4 as presentation-only rounding, states files were not rewritten, and the finish evidence records the checks and open issues.
  - Memory: ok; lessons=2
- `run-95944b957e1a4375-05_portfolio_adjustment-1.2` (subtask): execution=True; acceptance=passed; wall=34002 ms; active=33491 ms; stop=final_answer.
  - [Artifacts](scenarios/05_portfolio_adjustment/subtask-artifacts/run-95944b957e1a4375-05_portfolio_adjustment-1.2)
  - Shared goal budget: {"model_calls_used": 27, "model_calls_left": 133, "active_seconds_left": 496.6, "subtasks_used": 2, "web_calls_used": 0, "human_wait_seconds": 6.01, "phase": "execution", "base_model_calls": 27, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The delegated brief is fulfilled. check_report.md is a numbered R1–R5 report, 394 words (under 400), and proposal.md was not rewritten. It reports the proposal word count and method (481 whitespace tokens excluding table lines; 475 with markdown markers stripped), checks the key figures against calculation_note.md and flags rounding inconsistencies, confirms no outside data and the required scenario/simulation/assumption labels, assesses all required elements and identifies the currency-exposure table-row breach, and lists specific wording issues. Remaining limitations and open issues are explicit in the report and finish summary.
  - Memory: ok; lessons=1
- `run-95944b957e1a4375-05_portfolio_adjustment-1` (goal): execution=True; acceptance=passed; wall=146649 ms; active=106404 ms; stop=final_answer.
  - [Artifacts](scenarios/05_portfolio_adjustment/artifacts/task-1)
  - [Delivery handoff](scenarios/05_portfolio_adjustment/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 42, "model_calls_left": 118, "active_seconds_left": 459.37, "subtasks_used": 2, "web_calls_used": 0, "human_wait_seconds": 6.01, "phase": "execution", "base_model_calls": 42, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=6010 ms.
  - criterion-1: passed — The final proposal assesses concentration (80% equities, 50% tech, 62.5% tech of equities, ~59% effective tech under the labelled 30% broad-ETF tech assumption) and ETF overlap. Table 1 gives HKD and percentage allocations for current, A and B. Table 2 gives each alternative's 0.1% trading cost (A 100, B 549), stress-scenario cash availability versus HKD 300,000 (A 300,100/surplus 100; B 300,451/surplus 451), and long-term trade-off (A 524,950, B 524,701 vs 700,000, both -25.0%). The arithmetic matches the calculation note and the independent recomputation in trace-141.
  - criterion-2: passed — The final client-facing proposal is 453 words excluding tables, within the 500-word cap. It labels the 30% broad-ETF technology weight as an assumption, treats the 25% fall as a scenario not a forecast, states it is a simulation with no trades executed, and says no outside prices/returns/fees/exchange rates were used. Currency exposure is discussed in words only after the numeric USD row was removed.
  - Memory: ok; lessons=5

## Evidence and limitations

Each scenario directory contains config, full trace, stage-tagged runtime events, task artifact snapshots and judgments. New runs capture each subtask workspace before releasing its actor, and all goal workspaces before the next task. Historical runs may only have goal-level snapshots.

Model judgments are evidence-based assessments, not guaranteed ground truth. Inspect criterion evidence and independently verify critical behavior. Review/extraction time and tokens are reported separately from task execution.
