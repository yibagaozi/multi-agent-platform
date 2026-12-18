"""Chat client for OpenAI-compatible endpoints such as HKGAI and DeepSeek."""

import json
import time
import uuid
from functools import partial

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import config
from .events import log_event
from .schema import LLMResponse

# Retry rate limits, transient server errors and failed connections with backoff. A request
# that stalls is not retried here: chat() asks once more when a reply breaks off midway, and
# the caller decides whether there is still time to wait and ask again (see exc.transient).
# Stacked read retries could otherwise hold one call for several timeouts.
_retry = Retry(total=3, read=0, backoff_factor=2, allowed_methods=["POST"],
               status_forcelist=[429, 500, 502, 503])
_session = requests.Session()
_session.trust_env = config.LLM_TRUST_ENV
_session.mount("https://", HTTPAdapter(max_retries=_retry))

# Optional live UI observer; ordinary CLI calls keep the same behavior.
_stream_observer = None


def set_stream_observer(callback):
    global _stream_observer
    _stream_observer = callback


def _publish_stream(event):
    if _stream_observer:
        try:
            _stream_observer(event)
        except Exception:
            pass  # Display failures must not interrupt execution.


def chat(messages: list[dict], tools: list[dict] | None = None,
         agent_id: str | None = None, task_id: str | None = None,
         temperature: float = 0.7, max_tokens: int | None = None) -> LLMResponse:
    """Send one chat request. Raises if the API stays unreachable."""
    # Streaming keeps a long reply alive, since the timeout only applies between chunks.
    forbidden = {'model', 'messages', 'tools', 'tool_choice', 'temperature', 'max_tokens', 'stream', 'stream_options'}
    if not isinstance(config.LLM_EXTRA_BODY, dict) or forbidden & config.LLM_EXTRA_BODY.keys():
        raise ValueError('LLM_EXTRA_BODY must be an object and cannot override model, conversation, tools or execution controls')
    body = {**config.LLM_EXTRA_BODY, "model": config.LLM_MODEL, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens or config.LLM_MAX_TOKENS, "stream": True,
            "stream_options": {"include_usage": True}}
    if tools:
        # Send only the standard fields and leave out the critical flag.
        body["tools"] = [{"type": "function", "function": t["function"]} for t in tools]

    log = partial(log_event, "llm", config.LLM_MODEL, agent_id, task_id, time.time())
    try:
        for attempt in range(2):
            stream_id = uuid.uuid4().hex
            def publish(kind, **data):
                _publish_stream({'type': kind, 'stream_id': stream_id,
                                 'agent_id': agent_id, 'task_id': task_id, **data})
            publish('stream_start')
            response = _session.post(
                f"{config.LLM_BASE_URL}/chat/completions", json=body, stream=True,
                headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
                timeout=config.LLM_TIMEOUT_S,
            )
            try:
                response.raise_for_status()
                message, usage, finish = _collect(response, lambda text: publish('delta', text=text))
                publish('stream_end')
                break
            except requests.HTTPError:
                publish('stream_error')
                raise
            except requests.RequestException:
                publish('stream_error')
                # A reply that broke off midway was not handed back yet, so asking again cannot
                # duplicate output.
                if attempt:
                    raise
            finally:
                response.close()
    except requests.RequestException as exc:
        # Tell the caller whether waiting and asking again could help: timeouts, dropped
        # connections, rate limits and server errors can; a rejected request cannot.
        exc.transient = _transient(exc)
        log(ok=False, error_type="network_error", output=exc)
        raise

    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get("cached_tokens")
    if cached is None:
        cached = usage.get("prompt_cache_hit_tokens")
    completion_details = usage.get("completion_tokens_details")
    reasoning = completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    if reasoning is None:
        reasoning = usage.get("reasoning_tokens")
    usage = {key: usage.get(key, 0) for key in ("prompt_tokens", "completion_tokens")}
    if type(cached) is int and cached >= 0:  # Missing differs from a reported cache miss.
        usage["cached_tokens"] = cached
    # Tokens the model spent thinking count toward max_tokens but never show up in the reply.
    if type(reasoning) is int and reasoning >= 0:
        usage["reasoning_tokens"] = reasoning
    calls = [
        {"id": call["id"], "name": call["function"]["name"],
         "args": _arguments(call["function"]["arguments"])}
        for call in message.get("tool_calls", [])
    ]
    event = log(output=message.get("content") or calls or f"[empty reply, finish_reason={finish}]",
                tokens=usage)
    return LLMResponse(message, message.get("content"), calls, usage, event["duration_ms"], finish)


def _transient(exc: requests.RequestException) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, requests.HTTPError) and status is not None:
        return status == 429 or status >= 500
    return True


def _collect(response: requests.Response, on_delta=None) -> tuple[dict, dict, str | None]:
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
            if on_delta and delta.get('content'):
                on_delta(delta['content'])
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
