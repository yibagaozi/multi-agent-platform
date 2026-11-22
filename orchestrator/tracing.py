"""Optional, failure-isolated observation; observers never control execution."""

import copy
import logging
from datetime import datetime, timezone
from typing import Callable

TraceCallback = Callable[[dict], None]


def emit(callback, event: str, agent_id: str | None, task_id: str | None, **payload) -> None:
    if callback is None:
        return
    try:
        callback(copy.deepcopy({
            "event": event, "agent_id": agent_id, "task_id": task_id,
            "ts": datetime.now(timezone.utc).isoformat(), **payload,
        }))
    except Exception:
        logging.getLogger(__name__).exception("trace observer failed")
