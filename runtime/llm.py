"""Chat client for OpenAI-compatible endpoints such as HKGAI and DeepSeek."""

import json
import time
from functools import partial

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import config
from .events import log_event
from .schema import LLMResponse

# Retry rate limits, transient server errors and failed connections with backoff. A request
# that stalls or is dropped before any reply gets one more try here, and chat() asks once
# more when a reply breaks off midway.
_retry = Retry(total=3, read=1, backoff_factor=2, allowed_methods=["POST"],
               status_forcelist=[429, 500, 502, 503])
_session = requests.Session()
_session.trust_env = config.LLM_TRUST_ENV
_session.mount("https://", HTTPAdapter(max_retries=_retry))


def chat(messages: list[dict], tools: list[dict] | None = None,
         agent_id: str | None = None, task_id: str | None = None,
         temperature: float = 0.7) -> LLMResponse:
    """Send one chat request. Raises if the API stays unreachable."""
    # Streaming keeps a long reply alive, since the timeout only applies between chunks.
    body = {"model": config.LLM_MODEL, "messages": messages, "temperature": temperature,
            "max_tokens": config.LLM_MAX_TOKENS, "stream": True,
            "stream_options": {"include_usage": True}, **config.LLM_EXTRA_BODY}
    if tools:
        # Send only the standard fields and leave out the critical flag.
        body["tools"] = [{"type": "function", "function": t["function"]} for t in tools]

    log = partial(log_event, "llm", config.LLM_MODEL, agent_id, task_id, time.time())
    try:
        for attempt in range(2):
            response = _session.post(
                f"{config.LLM_BASE_URL}/chat/completions", json=body, stream=True,
                headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
                timeout=config.LLM_TIMEOUT_S,
            )
            try:
                response.raise_for_status()
                message, usage, finish = _collect(response)
                break
            except requests.HTTPError:
                raise
            except requests.RequestException:
                # A reply that broke off midway was not handed back yet, so asking again cannot
                # duplicate output.
                if attempt:
                    raise
            finally:
                response.close()
    except requests.RequestException as exc:
        log(ok=False, error_type="network_error", output=exc)
        raise

    usage = {key: usage.get(key, 0) for key in ("prompt_tokens", "completion_tokens")}
    calls = [
        {"id": call["id"], "name": call["function"]["name"],
         "args": _arguments(call["function"]["arguments"])}
        for call in message.get("tool_calls", [])
    ]
    event = log(output=message.get("content") or calls or f"[empty reply, finish_reason={finish}]",
                tokens=usage)
    return LLMResponse(message, message.get("content"), calls, usage, event["duration_ms"], finish)


def _collect(response: requests.Response) -> tuple[dict, dict, str | None]:
    """Rebuild one assistant message, its token usage and why it ended from a streamed reply."""
    content, calls, usage, thinking, finish = "", {}, {}, {}, None
    # The stream declares no charset, and requests would then decode it as Latin-1.
    response.encoding = "utf-8"
    for line in response.iter_lines(decode_unicode=True):
        if not line.startswith("data:"):
            continue
        payload = line[5:].lstrip()
        if payload.strip() == "[DONE]":
            break
        chunk = json.loads(payload)
        usage = chunk.get("usage") or usage
        # The last chunk carries only the usage and has no choices.
        for choice in chunk.get("choices", []):
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or {}
            content += delta.get("content") or ""
            # Keep the model's reasoning as the server named it, like a non-streamed reply would.
            for key in ("reasoning_content", "reasoning"):
                if delta.get(key):
                    thinking[key] = thinking.get(key, "") + delta[key]
            for part in delta.get("tool_calls") or []:
                # Each call arrives in pieces that share an index.
                call = calls.setdefault(part["index"], {
                    "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                function = part.get("function", {})
                call["id"] = part.get("id") or call["id"]
                call["function"]["name"] = function.get("name") or call["function"]["name"]
                call["function"]["arguments"] += function.get("arguments") or ""
    message = {"role": "assistant", "content": content or None, **thinking}
    if calls:
        message["tool_calls"] = list(calls.values())
    return message, usage, finish


def _arguments(raw: str):
    # Arguments that are not valid JSON stay a raw string, which module A sends back to the model.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw
