import copy
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.config import load_suite, validate_suite
from evaluation.importer import import_midtest
from evaluation.judging import aggregate, review
from evaluation.metrics import summarize, token_totals
from evaluation.recording import Recorder
from evaluation.report import generate_report
from evaluation.runner import compare_suite, run_suite
from memory import MemoryStore
from orchestrator import Agent, AgentSpec, Team
from tests.fakes import ALL_TOOLS, FakeRuntime, call, fail, say

EXAMPLE = Path(__file__).resolve().parents[1] / "evaluation/examples/offline-suite.json"


def test_trace_preserves_long_content_human_pause_retry_and_is_failure_isolated(tmp_path):
    traces = []
    rt = FakeRuntime([call("ask_human", {"question": "Which name?"}),
                      call("read_file", {"path": "missing"}), say("x" * 1600)],
                     results={"read_file": fail("not_found", "missing")})
    agent = Agent(AgentSpec("dev", "prompt"), rt, on_trace=traces.append)
    pending = agent.run("t", "build")
    result = agent.resume(pending.suspension, answer="my-name")
    assert result.ok
    assert {"human_request", "human_reply", "agent_pause", "tool_result", "model_request"} <= {t["event"] for t in traces}
    assert next(t for t in traces if t["event"] == "agent_finish")["output"] == "x" * 1600
    assert next(t for t in traces if t["event"] == "human_reply")["answer"] == "my-name"

    def broken(event):
        raise RuntimeError("storage unavailable")

    assert Agent(AgentSpec("a", "p"), FakeRuntime([say("ok")]), on_trace=broken).run("t", "x").ok


def test_team_traces_retry_attempts_and_parallel_children(tmp_path):
    recorder = Recorder(tmp_path, "run", "scene")
    rt = FakeRuntime([], tools=ALL_TOOLS, root=tmp_path, scripts={
        "pm": [call("delegate", {"assignments": [{"agent": "dev-1", "task": "first"},
                                                    {"agent": "dev-2", "task": "second"}]}), say("done")],
        "dev-1": [RuntimeError("transient"), say("recovered")], "dev-2": [say("done")],
    })
    team = Team(rt, id_prefix="r", on_trace=recorder.trace)
    assert team.assign("work").ok
    finished = [t for t in recorder.traces if t["event"] == "task_finish"]
    assert len(finished) == 3
    attempts = [t for t in recorder.traces if t["event"] == "agent_start" and t["agent_id"] == "dev-1"]
    assert len({t["attempt_id"] for t in attempts}) == 2
    assert len([json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()]) == len(recorder.traces)


def test_metrics_separate_verification_waits_nested_time_and_overhead():
    records = [
        {"kind": "goal", "agent_id": "pm", "execution_ok": True, "acceptance_status": "failed", "wall_ms": 1000},
        {"kind": "goal", "agent_id": "pm", "execution_ok": True, "acceptance_status": "unjudged", "wall_ms": 2000},
        {"kind": "subtask", "agent_id": "dev", "execution_ok": True, "acceptance_status": "passed", "wall_ms": 900},
    ]
    result = summarize(records)
    assert result["execution_wall_ms"] == 3000
    assert result["goal"]["execution_success_rate"] == 1
    assert result["goal"]["confirmed_completion_rate"] == 0
    usage = {"prompt_tokens": 7, "completion_tokens": 3}
    totals = token_totals([{"kind": "llm", "tokens": usage, "stage": "execution"},
                           {"kind": "task", "tokens": usage, "stage": "execution"},
                           {"kind": "llm", "tokens": usage, "stage": "review"}])
    assert totals["execution"] == usage and totals["review"] == usage


