"""Live checks of the runtime against the real model and network.

Needs LLM_API_KEY. Run from the project root:
    python -m tests.runtime.live_check            run the built-in checks
    python -m tests.runtime.live_check "a task"   give one task to a single agent
"""

import json
import sys
import time
from collections import Counter

import runtime
from runtime import config

SYSTEM = """You are an agent working alone in a private workspace.
Use the tools to complete the task, then reply with a short summary and no tool call."""
SKILLS = """
Before a task that one of these skills covers, load it with read_skill:
{skills}"""


def run_agent(task: str, agent_id: str = "tester", max_turns: int = 20) -> str:
    """A minimal stand-in for module A: call the model, run its tool calls, repeat."""
    task_id = f"live-{int(time.time())}"
    messages = [{"role": "system", "content": _system_prompt(agent_id)},
                {"role": "user", "content": task}]
    for _ in range(max_turns):
        reply = runtime.chat(messages, runtime.list_tools(), agent_id, task_id)
        messages.append(reply.message)
        if not reply.tool_calls:
            return reply.content
        for call in reply.tool_calls:
            result = _run(agent_id, task_id, call)
            print(f"  {call['name']} {json.dumps(call['args'], ensure_ascii=False)[:100]}")
            print(f"    -> {'ok' if result.ok else result.error_type}: {result.output[:150]!r}")
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result.output})
    return "Stopped at the turn limit"


def _system_prompt(agent_id: str) -> str:
    # The first version of the runtime has no skills, so the list is left out there.
    if not hasattr(runtime, "list_skills"):
        return SYSTEM
    skills = "\n".join(f"- {s['name']}: {s['description']}" for s in runtime.list_skills(agent_id))
    return SYSTEM + SKILLS.format(skills=skills)


def _run(agent_id: str, task_id: str, call: dict) -> runtime.ToolResult:
    result = runtime.execute_tool(agent_id, task_id, call["name"], call["args"])
    # Stand in for the human approval step that module A will own.
    if result.error_type == "needs_approval":
        answer = input(f"  Allow {call['name']} {call['args']}? [y/N] ")
        if answer.strip().lower() == "y":
            result = runtime.execute_tool(agent_id, task_id, call["name"], call["args"], approved=True)
    return result


def check(title: str, action) -> None:
    print(f"\n== {title}")
    start = time.time()
    try:
        print(f"  {action()}")
    except Exception as exc:
        print(f"  FAILED {type(exc).__name__}: {exc}")
    print(f"  [{time.time() - start:.1f}s]")


def summary() -> None:
    """Count logged calls by kind and outcome, the raw material for module C's metrics."""
    lines = config.EVENT_LOG.read_text(encoding="utf-8").splitlines() if config.EVENT_LOG.exists() else []
    events = [json.loads(line) for line in lines]
    counts = Counter((e["kind"], e["error_type"] or "ok") for e in events if str(e["task_id"]).startswith("live-"))
    print("\n== Event log")
    for (kind, outcome), count in sorted(counts.items()):
        print(f"  {kind:5} {outcome:18} {count}")


def main() -> None:
    if not config.LLM_API_KEY:
        sys.exit("Set LLM_API_KEY first.")
    if len(sys.argv) > 1:
        check("Task", lambda: run_agent(sys.argv[1]))
    else:
        check("Plain chat", lambda: runtime.chat([{"role": "user", "content": "Reply with the word ok."}],
                                                  agent_id="tester", task_id="live-chat").content)
        check("Web search", lambda: runtime.execute_tool("tester", "live-web", "web_search",
                                                         {"query": "Python pathlib", "max_results": 2}).output[:200])
        check("Web fetch", lambda: runtime.execute_tool("tester", "live-web", "web_fetch",
                                                        {"url": "https://example.com"}).output[:200])
        check("Tool loop", lambda: run_agent(
            "Write fib.py with a function fib(n), write test_fib.py for it, and make the tests pass."))
    summary()


if __name__ == "__main__":
    main()