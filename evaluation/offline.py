"""Scripted model responses with real local tools, for reproducible offline regression."""

import copy
import json
import threading
import time
from types import SimpleNamespace


class ScriptedRuntime:
    def __init__(self, runtime, scripts: dict):
        self.runtime = runtime
        self.scripts = copy.deepcopy(scripts)
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.runtime, name)

    def chat(self, messages, tools=None, agent_id=None, task_id=None, temperature=0.7, max_tokens=None):
        start = time.time()
        with self._lock:
            queue = self.scripts.get(agent_id, [])
            reply = queue.pop(0) if queue else None
        if reply is None or "error" in reply:
            message = (reply or {}).get("error", f"No offline response for {agent_id}")
            self.runtime.log_event("llm", "offline-script", agent_id, task_id, start,
                                   ok=False, error_type="script_exhausted", output=message)
            raise RuntimeError(message)
        calls = reply.get("tool_calls", [])
        message = {"role": "assistant", "content": reply.get("content")}
        if calls:
            message["tool_calls"] = [{"id": call["id"], "type": "function", "function": {
                "name": call["name"], "arguments": json.dumps(call.get("args", {}))}} for call in calls]
        usage = reply.get("usage", {"prompt_tokens": 1, "completion_tokens": 1})
        event = self.runtime.log_event("llm", "offline-script", agent_id, task_id, start,
                                       output=message, tokens=usage)
        return SimpleNamespace(message=message, content=message["content"], tool_calls=calls,
                               usage=usage, duration_ms=event["duration_ms"])
