"""Read instructor task text verbatim; never execute content from the ZIP."""

import json
import re
import zipfile
from pathlib import Path

from .config import validate_suite


RUBRICS = [
    [
        ["Availability, booking and cancellation work, including overlap prevention and consistent cancelled records.",
         "Runnable software and clear usage/demonstration instructions are delivered; functional claims have execution evidence."],
        ["The existing booking system is extended, and the dashboard uses its actual booking records.",
         "Date filtering, per-room booking frequency, reserved duration, busiest days/times and cancellations are shown with clear interactive charts/summaries."],
    ],
    [
        ["A specific recent, verifiable HKUST-campus AI event is investigated with identifiable sources and accurate claims.",
         "The report explains what happened and why it matters to students/faculty, with content adapted for different publication channels."],
        ["The detector-reliability claim is defined and assessed against identifiable research evidence, including limitations and conflicting evidence.",
         "The fact-check gives an evidence-supported conclusion and remaining uncertainty for students and faculty."],
    ],
    [
        ["The simulated US-stock allocation accounts for the HKD 1,000,000 client, their clarified objectives, horizon and risk preferences (or explicit unresolved assumptions).",
         "Research supports allocation reasons; suitability, key risks and a client-understandable introduction are included. No real trades are required."],
        ["The end-of-2026 semiconductor outlook uses dated research, distinguishes facts and forecasts, and explains investment implications and key risks.",
         "An HTML slide deck exists, with usable browser presentation/navigation; research scope and structure suit the fund team."],
    ],
]


def import_midtest(zip_path: str | Path, out: str | Path) -> Path:
    out = Path(out)
    scenes = []
    with zipfile.ZipFile(zip_path) as archive:
        names = [n for n in archive.namelist() if not n.startswith("__MACOSX/")]
        roles = sorted(n for n in names if n.endswith("/01_role_initialization.md"))
        if len(roles) != 3:
            raise ValueError("Expected three Mid Test role initialization files")
        for index, role_file in enumerate(roles):
            folder = role_file.rsplit("/", 1)[0]
            sid = re.sub(r"\s+\d+$", "", folder.rsplit("/", 1)[-1])
            role_text = archive.read(role_file).decode("utf-8-sig")
            roster = re.findall(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|", role_text, re.M)
            prompts = re.findall(r"```text\s*\n(.*?)```", role_text, re.S)
            if len(roster) != 4 or len(prompts) != 4:
                raise ValueError(f"Expected four role prompts in {role_file}")
            members = [{"id": aid, "title": title, "prompt": prompt.strip()}
                       for (aid, title), prompt in zip(roster, prompts)]
            tasks = []
            for number in (1, 2):
                path = f"{folder}/{number + 1:02d}_task_{number}.md"
                text = archive.read(path).decode("utf-8-sig")
                blocks = re.findall(r"```text\s*\n(.*?)```", text, re.S)
                if len(blocks) != 1:
                    raise ValueError(f"Missing task text in {path}")
                task = {"id": f"task-{number}", "prompt": blocks[0].strip(),
                        "criteria": [{"id": f"criterion-{i + 1}", "description": description}
                                     for i, description in enumerate(RUBRICS[index][number - 1])],
                        "checks": []}
                if index == 2 and number == 2:
                    task["checks"].append({"type": "file_exists", "path": "**/*.html"})
                tasks.append(task)
            scenes.append({"id": sid, "lead": members[0]["id"], "members": members,
                           "tasks": tasks, "source": folder})
    suite = validate_suite({"version": 1, "title": "Instructor Mid Test", "scenarios": scenes})
    out.mkdir(parents=True, exist_ok=True)
    target = out / "suite.json"
    target.write_text(json.dumps(suite, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
