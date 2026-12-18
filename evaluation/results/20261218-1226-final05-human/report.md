# Evaluation report

Run: `run-4512471163ab43cb`

Mode: **live**; human: **file**; memory retrieval: **on**.

Profile: standard; network override: scenario-config; judge: on; consolidation: on.

Offline scripted results validate infrastructure only; they are not Mid Test performance.

Confirmed completion requires normal execution AND passed acceptance. Unjudged, review errors and blocked tasks remain in the denominator.

| Level | Assigned | Execution success | Confirmed completed | Failed acceptance | Unjudged | Review errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| goal | 1 | 1 | 0 | 1 | 0 | 0 |
| subtask | 0 | 0 | 0 | 0 | 0 | 0 |

Confirmed goal completion proportion: 0.0%.
This is provisional when any goals remain unjudged, blocked, or have review errors.

Execution wall time (goal tasks only, including human waits): 109439 ms.

## Tokens by stage

```json
{
  "execution": {
    "prompt_tokens": 93531,
    "completion_tokens": 18872,
    "cached_tokens": 77888
  },
  "review": {
    "prompt_tokens": 22697,
    "completion_tokens": 4867,
    "cached_tokens": 0
  },
  "consolidation": {
    "prompt_tokens": 4945,
    "completion_tokens": 685,
    "cached_tokens": 0
  }
}
```

When reported, cached_tokens counts prompt tokens served from cache. Missing values indicate unavailable usage data.

Additional validation/review/consolidation call time (ms): {"review": 27591, "consolidation": 4108}.

Execution failure modes: {}.

## Tasks

### 05_portfolio_adjustment — completed

Memory record counts before: {"fund_manager": 0, "research": 0, "risk": 0, "marketing": 0}; after: {"fund_manager": 3, "research": 0, "risk": 0, "marketing": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-4512471163ab43cb-05_portfolio_adjustment-1` (goal): execution=True; acceptance=failed; wall=109439 ms; active=99112 ms; stop=final_answer.
  - [Artifacts](scenarios/05_portfolio_adjustment/artifacts/task-1)
  - [Delivery handoff](scenarios/05_portfolio_adjustment/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 12, "model_calls_left": 148, "active_seconds_left": 500.61, "subtasks_used": 0, "web_calls_used": 0, "human_wait_seconds": 10.04, "phase": "execution", "base_model_calls": 12, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=10040 ms.
  - criterion-1: failed — The current-portfolio long-term row is arithmetically wrong: above HKD 300,000 of a HKD 1,000,000 portfolio is HKD 700,000 (70%), not HKD 800,000 (80%). This also makes the current sensitivity figure of -34.4% inconsistent because it uses an HKD 800,000 denominator. Other costs and stress values largely reconcile, but the required calculations are not fully correct.
  - criterion-2: failed — The proposal's non-table text is 533 words including the labelled assumptions (462 excluding assumptions), so it exceeds the 500-word cap; assumptions are not tables. It otherwise labels further assumptions, treats the stress case as a scenario, and states that no trades were executed.
  - Memory: ok; lessons=3

## Evidence and limitations

Each scenario directory contains config, full trace, stage-tagged runtime events, task artifact snapshots and judgments. New runs capture each subtask workspace before releasing its actor, and all goal workspaces before the next task. Historical runs may only have goal-level snapshots.

Model judgments are evidence-based assessments, not guaranteed ground truth. Inspect criterion evidence and independently verify critical behavior. Review/extraction time and tokens are reported separately from task execution.