def test_review_failure_missing_evidence_and_claim_only_are_not_success():
    criteria = [{"id": "c", "description": "software runs"}]
    evidence = [{"id": "claim", "kind": "dialogue", "text": "done"}]

    def model(*args, **kwargs):
        return SimpleNamespace(content=json.dumps({"criteria": [{"id": "c", "status": "passed",
                                          "evidence_ids": ["claim"], "reason": "Agent said done"}]}))

    assert review(criteria, task="build", evidence=evidence, chat=model, task_id="t")[0]["status"] == "unjudged"
    assert review(criteria, task="build", evidence=[], chat=lambda *a, **k: 1, task_id="t")[0]["status"] == "error"
    assert aggregate([]) == "unjudged"
    assert aggregate([{"status": "passed"}, {"status": "error"}]) == "error"


def test_review_drops_invented_evidence_ids_instead_of_erroring():
    criteria = [{"id": "c1", "description": "html deck"}, {"id": "c2", "description": "sources"}]
    evidence = [{"id": "trace-5", "kind": "observation", "text": "wrote deck.html (see e20)"},
                {"id": "artifact:lead/deck.html", "kind": "artifact", "text": "<html>...</html>"}]

    def model(*args, **kwargs):
        return SimpleNamespace(content=json.dumps({"criteria": [
            {"id": "c1", "status": "passed", "evidence_ids": ["artifact:lead/deck.html", "e20"],
             "reason": "Deck exists"},
            {"id": "c2", "status": "failed", "evidence_ids": ["e3", "e7"], "reason": "No sources"}]}))

    c1, c2 = review(criteria, task="deck", evidence=evidence, chat=model, task_id="t")
    assert c1["status"] == "passed" and c1["evidence_ids"] == ["artifact:lead/deck.html"]
    assert c1["ignored_evidence_ids"] == ["e20"]
    # Only invented citations left: the verdict is not supported, so it is unjudged, not an error.
    assert c2["status"] == "unjudged" and c2["ignored_evidence_ids"] == ["e3", "e7"]


def test_import_preserves_all_original_role_and_task_text(tmp_path):
    archive = tmp_path / "test.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("__MACOSX/._README.md", "ignored")
        for number in range(1, 4):
            folder = f"scenario_{number}_example 2"
            roles = "| Agent ID | Role |\n|---|---|\n" + "\n".join(f"| `a{i}` | Role {i} |" for i in range(4))
            roles += "\n" + "\n".join(f"```text\nOriginal prompt {i} 场景{number}\n```" for i in range(4))
            stream.writestr(f"{folder}/01_role_initialization.md", roles)
            for task in (1, 2):
                stream.writestr(f"{folder}/{task + 1:02d}_task_{task}.md", f"```text\nTask {task} 场景{number}\n```")
    suite = load_suite(import_midtest(archive, tmp_path / "suite"))
    assert len(suite["scenarios"]) == 3
    assert all(len(s["members"]) == 4 for s in suite["scenarios"])
    assert suite["scenarios"][1]["members"][2]["prompt"] == "Original prompt 2 场景2"
    assert suite["scenarios"][2]["tasks"][1]["prompt"] == "Task 2 场景3"


def test_new_scene_only_needs_config_and_rejects_invalid_identifiers():
    suite = load_suite(EXAMPLE)
    second = copy.deepcopy(suite["scenarios"][0])
    second["id"] = "future-test"
    suite["scenarios"].append(second)
    assert len(validate_suite(suite)["scenarios"]) == 2
    second["id"] = "../outside"
    with pytest.raises(ValueError):
        validate_suite(suite)


