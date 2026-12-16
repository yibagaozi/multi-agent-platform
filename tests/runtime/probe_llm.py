"""Find which URL and auth header the LLM endpoint accepts, and whether it supports tool calls.

Reads LLM_BASE_URL, LLM_MODEL and LLM_API_KEY like the runtime does. Run from the project root:
    python -m tests.runtime.probe_llm
"""

import requests

from runtime import config

AUTH = {
    "Bearer": lambda key: {"Authorization": f"Bearer {key}"},
    "api-key": lambda key: {"api-key": key},
}
WEATHER = {"type": "function", "function": {
    "name": "get_weather", "description": "Get the current weather of a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
}}


def post(url: str, headers: dict, body: dict):
    try:
        response = requests.post(url, json=body, headers=headers, timeout=60)
        return response.status_code, response
    except requests.RequestException as exc:
        return f"failed: {exc}", None


def main() -> None:
    base = config.LLM_BASE_URL.rstrip("/")
    roots = [base] if base.endswith("/v1") else [base, base + "/v1"]
    hello = {"model": config.LLM_MODEL, "messages": [{"role": "user", "content": "Reply with the word ok."}]}

    working = None
    for root in roots:
        for auth, make in AUTH.items():
            status, response = post(f"{root}/chat/completions", make(config.LLM_API_KEY), hello)
            print(f"{root}  {auth:8} -> {status}  {response.text[:150] if response is not None else ''}")
            if status == 200 and working is None:
                working = root, auth
    if working is None:
        print("\nNo combination worked. Send this output for diagnosis.")
        return

    root, auth = working
    print(f"\nWorking: LLM_BASE_URL={root} with the {auth} header")
    body = hello | {"messages": [{"role": "user", "content": "What is the weather in Hong Kong?"}],
                    "tools": [WEATHER]}
    status, response = post(f"{root}/chat/completions", AUTH[auth](config.LLM_API_KEY), body)
    message = response.json()["choices"][0]["message"] if status == 200 else {}
    print(f"Tool call request -> {status}")
    print(f"Tool calls supported: {'yes' if message.get('tool_calls') else 'no'}")
    print(f"Reply: {str(message.get('tool_calls') or message.get('content') or response.text)[:300]}")


if __name__ == "__main__":
    main()
