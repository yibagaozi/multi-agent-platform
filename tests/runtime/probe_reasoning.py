"""Find which request field lowers the model's hidden reasoning. Run: python -m tests.runtime.probe_reasoning

Sends one prompt per candidate field and prints output tokens and time. The field whose
tokens drop sharply with an answer still present is the one to put in LLM_EXTRA_BODY.
A field the server does not know is usually ignored, so its tokens stay high.
"""

import json
import time

import runtime
from runtime import config

CANDIDATES = [
    {},
    {"reasoning_effort": "low"},
    {"reasoning_effort": "none"},
    {"thinking": {"type": "disabled"}},
    {"chat_template_kwargs": {"enable_thinking": False}},
    {"enable_thinking": False},
]

PROMPT = """Is there a bug in this function? Answer in at most two sentences.

def overlaps(a_start, a_end, b_start, b_end):
    return a_start <= b_end and b_start <= a_end
"""


def main():
    print(f"model {config.LLM_MODEL} at {config.LLM_BASE_URL}")
    for extra in CANDIDATES:
        config.LLM_EXTRA_BODY = extra
        start = time.time()
        try:
            reply = runtime.chat([{"role": "user", "content": PROMPT}], tools=runtime.list_tools())
        except Exception as exc:
            print(f"{json.dumps(extra):55} rejected: {str(exc)[:80]}")
            continue
        visible = len(reply.content or "")
        print(f"{json.dumps(extra):55} out {reply.usage['completion_tokens']:5} tokens  "
              f"{time.time() - start:5.1f}s  answer {visible} chars  {reply.finish_reason}")


if __name__ == "__main__":
    main()
