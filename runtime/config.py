"""Settings read from environment variables."""
 
import os
from pathlib import Path
 
SANDBOX_ROOT = Path(os.getenv("SANDBOX_ROOT", "sandboxes")).resolve()
SKILL_ROOT = Path(os.getenv("SKILL_ROOT", "skills")).resolve()
EVENT_LOG = Path(os.getenv("EVENT_LOG", "logs/events.jsonl")).resolve()
 
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api1.hkgai.net/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "t2_hkgai-v3_fp8_1m_e7")
LLM_TIMEOUT_S = 120
 
# Character limits for tool output and log summaries.
OUTPUT_LIMIT = 8000
SUMMARY_LIMIT = 500

# Cap on generated tokens per reply, so a reply that never stops still ends in time.
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8192"))