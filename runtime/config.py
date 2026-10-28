"""Settings read from environment variables."""

import os
from pathlib import Path

SANDBOX_ROOT = Path(os.getenv("SANDBOX_ROOT", "sandboxes")).resolve()
EVENT_LOG = Path(os.getenv("EVENT_LOG", "logs/events.jsonl")).resolve()

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-flash")
LLM_TIMEOUT_S = 120

# Character limits for tool output and log summaries.
OUTPUT_LIMIT = 8000
SUMMARY_LIMIT = 500
