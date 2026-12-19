"""Settings read from environment variables."""

import json
import os
from pathlib import Path


def _env(*names: str, default: str = "") -> str:
    """The first of the named variables that is set. Course machines use the HKGAI names."""
    return next((os.environ[name] for name in names if os.environ.get(name)), default)


SANDBOX_ROOT = Path(os.getenv("SANDBOX_ROOT", "sandboxes")).resolve()
EVENT_LOG = Path(os.getenv("EVENT_LOG", "logs/events.jsonl")).resolve()

# docker runs each agent's commands in its own container. local runs them as plain processes.
SANDBOX_MODE = os.getenv("SANDBOX_MODE", "docker")
DEFAULT_SANDBOX_IMAGE = "multi-agent-sandbox:2"
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE)

LLM_API_KEY = _env("LLM_API_KEY", "HKGAI_KEY")
_BASE_URL = _env("LLM_BASE_URL", "HKGAI_URL", default="https://api1.hkgai.net/v1").rstrip("/")
# The chat endpoint lives under /v1, which the course's HKGAI_URL leaves out.
LLM_BASE_URL = _BASE_URL if _BASE_URL.endswith("/v1") else _BASE_URL + "/v1"
LLM_MODEL = _env("LLM_MODEL", "HKGAI_MODEL_NAME", default="t2_deepseek-v4-1-flash-1017_fp8_1m")
# Longest wait for the reply to start, and for each next chunk of it. A busy endpoint can
# take over a minute before its first token, and a request cut off then starts over. chat()
# tries a reply at most twice, so one call waits at most about twice this long.
LLM_TIMEOUT_S = int(os.getenv("LLM_TIMEOUT_S", "90"))
# Cap on generated tokens per reply, so a reply that never stops still ends in time.
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8192"))
# Extra JSON fields for every chat request, such as a provider's switch for reasoning:
# {"thinking": {"type": "disabled"}} on DeepSeek, or {"reasoning_effort": "low"}.
LLM_EXTRA_BODY = json.loads(os.getenv("LLM_EXTRA_BODY") or "{}")
# Requests on Windows also discovers registry proxies. Disable only for the model
# client when the course API is reachable directly but the local proxy is unstable.
LLM_TRUST_ENV = os.getenv("LLM_TRUST_ENV", "true").lower() in {"1", "true", "yes", "on"}

# Character limits for tool output and log summaries.
OUTPUT_LIMIT = 8000
SUMMARY_LIMIT = 500
