# Evaluation report

Run: `run-45e3f69eba3a4a57`

Mode: **offline**; human: **unattended**; memory retrieval: **on**.

Offline scripted results validate infrastructure only; they are not Mid Test performance.

Confirmed completion requires normal execution AND passed acceptance. Unjudged, review errors and blocked tasks remain in the denominator.

| Level | Assigned | Execution success | Confirmed completed | Failed acceptance | Unjudged | Review errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| goal | 2 | 2 | 2 | 0 | 0 | 0 |
| subtask | 0 | 0 | 0 | 0 | 0 | 0 |

Confirmed goal completion proportion: 100.0%.
This is provisional when any goals remain unjudged, blocked, or have review errors.

Execution wall time (goal tasks only, including human waits): 254 ms.

## Tokens by stage

```json
{
  "execution": {
    "prompt_tokens": 5,
    "completion_tokens": 5
  }
}
```

Additional validation/review/consolidation call time (ms): {}.

Execution failure modes: {}.

## Tasks

### continuity-demo — completed

Memory record counts before: {"lead": 0}; after: {"lead": 0}.

- `run-45e3f69eba3a4a57-continuity-demo-1` (goal): execution=True; acceptance=passed; wall=127 ms; active=1 ms; stop=final_answer.
  - [Artifacts](scenarios/continuity-demo/artifacts/first)
  - check-1: passed — See JSON evidence
  - Memory: disabled; lessons=0
- `run-45e3f69eba3a4a57-continuity-demo-2` (goal): execution=True; acceptance=passed; wall=127 ms; active=1 ms; stop=final_answer.
  - [Artifacts](scenarios/continuity-demo/artifacts/second)
  - check-1: passed — See JSON evidence
  - Memory: disabled; lessons=0

## Evidence and limitations

Each scenario directory contains config, full trace, stage-tagged runtime events, task artifact snapshots and judgments. Artifacts are captured after the goal, not independently at each subtask finish.

Model judgments are evidence-based assessments, not guaranteed ground truth. Inspect criterion evidence and independently verify critical behavior. Review/extraction time and tokens are reported separately from task execution.