def test_offline_cli_preserves_context_artifacts_and_isolates_scenarios(tmp_path):
    suite = load_suite(EXAMPLE)
    other = copy.deepcopy(suite["scenarios"][0])
    other["id"] = "second-scene"
    suite["scenarios"].append(other)
    suite_file = tmp_path / "suite.json"
    suite_file.write_text(json.dumps(suite), encoding="utf-8")
    directory = run_suite(suite_file, out=tmp_path / "runs", memory_root=tmp_path / "memory",
                          mode="offline", sandbox="local", human="unattended", judge="off", consolidate="off")
    report = generate_report(directory)
    assert report["summary"]["goal"]["assigned"] == 4
    assert report["summary"]["goal"]["confirmed_completed"] == 4
    first_dir = directory / "scenarios/continuity-demo"
    assert (first_dir / "artifacts/first/lead/notes.txt").read_text() == "first task"
    assert (first_dir / "artifacts/second/lead/notes.txt").read_text() == "first task\nsecond task"
    traces = [json.loads(line) for line in (first_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    starts = [t for t in traces if t["event"] == "agent_start"]
    assert len(starts) == 2
    assert any(m.get("content") == "Created notes.txt." for m in starts[1]["messages"])
    assert (directory / "scenarios/second-scene/artifacts/first/lead/notes.txt").read_text() == "first task"
    assert report["run"]["mode"] == "offline"
    assert (directory / "report.md").exists()


def test_parallel_scenarios_finish_like_sequential_ones(tmp_path):
    suite = load_suite(EXAMPLE)
    other = copy.deepcopy(suite["scenarios"][0])
    other["id"] = "second-scene"
    suite["scenarios"].append(other)
    suite_file = tmp_path / "suite.json"
    suite_file.write_text(json.dumps(suite), encoding="utf-8")
    options = dict(out=tmp_path / "runs", memory_root=tmp_path / "memory", mode="offline",
                   sandbox="local", judge="off", consolidate="off")
    directory = run_suite(suite_file, human="unattended", parallel=True, **options)
    report = generate_report(directory)
    assert report["summary"]["goal"]["confirmed_completed"] == 4
    assert (directory / "scenarios/second-scene/artifacts/second/lead/notes.txt").read_text() == "first task\nsecond task"
    with pytest.raises(ValueError):
        run_suite(suite_file, human="interactive", parallel=True, **options)


def test_model_error_does_not_abort_next_task_and_claimed_success_fails_check(tmp_path):
    suite = load_suite(EXAMPLE)
    scene = suite["scenarios"][0]
    scene["offline_responses"]["lead"] = [
        {"error": "temporary outage"},
        {"tool_calls": [{"id": "fin", "name": "finish",
                         "args": {"summary": "all done", "artifacts": [], "checks": [], "open_issues": []}}]},
    ]
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite), encoding="utf-8")
    directory = run_suite(path, out=tmp_path / "runs", memory_root=tmp_path / "memory",
                          mode="offline", sandbox="local", human="unattended", judge="off", consolidate="off")
    report = generate_report(directory)
    records = report["scenarios"][0]["records"]
    assert len(records) == 2
    assert not records[0]["execution_ok"]
    assert records[1]["execution_ok"] and records[1]["acceptance_status"] == "failed"
    assert report["summary"]["goal"]["confirmed_completion_rate"] == 0


def test_comparison_starts_from_same_seed_without_modifying_original_memory(tmp_path):
    root = tmp_path / "memory"
    store = MemoryStore(root, "continuity-demo")
    store.add("lead", "Text notes should preserve previous lines", category="project_state",
              source_task="seed", evidence=[{"id": "seed", "text": "Verified prior file"}])
    directory = compare_suite(EXAMPLE, out=tmp_path / "comparisons", memory_root=root,
                              mode="offline", sandbox="local", human="unattended", judge="off", consolidate="off")
    assert len(store.list("lead")) == 1
    for arm in ("on", "off"):
        initial = MemoryStore(directory / f"memory-{arm}", "continuity-demo").list("lead")
        assert initial == store.list("lead")
    comparison = json.loads((directory / "comparison.json").read_text())
    for path in comparison["runs"].values():
        assert (Path(path) / "report.md").exists()
    for arm, run in comparison["runs"].items():
        content = (Path(run) / "scenarios/continuity-demo/trace.jsonl").read_text(encoding="utf-8")
        assert ("Text notes should preserve previous lines" in content) == (arm == "on")


