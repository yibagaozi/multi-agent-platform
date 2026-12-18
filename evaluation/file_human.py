"""A requester who answers through files, so a person or another program can reply mid-run.

Each question becomes `<scenario dir>/human/NNN-question.json`; the run waits until
`NNN-answer.txt` appears next to it. Waiting counts as human wait, not as goal time.
"""

import json
import threading
import time
from pathlib import Path


def file_human(directory, *, poll_s: float = 2.0, timeout_s: float = 1800.0, sleep=time.sleep,
               clock=time.monotonic):
    from orchestrator.team import NO_HUMAN

    folder = Path(directory) / "human"
    folder.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    count = [0]

    def answer(agent_id: str, request) -> dict:
        with lock:
            count[0] += 1
            number = count[0]
        question = folder / f"{number:03d}-question.json"
        reply = folder / f"{number:03d}-answer.txt"
        question.write_text(json.dumps({"agent_id": agent_id, "kind": request.kind, "tool": request.tool,
                                        "prompt": request.prompt}, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        deadline = clock() + timeout_s
        while clock() < deadline:
            if reply.exists():
                text = reply.read_text(encoding="utf-8").strip()
                if request.kind == "approval":
                    return {"approved": text.lower() in {"y", "yes"}, "answer": text}
                return {"answer": text}
            sleep(poll_s)
        if request.kind == "approval":
            return {"approved": False, "answer": "No reply in time: critical actions are off."}
        return {"answer": NO_HUMAN}

    return answer
