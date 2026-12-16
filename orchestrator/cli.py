"""Minimal command-line chat with the team. Run from the project root:

    python -m orchestrator            start; needs LLM_API_KEY
    python -m orchestrator --quiet    same, without the live tool-call lines
"""

from __future__ import annotations

import sys

from .agent import HumanRequest
from .team import Team

HELP = """Commands:
  <message>              say something in the group chat; @agent-id addresses one teammate
  /dm <agent> <message>  private message to one agent
  /agents                list the team
  /help                  show this
  /quit                  leave"""


def terminal_human(agent_id: str, request: HumanRequest) -> dict:
    if request.kind == "approval":
        answer = input(f"\n  [{agent_id}] {request.prompt} [y/N] ").strip().lower()
        if answer in ("y", "yes"):
            return {"approved": True}
        return {"approved": False, "answer": input("  reason (optional): ").strip()}
    return {"answer": input(f"\n  [{agent_id}] asks: {request.prompt}\n  you> ")}


def show_post(speaker: str, text: str) -> None:
    if speaker != "human":
        print(f"\n{speaker}> {text}")


def show_event(event: dict) -> None:
    if event["kind"] == "tool":
        status = "ok" if event["ok"] else event["error_type"]
        print(f"    · {event['agent_id']}: {event['name']} -> {status}")


def handle(team: Team, line: str) -> bool:
    """Act on one line of input. Returns False when the user wants to leave."""
    if line in ("/quit", "/exit"):
        return False
    if line == "/help":
        print(HELP)
    elif line == "/agents":
        for member in team.members.values():
            lead = " (lead)" if member.agent_id == team.lead else ""
            print(f"  {member.agent_id}{lead}: {member.role.summary}")
    elif line.startswith("/dm"):
        parts = line.split(maxsplit=2)
        if len(parts) < 3 or parts[1] not in team.members:
            print("usage: /dm <agent> <message>   (see /agents)")
        else:
            res = team.direct_message(parts[1], parts[2])
            print(f"\n{parts[1]} (private)> {res.output}")
            if not res.ok:
                print(f"  (stopped: {res.stop_reason})")
    elif line.startswith("/"):
        print(f"unknown command {line.split()[0]}; try /help")
    else:
        res = team.group_message(line)  # replies arrive through show_post
        if not res.ok:
            print(f"  (stopped: {res.stop_reason})")
    return True


def main(argv: list[str] | None = None) -> None:
    import runtime

    if not runtime.config.LLM_API_KEY:
        sys.exit("Set LLM_API_KEY first.")
    args = sys.argv[1:] if argv is None else argv
    if "--quiet" not in args:
        runtime.subscribe(show_event)
    team = Team(runtime, human=terminal_human, on_message=show_post)
    print(HELP)
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if line and not handle(team, line):
            break
