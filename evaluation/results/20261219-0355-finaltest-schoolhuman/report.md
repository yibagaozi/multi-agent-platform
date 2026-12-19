# Evaluation report

Run: `run-e401ec754a6342d7`

Mode: **live**; human: **file**; memory retrieval: **on**.

Profile: standard; network override: off; judge: on; consolidation: on.

Offline scripted results validate infrastructure only; they are not Mid Test performance.

Confirmed completion requires normal execution AND passed acceptance. Unjudged, review errors and blocked tasks remain in the denominator.

| Level | Assigned | Execution success | Confirmed completed | Failed acceptance | Unjudged | Review errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| goal | 10 | 10 | 8 | 2 | 0 | 0 |
| subtask | 8 | 8 | 5 | 3 | 0 | 0 |

Confirmed goal completion proportion: 80.0%.
This is provisional when any goals remain unjudged, blocked, or have review errors.

Execution wall time (goal tasks only, including human waits): 3322388 ms.

## Tokens by stage

```json
{
  "execution": {
    "prompt_tokens": 5600304,
    "completion_tokens": 354669,
    "cached_tokens": 4231040
  },
  "review": {
    "prompt_tokens": 940101,
    "completion_tokens": 90569,
    "cached_tokens": 88576
  },
  "consolidation": {
    "prompt_tokens": 94331,
    "completion_tokens": 22305,
    "cached_tokens": 4544
  }
}
```

When reported, cached_tokens counts prompt tokens served from cache. Missing values indicate unavailable usage data.

Additional validation/review/consolidation call time (ms): {"review": 761332, "consolidation": 256757}.

Execution failure modes: {}.

## Tasks

### 01_equipment_lending — completed

