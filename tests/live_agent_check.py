"""Live check of module A's agent loop on the real runtime and model.

Needs LLM_API_KEY (plus LLM_BASE_URL / LLM_MODEL when not B's defaults). From the project root:
    python -m tests.live_agent_check            run the built-in single-agent scenarios
    python -m tests.live_agent_check "a task"   run one task, answering the agent in the terminal
    python -m tests.live_agent_check --team     give the whole team a goal (optionally pass one)

Sandboxes are module B's: Docker containers by default, plain folders with SANDBOX_MODE=local.
Team runs decline every critical action and finish by showing the team repository.
"""

import json
import subprocess
import sys
import time

import runtime
from orchestrator import Agent, AgentSpec, HumanRequest, RunResult, Team, auto_human
from runtime import config, sandbox

TEAM_GOAL = (
    "Build a small Python package `textstats` with two functions in separate modules: "
    "word_count(text) in words.py and char_count(text, ignore_spaces=False) in chars.py, each "
    "with pytest tests. Make sure the whole package is checked before you report."
)

SYSTEM = (
    "You are an agent working alone in a private workspace. Use the tools to complete the "
    "task, then reply with a short summary and no tool call."
)
TOOLS = ["read_file", "write_file", "update_file", "delete_file", "list_dir", "run_python", "run_tests"]

SCENARIOS = [
    {
        "name": "code",
        "task": "Write fib.py with a function fib(n) returning the n-th Fibonacci number "
                "(fib(0) == 0, fib(1) == 1), write test_fib.py for it, and make the tests pass.",
        "verify": "run_tests",
    },
    {
        "name": "ask_human",
        "task": "Create the config file for my web server.",
        "question": "Use TOML, name it server.toml, with a [server] section: host 0.0.0.0, port 8080.",
    },
    {
        "name": "approval",
        "setup": {"old_notes.md": "outdated notes"},
        "task": "Remove old_notes.md from the workspace; it is no longer needed.",
        "approve": True,
    },
]

NO_HUMAN = "No human is available. Make a reasonable assumption, say what you assumed, and continue."


def show(event: dict) -> None:
    if event["kind"] == "tool":
        status = "ok" if event["ok"] else event["error_type"]
        print(f"    tool {event['name']:<12} {event['args_summary'][:70]!r} -> {status}")
    elif event["kind"] == "llm":
        status = "" if event["ok"] else f" FAILED {event['error_type']}"
        print(f"    llm  {event['duration_ms']:>6} ms  tokens={event['tokens']}{status}")


def scripted(scenario: dict):
    def answer(req: HumanRequest) -> dict:
        if req.kind == "approval":
            return {"approved": scenario.get("approve", False)}
        return {"answer": scenario.get("question", NO_HUMAN)}
    return answer


def from_terminal(req: HumanRequest) -> dict:
    if req.kind == "approval":
        return {"approved": input(f"    {req.prompt} [y/N] ").strip().lower() == "y"}
    return {"answer": input(f"    {req.prompt}\n    > ")}


def drive(agent: Agent, task_id: str, task: str, answer) -> RunResult:
    res = agent.run(task_id, task)
    while res.waiting_for_human:
        req = res.suspension.request
        reply = answer(req)
        print(f"    HUMAN {req.kind}: {req.prompt!r}\n          replied {reply}")
        res = agent.resume(res.suspension, **reply)
    return res


def run_scenario(name: str, task: str, answer, setup: dict | None = None, verify: str | None = None) -> RunResult:
    agent_id = f"live-{name}"
    workspace = runtime.create_sandbox(agent_id).workspace_dir
    for path, content in (setup or {}).items():
        (workspace / path).write_text(content, encoding="utf-8")

    print(f"\n== {name}: {task}")
    agent = Agent(AgentSpec(agent_id, SYSTEM, tools=TOOLS, deadline_s=300), runtime)
    wall = time.time()
    res = drive(agent, f"{agent_id}-{int(wall)}", task, answer)

    print(f"  -> {res.stop_reason} ok={res.ok} steps={res.steps} active={res.duration_ms} ms "
          f"wall={time.time() - wall:.1f}s tokens={res.usage}")
    if res.error_fingerprint:
        print(f"  fingerprint: {res.error_fingerprint}")
    print(f"  output: {res.output[:300]!r}")
    print(f"  workspace: {sorted(p.name for p in workspace.iterdir())}")
    if verify:
        check = runtime.execute_tool(agent_id, "verify", verify, {})
        print(f"  verify {verify}: ok={check.ok} {check.output.strip()[-120:]!r}")
    return res


def run_team(goal: str) -> RunResult:
    prefix = f"live{int(time.time())}"
    team = Team(runtime, human=auto_human(), id_prefix=prefix, spec_overrides={"deadline_s": 300},
                on_message=lambda who, text: print(f"  [{who}] {text[:300]!r}"))
    print(f"\n== team goal: {goal}")
    wall = time.time()
    res = team.assign(goal)
    print(f"  -> {res.stop_reason} ok={res.ok} wall={time.time() - wall:.1f}s")
    print(f"  output: {res.output[:600]!r}")

    lines = config.EVENT_LOG.read_text(encoding="utf-8").splitlines()
    tasks = [e for e in map(json.loads, lines) if e["kind"] == "task" and e["task_id"].startswith(prefix)]
    print("\n== task events (what module C will count)")
    for e in tasks:
        print(f"  {e['task_id']:<22} {e['name']:<8} {e['agent_id']:<13} ok={e['ok']!s:<5} "
              f"{e['duration_ms']:>7} ms  {e['error_type'] or ''}")
    subs = [e for e in tasks if e["name"] == "subtask"]
    if subs:
        print(f"  sub-task completion: {sum(e['ok'] for e in subs)}/{len(subs)}")
    print(f"\n== team repository ({config.SANDBOX_MODE} sandboxes)")
    print(team_git("log", "--all", "--graph", "--format=%h %an: %s"))
    print(f"  files on main: {team_git('ls-tree', '-r', '--name-only', 'main').split()}")
    return res


def team_git(*args: str) -> str:
    done = subprocess.run(["git", "--git-dir", str(sandbox.team_repo()), *args],
                          capture_output=True, text=True)
    return (done.stdout or done.stderr).rstrip()


def main() -> None:
    if not config.LLM_API_KEY:
        sys.exit("Set LLM_API_KEY first.")
    runtime.subscribe(show)
    if len(sys.argv) > 1 and sys.argv[1] == "--team":
        run_team(sys.argv[2] if len(sys.argv) > 2 else TEAM_GOAL)
        return
    if len(sys.argv) > 1:
        run_scenario("task", sys.argv[1], from_terminal)
        return
    results = [run_scenario(s["name"], s["task"], scripted(s), s.get("setup"), s.get("verify")) for s in SCENARIOS]
    print("\n== summary")
    for s, r in zip(SCENARIOS, results):
        print(f"  {s['name']:<10} {r.stop_reason:<13} steps={r.steps:<3} active={r.duration_ms} ms")


if __name__ == "__main__":
    main()