def test_post_review_lessons_reach_next_task_without_recursive_callbacks(tmp_path):
    suite = load_suite(EXAMPLE)
    lesson = {"lessons": [{"category": "success", "content": "When updating notes preserve existing lines",
                            "evidence_ids": ["acceptance"], "tags": ["notes"]}]}
    suite["scenarios"][0]["offline_responses"]["memory-consolidator"] = [
        {"content": json.dumps(lesson)}, {"content": json.dumps({"lessons": []})}]
    config = tmp_path / "suite.json"
    config.write_text(json.dumps(suite), encoding="utf-8")
    directory = run_suite(config, out=tmp_path / "runs", memory_root=tmp_path / "memory",
                          mode="offline", sandbox="local", human="unattended", judge="off")
    report = generate_report(directory)
    scene = report["scenarios"][0]
    assert scene["records"][0]["consolidation"]["status"] == "ok"
    assert scene["memory_before"]["lead"] == 0 and scene["memory_after"]["lead"] == 1
    traces = [json.loads(line) for line in (directory / "scenarios/continuity-demo/trace.jsonl").read_text(encoding="utf-8").splitlines()]
    starts = [trace for trace in traces if trace["event"] == "agent_start"]
    assert "preserve existing lines" in starts[1]["messages"][0]["content"]
    assert report["tokens"]["consolidation"]["prompt_tokens"] == 2
    assert (directory / "final_memory/continuity-demo/lead.sqlite3").exists()


def test_review_error_is_reported_and_later_task_still_runs(tmp_path):
    suite = load_suite(EXAMPLE)
    scene = suite["scenarios"][0]
    for task in scene["tasks"]:
        task["criteria"] = [{"id": "preserved", "description": "The requested text is present"}]
    scene["offline_responses"]["evaluation-judge"] = [
        {"error": "review unavailable"},
        {"content": json.dumps({"criteria": [{"id": "preserved", "status": "passed",
                    "evidence_ids": ["check-1"], "reason": "The independent content check passed"}]})}]
    config = tmp_path / "suite.json"
    config.write_text(json.dumps(suite), encoding="utf-8")
    directory = run_suite(config, out=tmp_path / "runs", memory_root=tmp_path / "memory",
                          mode="offline", sandbox="local", human="unattended", consolidate="off")
    report = generate_report(directory)
    assert [r["acceptance_status"] for r in report["scenarios"][0]["records"]] == ["error", "passed"]
    assert report["summary"]["goal"]["confirmed_completion_rate"] == 0.5
    assert report["tokens"]["execution"]["prompt_tokens"] == 5
    assert report["tokens"]["review"]["prompt_tokens"] == 1


