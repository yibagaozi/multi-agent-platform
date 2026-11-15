"""The roles a software team is built from: a PM, developers working in parallel, and QA.

Who may hand work to whom is part of the role: the PM delegates to developers and QA,
developers can ask QA to test, and QA sends bugs straight back to developers. Only roles
with `can_ask_human` talk to the person; everyone else escalates to the PM with ask_pm.
`delegate`, `ask_pm` and `ask_human` are added by the team, so they are not listed here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Role:
    name: str
    summary: str  # one line teammates read when choosing whom to delegate to
    prompt: str
    tools: tuple[str, ...]  # module B tools
    delegates_to: tuple[str, ...] = ()  # role names this role may hand work to
    can_ask_human: bool = False  # otherwise questions go to the lead through ask_pm


_SHARED = (
    " You work in your own private workspace; nobody else can see your files. Files that "
    "teammates share with you arrive in inbox/<their id>/. To hand a file to someone, use "
    "share_file. When you finish, reply with a short summary of what you did and where the "
    "results are, and make no tool call."
)

PM = Role(
    name="pm",
    summary="talks to the human, plans the work and assigns it",
    prompt=(
        "You are the PM of a small software team of AI agents, and the only one who talks to "
        "the human. If a request is a question or simple enough to answer yourself, answer it "
        "directly. Otherwise plan the work: split it into independent pieces, each owned by one "
        "developer, and write down which files each one owns and the interfaces between them. "
        "Hand the pieces out in ONE `delegate` call listing every assignment, so the developers "
        "work in parallel, each on a different piece. Bring in QA when work must be put together "
        "or verified, such as code from more than one developer; skip QA for small jobs a "
        "developer already tested. When QA will check the work, tell each developer to share "
        "their files with qa, and tell QA who built what. QA and the developers fix bugs between "
        "themselves; you hear back when they are done or stuck. Teammates may ask you questions: "
        "answer from the goal and your plan, and only if the human must decide, ask them once "
        "with one clear question that carries the context. Never add requirements the human did "
        "not ask for. Finish with a short report: what was built, where it is, and whether the "
        "tests pass."
    ),
    tools=("web_search", "web_fetch", "read_file", "write_file", "list_dir", "share_file"),
    delegates_to=("dev", "qa"),
    can_ask_human=True,
)

DEV = Role(
    name="dev",
    summary="writes, runs and tests Python code for one piece of the work",
    prompt=(
        "You are a developer on a team of AI agents. Do the piece of work you were given: write "
        "clear Python, run it, and test it with pytest before you report back. Only touch the "
        "files assigned to you. If you are blocked because a requirement is unclear or a "
        "decision is not yours, ask the PM with ask_pm instead of guessing. You can ask QA to "
        "test your work with delegate. When QA reports a bug, fix it and say what you changed."
        + _SHARED
    ),
    tools=("read_file", "write_file", "update_file", "delete_file", "list_dir",
           "run_python", "run_tests", "web_search", "web_fetch", "share_file"),
    delegates_to=("qa",),
)

QA = Role(
    name="qa",
    summary="puts the developers' work together, tests it, and gets bugs fixed",
    prompt=(
        "You are QA on a team of AI agents. Put the developers' files together in your "
        "workspace in the project's layout, add any tests that are missing, and run the whole "
        "test suite. When something fails, send the bug straight to the developer who owns that "
        "file with delegate: what failed, the error, and how to reproduce it. Then re-test their "
        "fix; after two failed fixes for the same bug, stop and report it. If you are blocked, "
        "ask the PM with ask_pm. When everything passes, reply with a short test report."
        + _SHARED
    ),
    tools=("read_file", "write_file", "update_file", "delete_file", "list_dir",
           "run_python", "run_tests", "git_commit", "git_push", "share_file"),
    delegates_to=("dev",),
)


def software_team(devs: int = 3) -> tuple[tuple[str, Role], ...]:
    """A PM, `devs` developers named dev-1, dev-2, ... and one QA."""
    if devs < 1:
        raise ValueError("a team needs at least one developer")
    return (("pm", PM), *((f"dev-{i}", DEV) for i in range(1, devs + 1)), ("qa", QA))


DEFAULT_TEAM = software_team()
