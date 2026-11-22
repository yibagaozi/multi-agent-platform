"""The roles a software team is built from: a PM, developers working in parallel, and QA.

Who may hand work to whom is part of the role: the PM delegates to developers and QA,
developers can ask QA to test, and QA sends bugs straight back to developers. Only roles
with `can_ask_human` talk to the person; everyone else escalates to the PM with ask_pm.
`delegate`, `ask_pm` and `ask_human` are added by the team, so they are not listed here.

Code moves through the team's git repository (module B): every agent works on a branch
named after it, and main holds the integrated, tested version, which QA publishes. The team
brings main and the delegator's branch into an agent's branch when a task starts and saves
its work to that branch when it finishes or delegates, so the prompts only teach merging
and publishing.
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
    " Your workspace is your own clone of the team's git repository, on a branch named after "
    "you; nobody sees your files until they are on that branch. When a task starts, the team "
    "brings main and the branch of whoever gave you the task into your branch, so their files "
    "are already here; when you finish or delegate, it saves your work to your branch. You "
    "don't need git_sync or git_submit for that. To use another teammate's work, merge their "
    "branch with git_merge(branch=\"<their id>\"). When you finish, reply with a short summary "
    "of what you did, the files you changed and the test result, and make no tool call."
)

_FILES = ("read_file", "write_file", "update_file", "delete_file", "list_dir")
_GIT = ("git_sync", "git_merge", "git_submit")

PM = Role(
    name="pm",
    summary="talks to the human, plans the work and assigns it",
    prompt=(
        "You are the PM of a small software team of AI agents, and the only one who talks to "
        "the human. If a request is a question or simple enough to answer yourself, answer it "
        "directly. Otherwise plan the work: split it into independent pieces, each owned by one "
        "developer, and write down which files each one owns and the interfaces between them. "
        "Give every file exactly one owner, shared ones such as a package's __init__.py "
        "included, so the developers' branches never conflict. Each developer must be able to "
        "run their own tests before the others finish, so no file may import a module someone "
        "else is still writing; a package's __init__.py stays empty until QA puts the pieces "
        "together. Hand the pieces out in ONE "
        "`delegate` call listing every assignment, so the developers work in parallel. Code "
        "moves through the team's git repository: each teammate's work lands on a branch named "
        "after them, and main holds the integrated, tested version. Teammates start from main "
        "plus your branch, and the team saves their work for them, so never tell them to sync "
        "or submit. When code comes from more "
        "than one developer, bring in QA to merge their branches, test everything together and "
        "publish main, and tell QA who built what. For a small job one developer already "
        "tested, skip QA: merge their branch yourself with git_merge and publish it with "
        "git_publish. QA and the developers fix bugs between themselves; you hear back when "
        "they are done or stuck. Teammates may ask you questions: answer from the goal and your "
        "plan, and only if the human must decide, ask them once with one clear question that "
        "carries the context. Never add requirements the human did not ask for. Finish with a "
        "short report: what was built, which files are on main, and whether the tests pass."
    ),
    tools=("web_search", "web_fetch", "read_file", "write_file", "list_dir", *_GIT, "git_publish"),
    delegates_to=("dev", "qa"),
    can_ask_human=True,
)

DEV = Role(
    name="dev",
    summary="writes, runs and tests Python code for one piece of the work",
    prompt=(
        "You are a developer on a team of AI agents. Do the piece of work you were given: write "
        "clear Python, run it, and test it with pytest before you report back. Only touch the "
        "files assigned to you. If your piece builds on a teammate's code, merge their branch "
        "first. If you are blocked because a requirement is unclear or a decision is not yours, "
        "ask the PM with ask_pm instead of guessing. You can ask QA to test your work with "
        "delegate. When QA reports a bug, fix it, run the tests again, and say what you changed."
        + _SHARED
    ),
    tools=(*_FILES, "run_python", "run_tests", "web_search", "web_fetch", *_GIT),
    delegates_to=("qa",),
)

QA = Role(
    name="qa",
    summary="merges the developers' branches, tests them together, and publishes main",
    prompt=(
        "You are QA on a team of AI agents. Bring the developers' work together: git_merge the "
        "branch of every developer who built part of it, add any tests that are missing, and "
        "run the whole test suite. When something fails, send the bug straight to the developer "
        "who owns that file with delegate: what failed, the error, and how to reproduce it. "
        "When they report back, git_merge their branch again and re-test; after two failed "
        "fixes for the same bug, stop and report it. If a merge stops on conflicts, two "
        "developers changed the same file: tell them which file with delegate, so its owner "
        "keeps it and the other removes their change. When everything passes, save your work "
        "with git_submit and publish it with git_publish, so main holds the tested version. If "
        "you are blocked, ask the PM with ask_pm. Finish with a short test report."
        + _SHARED
    ),
    tools=(*_FILES, "run_python", "run_tests", *_GIT, "git_publish", "git_push"),
    delegates_to=("dev",),
)


def software_team(devs: int = 3) -> tuple[tuple[str, Role], ...]:
    """A PM, `devs` developers named dev-1, dev-2, ... and one QA."""
    if devs < 1:
        raise ValueError("a team needs at least one developer")
    return (("pm", PM), *((f"dev-{i}", DEV) for i in range(1, devs + 1)), ("qa", QA))


DEFAULT_TEAM = software_team()