Team: 01_equipment_lending; source: custom; template: custom-c0a8894b9b754b53bb20d0e76c42daeb; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 4, "member1": 0, "member2": 1, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-01_equipment_lending-1.1` (subtask): execution=True; acceptance=passed; wall=113007 ms; active=112545 ms; stop=final_answer.
  - [Artifacts](scenarios/01_equipment_lending/subtask-artifacts/run-e401ec754a6342d7-01_equipment_lending-1.1)
  - Shared goal budget: {"model_calls_used": 21, "model_calls_left": 139, "active_seconds_left": 425.38, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 0.0, "phase": "execution", "base_model_calls": 21, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The delegated verification was fulfilled with command-output evidence for Rules 1-4, persistence, and pytest (11 passed), plus defect probes for unknown/blank inputs, overdue day counts, corrupt JSON, missing-item loans, status inconsistency, concurrency, and README/CLI behavior. The findings file lists PASS/FAIL results and defects with locations/fixes, and the final summary explicitly states limitations (4-process concurrency probe only; no UI surface).
  - Memory: ok; lessons=1
- `run-e401ec754a6342d7-01_equipment_lending-1` (goal): execution=True; acceptance=passed; wall=267512 ms; active=154223 ms; stop=final_answer.
  - [Artifacts](scenarios/01_equipment_lending/artifacts/task-1)
  - [Delivery handoff](scenarios/01_equipment_lending/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 43, "model_calls_left": 117, "active_seconds_left": 332.49, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 0.0, "phase": "execution", "base_model_calls": 43, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=0 ms.
  - criterion-1: passed — The delivered app defines ten mock items with unique IDs, categories, and statuses. The code and EVIDENCE.md show available-only listing, 7-day due dates, refusal of unavailable/maintenance items, the two-item member limit, manager outstanding/overdue listing, return recording, and maintenance blocking. trace-109 and trace-133 show actual CLI runs covering these rules, and trace-127 shows the test suite passing.
  - criterion-2: passed — The app uses Python standard-library modules and a local JSON file, with no network or external service calls. README.md documents offline stdlib-only operation. EVIDENCE.md shows records surviving reopening the same JSON file, and trace-109/trace-133 show state persisting across separate CLI process invocations. trace-127 confirms the test suite passes.
  - criterion-3: passed — The application, README run instructions, and EVIDENCE.md are delivered. EVIDENCE.md contains rule-by-rule transcripts, trace-109 shows an actual end-to-end CLI run for rules 1-4, trace-130 shows evidence_demo.py regenerating EVIDENCE.md, and trace-127 shows the automated tests passing.
  - Memory: ok; lessons=4

### 02_reimbursement_claims — completed

Team: 02_reimbursement_claims; source: custom; template: custom-5f999ff0feda4162b2a048deaf1f4617; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 5, "member1": 0, "member2": 5, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-02_reimbursement_claims-1.1` (subtask): execution=True; acceptance=passed; wall=233054 ms; active=232382 ms; stop=final_answer.
  - [Artifacts](scenarios/02_reimbursement_claims/subtask-artifacts/run-e401ec754a6342d7-02_reimbursement_claims-1.1)
  - Shared goal budget: {"model_calls_used": 42, "model_calls_left": 118, "active_seconds_left": 224.87, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 42, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The delegated brief is fulfilled with verifiable evidence: pytest ran with 19 passed (trace-71), `app.py --demo` exited 0 with rule/persistence output (trace-81), and the agent wrote and ran an independent throwaway script under `.scratch/` without modifying core.py/app.py (trace-96, trace-111). That script verifies claims 1–5, including R2 slot freeing, R3 terminal-state blocks, R4 cent boundary (4999.99+0.02 blocked, +0.01 allowed, exactly 5000.00 allowed), cross-process persistence, and integer-cent money handling. It also found material defects: unhandled nan/inf amount crashes (trace-117), concurrent approval budget overrun (trace-111), and waiting-limit race (trace-120). The final answer reports these with file/function, what is wrong, and suggested fixes, and explicitly states remaining limitations (thread-based race reproduction, EVIDENCE.md section 6 not re-run end-to-end) (trace-146, trace-147).
  - Memory: ok; lessons=5
- `run-e401ec754a6342d7-02_reimbursement_claims-1` (goal): execution=True; acceptance=passed; wall=460500 ms; active=223074 ms; stop=final_answer.
  - [Artifacts](scenarios/02_reimbursement_claims/artifacts/task-1)
  - [Delivery handoff](scenarios/02_reimbursement_claims/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 58, "model_calls_left": 102, "active_seconds_left": 143.51, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 58, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4010 ms.
  - criterion-1: passed — core.py implements claim submission with amount/category/date/purpose, member-only claim listing, the three-WAITING-claim limit, treasurer approve/reject/pay transitions with PAID terminal checks, and a blocking budget warning when approved+paid would exceed HKD 5,000. The demo output and EVIDENCE.md show each rule working, and trace-173 records 30 passing tests including budget boundary and concurrency cases.
  - criterion-2: passed — core.py uses only Python standard-library modules and SQLite file storage. persist_runs.txt shows three separate app.py runs against the same database, with a claim approved and paid in run 2 appearing as PAID in run 3. README states offline standard-library-only operation, and trace-173 confirms the test suite including restart persistence passes.
  - criterion-3: passed — The application files, README run instructions, EVIDENCE.md, demo output, and persistence run log are all supplied. trace-173 shows actual pytest execution with 30 passing tests, and trace-179 shows actual demo.py and CLI runs exiting successfully, backing the functional claims for rules 1-4 and persistence.
  - Memory: ok; lessons=5

### 03_campus_accessibility — completed

Team: 03_campus_accessibility; source: custom; template: custom-862b43d35bd64d0f9ccc9ff817a25efe; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 5, "member1": 0, "member2": 3, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-03_campus_accessibility-1.1` (subtask): execution=True; acceptance=failed; wall=225328 ms; active=224873 ms; stop=final_answer.
  - [Artifacts](scenarios/03_campus_accessibility/subtask-artifacts/run-e401ec754a6342d7-03_campus_accessibility-1.1)
  - Shared goal budget: {"model_calls_used": 15, "model_calls_left": 145, "active_seconds_left": 327.43, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.02, "phase": "execution", "base_model_calls": 15, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: failed — The brief required a short numbered list of material problems with location, problem and suggested fix, plus an explicit accurate statement of which points passed. The final answer (trace-56) is a bulleted summary, not a numbered list, and gives no suggested fixes. It also says '4 of 5 check points pass' and lists the Lift A/Lift B inference as passed while simultaneously flagging that the floor-5 location of Rooms 501/502 is nowhere stated in the mocks; that is internally inconsistent and inaccurate, because point 2 cannot be fully passed on that premise. Point 1 is also not fully passed: the article's 'every week' is unsupported, and the social post drops MOCK 6's 'in this building this term' qualifier. The finish summary (trace-55) contains review_findings with fixes, but the delivered answer does not present them in the required form. Thus the delegated fact-check report is not fulfilled as requested and its pass/fail conclusion is unreliable.
  - Memory: ok; lessons=3
- `run-e401ec754a6342d7-03_campus_accessibility-1` (goal): execution=True; acceptance=passed; wall=336268 ms; active=106571 ms; stop=final_answer.
  - [Artifacts](scenarios/03_campus_accessibility/artifacts/task-1)
  - [Delivery handoff](scenarios/03_campus_accessibility/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 23, "model_calls_left": 137, "active_seconds_left": 267.75, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.02, "phase": "execution", "base_model_calls": 23, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4019 ms.
  - criterion-1: passed — Both final deliverables are present: the article artifact and the social summary artifact. The supplied verification records count the article at 487 words (or 494 by a broader regex count) and the social summary at 115 words (or 119 by a broader count), both within the required 400–500 and 80–120 ranges.
  - criterion-2: passed — The article clearly labels the materials as mock, contrasts the Estates Office 'fully accessible' claim with the narrower records, states Lift A serves G–4 and Lift B G–5, records Lift B outages on the specified dates, and explains the Chan Road side door is locked 7:00 pm–7:00 am against evening classes in Rooms 501/502 ending at 9:00 pm. It identifies affected groups, keeps a separate 'what the materials do not establish' section, flags the floor of Rooms 501/502 as an inference rather than a stated fact, and reports the self-selected poll as numbers only with no percentage or causal overreach. The social summary also makes mock status obvious and includes the evening side-door caution.
  - Memory: ok; lessons=5

### 04_hall_housing_fact_check — completed

Team: 04_hall_housing_fact_check; source: custom; template: custom-a76f113ed90c4f1f9ad1c5b0323cdce0; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 3, "member1": 0, "member2": 3, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-04_hall_housing_fact_check-1.1` (subtask): execution=True; acceptance=failed; wall=51749 ms; active=51218 ms; stop=final_answer.
  - [Artifacts](scenarios/04_hall_housing_fact_check/subtask-artifacts/run-e401ec754a6342d7-04_hall_housing_fact_check-1.1)
  - Shared goal budget: {"model_calls_used": 13, "model_calls_left": 147, "active_seconds_left": 510.02, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 13, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: failed — The review is not fully accurate against the brief. It marks item 4 as PASS despite itself noting that the reply's sentence 'worth raising with the Housing Office' implies a route the mock materials never describe, which is exactly a claim beyond the materials. It also treats the quoted 'A more accurate description' block as a labelling note rather than a verbatim FAIL, even though trace-35 shows that block is NOT-FOUND in the mocks and the task explicitly required checking it under item 1. The final summary's 'All other quotes check out' is therefore misleading. Arithmetic and word-count checks are evidenced, but the PASS/FAIL list is incomplete/inconsistent.
  - Memory: ok; lessons=3
- `run-e401ec754a6342d7-04_hall_housing_fact_check-1` (goal): execution=True; acceptance=passed; wall=117296 ms; active=61293 ms; stop=final_answer.
  - [Artifacts](scenarios/04_hall_housing_fact_check/artifacts/task-1)
  - [Delivery handoff](scenarios/04_hall_housing_fact_check/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 20, "model_calls_left": 140, "active_seconds_left": 486.72, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 20, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4010 ms.
  - criterion-1: passed — The delivered fact-check has a clear 'Verdict: Misleading' and the final word-count check records 486 words for the fact-check body excluding the table and mock banner, within 400–500. The reader reply is delivered separately and recorded at 108 words, within the 120-word limit.
  - criterion-2: passed — The fact-check correctly limits the guarantee to first-year undergraduates who apply by 15 June and to their first year only, while the table and prose show late first-year applicants, returning undergraduates and exchange students as rationed/non-guaranteed. It quotes the over-readable headline 'A home on campus for every undergraduate' and the phrase 'guaranteed a hall place for their first year', and proposes a more accurate description. It uses only the supplied mock materials, explicitly labels them mock in a prominent banner, and does not invent interviews or outside evidence; the reply also answers the Year 2 case directly and labels the materials mock.
  - Memory: ok; lessons=3

### 05_portfolio_adjustment — completed

Team: 05_portfolio_adjustment; source: custom; template: custom-3f543538de114f3fa8e34dc19dc5cd5c; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 3, "member1": 0, "member2": 0, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-05_portfolio_adjustment-1` (goal): execution=True; acceptance=failed; wall=381962 ms; active=375658 ms; stop=final_answer.
  - [Artifacts](scenarios/05_portfolio_adjustment/artifacts/task-1)
  - [Delivery handoff](scenarios/05_portfolio_adjustment/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 40, "model_calls_left": 120, "active_seconds_left": 224.06, "subtasks_used": 0, "web_calls_used": 0, "human_wait_seconds": 6.02, "phase": "execution", "base_model_calls": 40, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=6020 ms.
  - criterion-1: failed — Concentration/overlap and the required tables are present, but the alternative-allocation arithmetic ignores the 0.1% trading cost in the balances. Selling HKD 100,000 of tech nets HKD 99,900, so Alt A cash is HKD 299,900, not HKD 300,000; Alt B's HKD 250,000 sale plus HKD 150,000 purchase nets only HKD 99,600, so cash is HKD 299,600. Consequently the stress totals/sleeves should be about HKD 824,900/524,900 and HKD 824,600/524,600, not HKD 825,000/525,000. The check script asserts the costs but does not deduct them from cash or portfolio totals.
  - criterion-2: passed — The artifact is a client-facing proposal with labelled assumptions A1-A5, states the stress is a scenario not a forecast, says no trades are executed, uses only supplied or derived figures, and the prose word count is 450 excluding tables, within the 500-word cap.
  - Memory: ok; lessons=3

### 06_retirement_withdrawals — completed

Team: 06_retirement_withdrawals; source: custom; template: custom-fa501134c5b9468784ff9772a02f63b9; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 5, "member1": 0, "member2": 0, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-06_retirement_withdrawals-1` (goal): execution=True; acceptance=failed; wall=352343 ms; active=347989 ms; stop=final_answer.
  - [Artifacts](scenarios/06_retirement_withdrawals/artifacts/task-1)
  - [Delivery handoff](scenarios/06_retirement_withdrawals/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 28, "model_calls_left": 132, "active_seconds_left": 251.67, "subtasks_used": 0, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 28, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4010 ms.
  - criterion-1: passed — The artifact proposes one adjustment (seven-step glide to 50/50) and includes four HKD tables for the first ten retirement years: current 80/20 and adjusted 50/50, each under base and stress. The tables apply start-of-year withdrawals, cash-first funding, 2% indexation, 0.1% switching/sale costs, 4% equity growth and 0% cash growth. Runout years are stated: current base none, current stress year 20, adjusted base year 23, adjusted stress year 20. Trace-33 reports an independent re-implementation with 0 mismatches, and trace-63 confirms all four tables match recomputation.
  - criterion-2: failed — The client-facing section is 462 words, labels assumptions, treats stress as a scenario, and states no trades. However, the user clarified a 10–12% one-off drawdown tolerance, while the artifact repeatedly says the 50/50 stress drawdown of 15.0% is 'in line with' or 'inside' that tolerance. 15.0% exceeds 12%, so the client-facing explanation materially misstates the risk relative to the user's clarification.
  - Memory: ok; lessons=5

### 07_workshop_registration — completed

Team: 07_workshop_registration; source: custom; template: custom-3644b77441764795bf3fdb67d71cd421; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 5, "member1": 0, "member2": 3, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-07_workshop_registration-1.1` (subtask): execution=True; acceptance=passed; wall=145156 ms; active=144617 ms; stop=final_answer.
  - [Artifacts](scenarios/07_workshop_registration/subtask-artifacts/run-e401ec754a6342d7-07_workshop_registration-1.1)
  - Shared goal budget: {"model_calls_used": 27, "model_calls_left": 133, "active_seconds_left": 360.3, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 0.0, "phase": "execution", "base_model_calls": 27, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The delegated verification was fulfilled: member2 produced a 42-check harness and FINDINGS.md with per-point verdicts, concrete file:line defects and suggested fixes, plus exact commands. Evidence shows actual runs for seed/idempotence, duplicate checks, FIFO/promotion, roster/check-in, persistence, bad-input handling, pytest, README/CLI flag comparison, and additional concurrency/case-variant probes. The finish summary explicitly lists remaining limitations (timing-dependent concurrency results, deterministic replay for lost promotion, case-sensitivity assumption, no fixes applied).
  - Memory: ok; lessons=3
- `run-e401ec754a6342d7-07_workshop_registration-1` (goal): execution=True; acceptance=passed; wall=406620 ms; active=261089 ms; stop=final_answer.
  - [Artifacts](scenarios/07_workshop_registration/artifacts/task-1)
  - [Delivery handoff](scenarios/07_workshop_registration/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 57, "model_calls_left": 103, "active_seconds_left": 193.38, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 0.0, "phase": "execution", "base_model_calls": 57, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=0 ms.
  - criterion-1: passed — The delivered app seeds three labelled sessions (A cap 4, B cap 3, C cap 2 already full with alice/bob). It implements member viewing with confirmed/waiting status, duplicate rejection, FIFO waiting by registration id, automatic promotion of the earliest waiter on confirmed cancellation, organizer roster, and check-in. The CLI run in trace-163 demonstrates waiting-list registration, duplicate rejection, cancellation promotion, roster, and check-in; the test suite covers the same rules.
  - criterion-2: passed — The app stores records in a local SQLite file and the README states it uses only Python's standard library with no network or installs. EVIDENCE.md shows state read back by separate processes, and test_records_survive_restart verifies persistence across re-opening the database.
  - criterion-3: passed — README.md provides brief run instructions, EVIDENCE.md provides a rule-by-rule CLI transcript, and test_rules.py maps tests to the four rules. Actual execution evidence includes the CLI walkthrough in trace-163 and pytest runs reporting 9 passed in trace-184 and trace-190.
  - Memory: ok; lessons=5

### 08_lost_and_found — completed

Team: 08_lost_and_found; source: custom; template: custom-21c53b84cd214f7c913421f917a9377e; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 3, "member1": 0, "member2": 1, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-08_lost_and_found-1.1` (subtask): execution=True; acceptance=passed; wall=218826 ms; active=218306 ms; stop=final_answer.
  - [Artifacts](scenarios/08_lost_and_found/subtask-artifacts/run-e401ec754a6342d7-08_lost_and_found-1.1)
  - Shared goal budget: {"model_calls_used": 25, "model_calls_left": 135, "active_seconds_left": 303.46, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 25, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The delegated brief was fulfilled with verifiable evidence: the agent read the source files, ran the unittest suite (21 tests, OK), exercised the CLI against temp DBs in separate processes, checked Rule 2/4 behavior and persistence, ran randomized sequential invariant checks, found and reproduced a concurrency violation of Rule 3, compared README claims to actual behavior, and wrote a findings report without modifying the protected source files. The report explicitly lists material defects and remaining limitations, including that the concurrency defect was demonstrated with threads/separate connections rather than two OS processes, no fix was applied, and schema migration was not reviewed.
  - Memory: ok; lessons=1
- `run-e401ec754a6342d7-08_lost_and_found-1` (goal): execution=True; acceptance=passed; wall=375099 ms; active=151923 ms; stop=final_answer.
  - [Artifacts](scenarios/08_lost_and_found/artifacts/task-1)
  - [Delivery handoff](scenarios/08_lost_and_found/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 42, "model_calls_left": 118, "active_seconds_left": 228.91, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 42, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4010 ms.
  - criterion-1: passed — Final app defines 10 labelled mock items LF-001..LF-010 with unique IDs, category, date found, description and status. It supports claim/status/myclaims; a second claim on a pending item creates a conflict flag and leaves both claims pending; accept marks the item returned and closes rival pending claims; a unique partial index plus BEGIN IMMEDIATE prevents a second accepted claim, including in the two-process race shown in trace-134; claims are refused on returned and disposed items. The demo transcript and 23 passing tests exercise these rules.
  - criterion-2: passed — State is stored in a SQLite file, and EVIDENCE.txt runs each command in a separate OS process, with the final state still present after restart. The code imports only Python standard-library modules, and README states no installs, internet connection, or external services are needed. The unittest suite also reopens the database to verify persistence.
  - criterion-3: passed — The application, README run instructions, demo_evidence.py, EVIDENCE.txt and unittest suite are delivered. EVIDENCE.txt shows rule-by-rule CLI runs for all four rules, including restart persistence; trace-143 shows 23 tests passing; trace-134 shows a real two-process concurrent accept race with exactly one accepted claim and one clean refusal.
  - Memory: ok; lessons=3

### 09_reusable_cups_fact_check — completed

Team: 09_reusable_cups_fact_check; source: custom; template: custom-e8e3f108c4564ce393d477f8b2b1a235; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 2, "member1": 0, "member2": 4, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-09_reusable_cups_fact_check-1.1` (subtask): execution=True; acceptance=failed; wall=207576 ms; active=207070 ms; stop=final_answer.
  - [Artifacts](scenarios/09_reusable_cups_fact_check/subtask-artifacts/run-e401ec754a6342d7-09_reusable_cups_fact_check-1.1)
  - Shared goal budget: {"model_calls_used": 34, "model_calls_left": 126, "active_seconds_left": 254.47, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.0, "phase": "execution", "base_model_calls": 34, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: failed — Member2 did compute the arithmetic and word counts and supplied review_findings with locations and proposed fixes, and it explicitly noted that the four MOCK source documents were absent and that the word count is sensitive to whether the table header/separator is excluded. But the brief required each of the five verification points to be reported as pass/fail with location. The final summary instead says 'both files pass the substantive checks' while also saying 'three moderate framing gaps ... need fixes' and 'Framing — mostly PASS'; it never gives a clear pass/fail for evidence discipline or audience fit, and it marks evidence discipline as passing despite its own open issue that the waste-audit claims ('4,000 cups/week' and 'paper cups are not recycled on campus') could not be checked because the mocks are not in the workspace. It also does not give locations for the arithmetic/word-count passes. The social-summary framing gaps are listed, but the required per-point pass/fail reporting is not fulfilled.
  - Memory: ok; lessons=4
- `run-e401ec754a6342d7-09_reusable_cups_fact_check-1` (goal): execution=True; acceptance=passed; wall=423163 ms; active=211370 ms; stop=final_answer.
  - [Artifacts](scenarios/09_reusable_cups_fact_check/artifacts/task-1)
  - [Delivery handoff](scenarios/09_reusable_cups_fact_check/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 47, "model_calls_left": 113, "active_seconds_left": 180.84, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.0, "phase": "execution", "base_model_calls": 47, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4000 ms.
  - criterion-1: passed — The delivered artifacts include a fact-check with a clear verdict, a compact three-row comparison table, and a social summary. Trace-136 records 499 words for the fact-check body excluding the table and 110 words for the social summary body, within the requested ranges.
  - criterion-2: passed — The verdict rejects 'always better' as an absolute claim, uses the mock break-even figures correctly (about 23 uses for the ceramic mug; about 120 hot / 60 cold for the steel cup), and treats the 40-use poll median as self-selected and limited to respondents. Greenhouse-gas figures are kept separate from water and waste, the text explicitly refuses to average the analyses into one universal break-even number, the materials are clearly labelled mock, and no product recommendation or invented evidence appears.
  - Memory: ok; lessons=2

### 10_clinic_cost_briefing — completed

Team: 10_clinic_cost_briefing; source: custom; template: custom-03dadfd9c0f14b80b0f42bc69cc5bcfd; memory policy: session_namespace.

Daily/custom tasks are reported separately from the six Mid Test tasks. Cross-session experience reuse is disabled; project state is isolated per session.

Memory record counts before: {"lead": 0, "member1": 0, "member2": 0, "member3": 0}; after: {"lead": 4, "member1": 0, "member2": 2, "member3": 0}.

Web observations: {"remote_attempts": 0, "cache_hits": 0, "circuit_blocks": 0}.

- `run-e401ec754a6342d7-10_clinic_cost_briefing-1.1` (subtask): execution=True; acceptance=passed; wall=116205 ms; active=115653 ms; stop=final_answer.
  - [Artifacts](scenarios/10_clinic_cost_briefing/subtask-artifacts/run-e401ec754a6342d7-10_clinic_cost_briefing-1.1)
  - Shared goal budget: {"model_calls_used": 13, "model_calls_left": 147, "active_seconds_left": 451.53, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 13, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=None ms.
  - delegated-work: passed — The handback fulfills the delegated fact-check: it reports exact word counts (briefing.md 484 words; social_post.txt 107 words), gives numbered material findings with file/location/proposed fix, states which checks pass, and explicitly records limitations (no web corroboration; limited word-count headroom). The supplied file artifacts and tool traces support the quoted contents and the scripted word-count results.
  - Memory: ok; lessons=2
- `run-e401ec754a6342d7-10_clinic_cost_briefing-1` (goal): execution=True; acceptance=passed; wall=201625 ms; active=81120 ms; stop=final_answer.
  - [Artifacts](scenarios/10_clinic_cost_briefing/artifacts/task-1)
  - [Delivery handoff](scenarios/10_clinic_cost_briefing/deliveries/task-1/delivery.md)
  - Execution segments: 1; historical revisions: 0. Same goal, not additional completion-rate entries.
  - Shared goal budget: {"model_calls_used": 25, "model_calls_left": 135, "active_seconds_left": 402.38, "subtasks_used": 1, "web_calls_used": 0, "human_wait_seconds": 4.01, "phase": "execution", "base_model_calls": 25, "recovery_rounds_used": 0, "recovery_rounds_left": 2, "recovery_calls_this_round": 0, "continuation_wait_seconds": 0.0, "model_call_cap": 200}; human waiting=4010 ms.
  - criterion-1: passed — The final lead artifacts deliver all three requested items: briefing.md, fee_table.md, and social_post.txt. Scripted checks in trace-75 and trace-78 report briefing.md at 498 words and social_post.txt at 114 words, within the required 400–500 and 80–120 ranges, and the fee table is present.
  - criterion-2: passed — The final artifacts consistently label all figures as mock and not published fees. The briefing and table state HKD 60 for full-time and HKD 250 for part-time consultations; 80% reimbursement for other medicines and laboratory tests up to HKD 2,000 per academic year with 90-day claims; automatic enrolment for full-time local/non-local students; and that exchange students are not enrolled. They flag the 2023 'free' FAQ as out of date, mark dental/physiotherapy fees as 'will be announced shortly' and unknown, and list remaining unknowns including part-time insurance status, at-cost medicine totals, lab totals beyond the HKD 150 floor, and consultation-fee reimbursability. The final text also avoids the earlier invented receipts/estimate procedure and 'All students' overreach.
  - Memory: ok; lessons=4

## Evidence and limitations

Each scenario directory contains config, full trace, stage-tagged runtime events, task artifact snapshots and judgments. New runs capture each subtask workspace before releasing its actor, and all goal workspaces before the next task. Historical runs may only have goal-level snapshots.

Model judgments are evidence-based assessments, not guaranteed ground truth. Inspect criterion evidence and independently verify critical behavior. Review/extraction time and tokens are reported separately from task execution.
