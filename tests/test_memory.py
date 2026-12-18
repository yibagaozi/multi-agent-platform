import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from memory import MemoryStore
from memory.store import snapshot_memory
from orchestrator import Agent, AgentSpec
from tests.fakes import FakeRuntime, say


def add(store, agent="dev", content="预约统计需要排除取消记录 booking cancellation"):
    return store.add(agent, content, category="failure", source_task="task-1",
                     evidence=[{"id": "err-1", "kind": "error", "text": "Cancelled record counted"}])


def test_private_persistent_bilingual_retrieval_and_provenance(tmp_path):
    store = MemoryStore(tmp_path, "rooms")
    key = add(store)
    reopened = MemoryStore(tmp_path, "rooms")
    assert key in reopened("dev", "会议室取消预约统计")
    assert "source=task-1" in reopened("dev", "booking cancellation")
    assert reopened("qa", "booking cancellation") == ""
    assert MemoryStore(tmp_path, "news")("dev", "booking cancellation") == ""
    assert reopened("dev", "unrelated semiconductors") == ""


def test_retrieval_limits_and_duplicate_update(tmp_path):
    store = MemoryStore(tmp_path, "s", max_chars=3000)
    for number in range(5):
        add(store, content=f"booking lesson {number} " + "x" * 1800)
    add(store, content="booking lesson 0 " + "x" * 1800)
    assert len(store.list("dev")) == 5
    assert len(store("dev", "booking")) <= 3000


def test_concurrent_writes_and_snapshot(tmp_path):
    store = MemoryStore(tmp_path / "source", "s")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: add(store, content=f"booking failure {n}"), range(12)))
    snapshot_memory(tmp_path / "source", tmp_path / "backup")
    assert len(MemoryStore(tmp_path / "backup", "s").list("dev")) == 12


@pytest.mark.parametrize("agent,namespace", [("../dev", "s"), ("dev", "../s")])
def test_memory_paths_cannot_escape(tmp_path, agent, namespace):
    with pytest.raises(ValueError):
        add(MemoryStore(tmp_path, namespace), agent=agent)


def test_success_and_requirements_need_the_right_evidence(tmp_path):
    store = MemoryStore(tmp_path, "s")
    with pytest.raises(ValueError):
        store.add("dev", "It worked", category="success", source_task="t",
                  evidence=[{"id": "claim", "kind": "observation", "text": "Agent said done"}])
    with pytest.raises(ValueError):
        store.add("dev", "Use port 80", category="requirement", source_task="t",
                  evidence=[{"id": "claim", "kind": "observation", "text": "Agent guessed"}])


def test_consolidation_validates_evidence_and_model_failure(tmp_path):
    store = MemoryStore(tmp_path, "s")
    evidence = [{"id": "err", "kind": "error", "text": "Overlap test failed"}]

    def model(messages, **kwargs):
        return SimpleNamespace(content=json.dumps({"lessons": [{"category": "failure",
            "content": "Check overlapping booking intervals", "evidence_ids": ["err"], "tags": ["booking"]}]}))

    assert store.consolidate("dev", "t", acceptance="failed", evidence=evidence, chat=model)["status"] == "ok"
    assert "overlapping" in store("dev", "booking")

    def unavailable(*args, **kwargs):
        raise RuntimeError("API offline")

    failed = store.consolidate("dev", "t2", acceptance="unjudged", evidence=evidence, chat=unavailable)
    assert failed["status"] == "error" and len(store.list("dev")) == 1

    def invented(*args, **kwargs):
        return SimpleNamespace(content=json.dumps({"lessons": [{"category": "failure",
            "content": "invented", "evidence_ids": ["does-not-exist"]}]}))

    assert store.consolidate("dev", "t3", acceptance="failed", evidence=evidence, chat=invented)["status"] == "error"
    assert len(store.list("dev")) == 1


def test_consolidation_keeps_valid_lessons_and_drops_invented_ids(tmp_path):
    store = MemoryStore(tmp_path, "s")
    evidence = [{"id": "err", "kind": "error", "text": "Overlap test failed"},
                {"id": "trace-3", "kind": "observation", "text": "Read booking.py"}]

    def model(messages, **kwargs):
        return SimpleNamespace(content=json.dumps({"lessons": [
            {"category": "failure", "content": "Check overlapping intervals", "evidence_ids": ["err", "e12", {"id": "e3"}]},
            {"category": "failure", "content": "Agent-internal reference only", "evidence_ids": ["e29"]},
            {"category": "failure", "content": "No error evidence", "evidence_ids": ["trace-3"]},
        ]}))

    result = store.consolidate("dev", "t", acceptance="failed", evidence=evidence, chat=model)
    assert result["status"] == "ok" and len(result["added"]) == 1
    assert result["rejected"] == ["Unknown or missing evidence IDs", "Unsupported failure lesson"]
    [kept] = store.list("dev")
    assert "overlapping" in kept["content"] and [e["id"] for e in kept["evidence"]] == ["err"]


def test_real_memory_callback_is_injected(tmp_path):
    store = MemoryStore(tmp_path, "s")
    key = add(store, agent="coder")
    runtime = FakeRuntime([say("done")])
    result = Agent(AgentSpec("coder", "Write code"), runtime, memory=store).run("t", "booking cancellation")
    assert result.ok
    assert key in runtime.chat_calls[0]["messages"][0]["content"]
