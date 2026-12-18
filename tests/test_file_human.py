import json
import threading

from evaluation.file_human import file_human
from orchestrator.agent import HumanRequest
from orchestrator.team import NO_HUMAN


def ask(kind="question", prompt="1. Pay tuition in one lump sum? Default: yes"):
    return HumanRequest(kind, "call-1", "ask_human", {"question": prompt}, prompt)


def test_question_waits_for_the_answer_file(tmp_path):
    human = file_human(tmp_path, poll_s=0.01)
    result = {}
    worker = threading.Thread(target=lambda: result.update(human("fund_manager", ask())))
    worker.start()
    question = tmp_path / "human" / "001-question.json"
    while not question.exists():
        pass
    assert json.loads(question.read_text())["agent_id"] == "fund_manager"
    (tmp_path / "human" / "001-answer.txt").write_text("Yes, in one payment.\n")
    worker.join(5)
    assert result == {"answer": "Yes, in one payment."}


def test_no_reply_in_time_falls_back_like_an_unattended_run(tmp_path):
    clock = iter(range(100)).__next__
    human = file_human(tmp_path, timeout_s=3, sleep=lambda _: None, clock=clock)
    assert human("lead", ask()) == {"answer": NO_HUMAN}
    assert human("lead", ask("approval", "git_push?"))["approved"] is False
    assert sorted(p.name for p in (tmp_path / "human").iterdir()) == ["001-question.json", "002-question.json"]
