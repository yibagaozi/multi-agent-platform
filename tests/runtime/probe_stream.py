"""Stream the first request of the tool loop to see whether the model is thinking or stuck.

Run from the project root:
    PYTHONPATH=. python3 tests/runtime/probe_stream.py            with every tool
    PYTHONPATH=. python3 tests/runtime/probe_stream.py no-tools   without tools, for comparison
"""

import json
import sys
import time

import requests

import runtime
from runtime import config
from tests.runtime.live_check import _system_prompt

TASK = "Write fib.py with a function fib(n), write test_fib.py for it, and make the tests pass."
LIMIT_S = 300


def main() -> None:
    # Same sampling as runtime.chat, and no cap on output length, to see how long the model runs.
    body = {"model": config.LLM_MODEL, "stream": True, "temperature": 0.7,
            "stream_options": {"include_usage": True}, "messages": [
        {"role": "system", "content": _system_prompt("tester")},
        {"role": "user", "content": TASK},
    ]}
    if "no-tools" not in sys.argv:
        body["tools"] = [{"type": "function", "function": t["function"]} for t in runtime.list_tools()]
    print(f"Sending with {len(body.get('tools', []))} tools, {len(json.dumps(body))} bytes")

    start, first, usage = time.time(), None, None
    text = {"reasoning": "", "content": "", "tool_calls": ""}
    response = requests.post(f"{config.LLM_BASE_URL}/chat/completions", json=body, stream=True,
                             headers={"Authorization": f"Bearer {config.LLM_API_KEY}"}, timeout=LIMIT_S)
    print(f"HTTP {response.status_code} after {time.time() - start:.1f}s\n")
    for line in response.iter_lines(decode_unicode=True):
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        chunk = json.loads(line[6:])
        usage = chunk.get("usage") or usage
        # The last chunk carries only the token usage.
        if not chunk.get("choices"):
            continue
        first = first or time.time()
        delta = chunk["choices"][0]["delta"]
        for key, part in _parts(delta):
            text[key] += part
            print(part, end="", flush=True)
        if time.time() - start > LIMIT_S:
            print("\n\nStopped at the time limit")
            break

    print(f"\n\nFirst token after {first - start:.1f}s, finished after {time.time() - start:.1f}s"
          if first else f"\n\nNo tokens after {time.time() - start:.1f}s")
    for key, value in text.items():
        print(f"{key:10} {len(value)} characters")
    print(f"usage      {usage}")


def _parts(delta: dict):
    """Yield the streamed text of one chunk, labelled by kind."""
    # Servers name the thinking field differently.
    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
    if reasoning:
        yield "reasoning", reasoning
    if delta.get("content"):
        yield "content", delta["content"]
    for call in delta.get("tool_calls") or []:
        function = call.get("function", {})
        yield "tool_calls", (function.get("name") or "") + (function.get("arguments") or "")


if __name__ == "__main__":
    main()