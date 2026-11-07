"""Chat client for OpenAI-compatible endpoints such as DeepSeek."""

import json
import time
from functools import partial

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import config
from .events import log_event
from .schema import LLMResponse

# Retry rate limits and transient server errors with backoff.
_retry = Retry(total=3, backoff_factor=2, allowed_methods=["POST"],
               status_forcelist=[429, 500, 502, 503])
_session = requests.Session()
_session.mount("https://", HTTPAdapter(max_retries=_retry))


def chat(messages: list[dict], tools: list[dict] | None = None,
         agent_id: str | None = None, task_id: str | None = None,
         temperature: float = 0.7) -> LLMResponse:
    """Send one chat request. Raises if the API stays unreachable."""
    body = {"model": config.LLM_MODEL, "messages": messages, "temperature": temperature, "max_tokens": config.LLM_MAX_TOKENS}
    if tools:
        # Send only the standard fields and leave out the critical flag.
        body["tools"] = [{"type": "function", "function": t["function"]} for t in tools]

    log = partial(log_event, "llm", config.LLM_MODEL, agent_id, task_id, time.time())
    try:
        response = _session.post(
            f"{config.LLM_BASE_URL}/chat/completions", json=body,
            headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
            timeout=config.LLM_TIMEOUT_S,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        log(ok=False, error_type="network_error", output=exc)
        raise

    data = response.json()
    message = data["choices"][0]["message"]
    usage = {key: data["usage"][key] for key in ("prompt_tokens", "completion_tokens")}
    calls = [
        {"id": call["id"], "name": call["function"]["name"],
         "args": json.loads(call["function"]["arguments"])}
        for call in message.get("tool_calls") or []
    ]
    event = log(output=message.get("content") or calls, tokens=usage)
    return LLMResponse(message, message.get("content"), calls, usage, event["duration_ms"])
