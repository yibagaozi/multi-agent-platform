"""Append-only event log shared by all modules."""

import json
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import config

_lock = threading.Lock()
_subscribers: list[Callable[[dict], None]] = []


def subscribe(callback: Callable[[dict], None]) -> None:
    """Receive every event as it is logged."""
    _subscribers.append(callback)


def log_event(kind, name, agent_id, task_id, start, ok=True,
              error_type=None, args="", output="", tokens=None) -> dict:
    """Record one finished call that began at the given timestamp."""
    started = datetime.fromtimestamp(start, timezone.utc)
    event = {
        "ts": started.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "agent_id": agent_id,
        "task_id": task_id,
        "kind": kind,
        "name": name,
        "ok": ok,
        "error_type": error_type,
        "duration_ms": int((time.time() - start) * 1000),
        "args_summary": str(args)[:config.SUMMARY_LIMIT],
        "output_summary": str(output)[:config.SUMMARY_LIMIT],
        "tokens": tokens,
    }
    with _lock:
        config.EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with config.EVENT_LOG.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")
    for callback in _subscribers:
        # A failing subscriber must not break the call that was logged.
        try:
            callback(event)
        except Exception as error:
            print(f"Event subscriber failed: {error!r}", file=sys.stderr)
    return event