def test_missing_live_key_records_blocked_goals_without_starting_api(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("HKGAI_KEY", raising=False)
    directory = run_suite(EXAMPLE, out=tmp_path / "runs", memory_root=tmp_path / "memory",
                          mode="live", sandbox="local", human="unattended")
    report = generate_report(directory)
    assert report["summary"]["goal"]["blocked"] == 2
    assert report["summary"]["goal"]["assigned"] == 2
    assert report["scenarios"][0]["status"] == "blocked"
    assert not Path(report["scenarios"][0]["model"]["sandbox_root"]).exists()


def test_missing_worker_results_remain_in_report_denominator(tmp_path):
    from evaluation.recording import write_json
    suite = load_suite(EXAMPLE)
    write_json(tmp_path / "suite.json", suite)
    write_json(tmp_path / "run.json", {"run_id": "missing-run", "mode": "offline", "human": "unattended",
                                      "memory": "off", "scenario_ids": ["continuity-demo"]})
    report = generate_report(tmp_path)
    assert report["summary"]["goal"]["assigned"] == 2
    assert report["summary"]["goal"]["blocked"] == 2


def test_docker_preflight_is_bounded_and_records_blocked_results(tmp_path, monkeypatch):
    import runtime
    from evaluation import worker
    suite = load_suite(EXAMPLE)
    job = {"scene": suite["scenarios"][0], "mode": "live", "directory": str(tmp_path), "run_id": "r"}
    (tmp_path / "job.json").write_text(json.dumps(job), encoding="utf-8")
    monkeypatch.setattr(runtime.config, "LLM_API_KEY", "test-placeholder-not-a-real-key")
    monkeypatch.setattr(runtime.config, "SANDBOX_MODE", "docker")

    def unavailable(command, **kwargs):
        assert kwargs["timeout"] == 15
        return SimpleNamespace(returncode=1, stderr="Docker unavailable")

    monkeypatch.setattr(worker.subprocess, "run", unavailable)
    assert worker.main(["--job", str(tmp_path / "job.json")]) == 2
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["status"] == "blocked" and len(result["records"]) == 2


def test_interrupted_consolidation_preserves_completed_execution(tmp_path, monkeypatch):
    from evaluation.worker import run_scenario
    suite = load_suite(EXAMPLE)
    scene = suite["scenarios"][0]
    scene["tasks"] = [{"id": "one", "prompt": "Answer a simple question", "checks": [], "criteria": []}]
    rt = FakeRuntime([say("answer")], tools=ALL_TOOLS, root=tmp_path / "sandboxes")
    rt.subscribe = lambda callback: None
    rt.config = SimpleNamespace(SANDBOX_ROOT=tmp_path / "sandboxes", SANDBOX_MODE="local",
                               LLM_MODEL="fake", LLM_API_KEY="", LLM_MAX_TOKENS=64, LLM_TIMEOUT_S=1)

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(MemoryStore, "consolidate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_scenario(scene, rt, tmp_path / "run", run_id="checkpoint-test",
                     memory_root=tmp_path / "memory", mode="offline", human_mode="unattended", judge_enabled=False)
    saved = json.loads((tmp_path / "run/result.json").read_text())
    assert saved["records"][0]["execution_ok"]
    assert saved["records"][0]["output"] == "answer"
    assert saved["records"][0]["acceptance_status"] == "unjudged"
    assert saved["records"][0]["consolidation"]["status"] == "pending"


def test_judge_asks_for_room_to_think_before_its_json_verdict():
    from evaluation.judging import review
    from memory.store import REVIEW_MAX_TOKENS
    seen = {}

    def chat(messages, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(content='{"criteria":[{"id":"c1","status":"passed","evidence_ids":["trace-1"],'
                                       '"reason":"shown"}]}')

    verdicts = review([{"id": "c1", "description": "done"}], task="t",
                      evidence=[{"id": "trace-1", "kind": "trace", "text": "done"}], chat=chat, task_id="t1")
    assert verdicts[0]["status"] != "error", verdicts
    assert seen["max_tokens"] == REVIEW_MAX_TOKENS > 8192


@pytest.mark.parametrize("replies, status, calls", [
    (["", '{"criteria":[{"id":"c1","status":"failed","evidence_ids":["trace-1"],"reason":"shown"}]}'], "failed", 2),
    ([None, ""], "error", 2),  # one retry, then report the error
    (["not json"], "error", 1),
])
def test_judge_retries_once_when_reasoning_used_up_the_reply(replies, status, calls):
    from evaluation.judging import review
    seen = []

    def chat(messages, **kwargs):
        seen.append((messages, kwargs["temperature"]))
        return SimpleNamespace(content=replies[len(seen) - 1])

    verdicts = review([{"id": "c1", "description": "done"}], task="t",
                      evidence=[{"id": "trace-1", "kind": "trace", "text": "done"}], chat=chat, task_id="t1")
    assert verdicts[0]["status"] == status and len(seen) == calls
    if calls == 2:
        assert len(seen[0][0]) == 2 and "Reason briefly" in seen[1][0][-1]["content"]
        assert seen[0][1] == 0 < seen[1][1]
