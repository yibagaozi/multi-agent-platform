"""The generic agent loop: call the model -> run its tool calls -> feed results back -> repeat.

Every role (planner, coder, researcher, ...) runs on this one loop. Roles differ only in
their `AgentSpec` (prompt, which of B's tools they see) and the internal tools passed in
(ask_human, delegate, ... — handled by the orchestrator, never sent to module B).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Literal

from .contracts import LLMResponse, RuntimeAPI, ToolResult

log = logging.getLogger(__name__)

StopReason = Literal["final_answer", "max_steps", "deadline", "llm_error", "stuck"]


@dataclass
class AgentSpec:
    agent_id: str
    system_prompt: str
    tools: list[str] | None = None  # names of B's tools this agent may use; None = all
    temperature: float = 0.7
    max_steps: int = 20  # model calls per run
    deadline_s: float | None = None  # wall-clock budget per run
    tool_timeout_s: int = 60
    max_repeat_errors: int = 3  # same failing call this many times in a row ends the run


@dataclass
class ToolContext:
    agent_id: str
    task_id: str


@dataclass
class InternalTool:
    """A tool the orchestrator answers itself. Its name must not clash with B's tools."""

    schema: dict  # OpenAI function-calling schema, same shape as list_tools() entries
    handler: Callable[[ToolContext, dict], ToolResult]


@dataclass
class ApprovalRequest:
    agent_id: str
    task_id: str
    tool: str
    args: dict


Approver = Callable[[ApprovalRequest], bool]  # blocks until a human answers
MemoryProvider = Callable[[str, str], str]  # (agent_id, task text) -> lessons to inject


@dataclass
class ToolOutcome:
    name: str
    args: dict
    ok: bool
    error_type: str | None


@dataclass
class RunResult:
    ok: bool
    stop_reason: StopReason
    output: str  # final answer, or why the run stopped
    steps: int  # model calls made
    duration_ms: int
    usage: dict
    new_messages: list[dict] = field(default_factory=list)  # user msg onward; persist as history
    error_fingerprint: str | None = None  # the repeated failure, when stop_reason == "stuck"


def error_fingerprint(outcome: ToolOutcome) -> str | None:
    """Identify a failure by what was attempted and how it failed: tool, args, error type.

    The output text is left out on purpose: it often carries timings or temp paths, so
    two identical failures would rarely match on it.
    """
    if outcome.ok:
        return None
    args = json.dumps(outcome.args, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha1(args.encode()).hexdigest()[:8]
    return f"{outcome.name}:{outcome.error_type}:{digest}"


def repeated_error(outcomes: list[ToolOutcome], limit: int) -> str | None:
    """Return the fingerprint if the last `limit` tool calls are the same failure, else None.

    "In a row" is what separates being stuck from debugging: a model that edits a file
    between two failing test runs breaks the streak; one that just re-runs does not.
    A limit below 1 disables the check.
    """
    if limit < 1 or len(outcomes) < limit:
        return None
    tail = {error_fingerprint(o) for o in outcomes[-limit:]}
    if len(tail) == 1 and None not in tail:
        return tail.pop()
    return None


class Agent:
    def __init__(
        self,
        spec: AgentSpec,
        runtime: RuntimeAPI,
        *,
        internal_tools: list[InternalTool] | None = None,
        approver: Approver | None = None,
        memory: MemoryProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.spec = spec
        self._rt = runtime
        self._internal = {_tool_name(t.schema): t for t in internal_tools or []}
        self._approver = approver  # None means every critical action is declined
        self._memory = memory
        self._clock = clock
        self._b_tools, self._schemas = self._build_toolset()

    def run(self, task_id: str, user_input: str, history: list[dict] | None = None) -> RunResult:
        start = self._clock()
        messages = [self._system_message(user_input), *(history or [])]
        first_new = len(messages)
        messages.append({"role": "user", "content": user_input})
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        outcomes: list[ToolOutcome] = []
        last_text = ""

        def finish(
            ok: bool, reason: StopReason, output: str, steps: int, fingerprint: str | None = None
        ) -> RunResult:
            return RunResult(
                ok=ok,
                stop_reason=reason,
                output=output,
                steps=steps,
                duration_ms=int((self._clock() - start) * 1000),
                usage=usage,
                new_messages=messages[first_new:],
                error_fingerprint=fingerprint,
            )

        # Guards are checked only between batches: every tool_call id in an assistant
        # message needs a matching tool message, or the next chat() call is rejected.
        for step in range(1, self.spec.max_steps + 1):
            if self._past_deadline(start):
                return finish(False, "deadline", last_text or "Ran out of time.", step - 1)

            try:
                resp = self._rt.chat(
                    messages,
                    self._schemas or None,
                    agent_id=self.spec.agent_id,
                    task_id=task_id,
                    temperature=self.spec.temperature,
                )
            except Exception as exc:  # B already retried; don't multiply retries here
                log.exception("chat failed for %s/%s", self.spec.agent_id, task_id)
                return finish(False, "llm_error", f"Model call failed: {exc!r}", step)

            _add_usage(usage, resp.usage)
            messages.append(_assistant_message(resp))
            if resp.content:
                last_text = resp.content
            if not resp.tool_calls:
                return finish(True, "final_answer", resp.content or "", step)

            for call in resp.tool_calls:
                result = self._dispatch(task_id, call)
                messages.append(_tool_message(call["id"], result))
                args = call.get("args")
                outcomes.append(
                    ToolOutcome(call.get("name", ""), args if isinstance(args, dict) else {},
                                result.ok, result.error_type)
                )

            fingerprint = repeated_error(outcomes, self.spec.max_repeat_errors)
            if fingerprint:
                last, n = outcomes[-1], self.spec.max_repeat_errors
                log.warning("%s/%s stuck on %s", self.spec.agent_id, task_id, fingerprint)
                output = (f"Stopped: `{last.name}` failed with {last.error_type} "
                          f"{n} times in a row with the same arguments.")
                return finish(False, "stuck", output, step, fingerprint)

        n = self.spec.max_steps
        return finish(False, "max_steps", last_text or f"No final answer after {n} steps.", n)

    # --- tool dispatch -------------------------------------------------------------------

    def _dispatch(self, task_id: str, call: dict) -> ToolResult:
        name, args = call.get("name", ""), call.get("args")
        if not isinstance(args, dict):
            return _error("invalid_args", f"Arguments for `{name}` must be a JSON object.")
        if name in self._internal:
            return self._run_internal(task_id, name, args)
        if name not in self._b_tools:
            available = ", ".join(sorted(self._b_tools | self._internal.keys()))
            return _error("invalid_args", f"Unknown tool `{name}`. Available: {available}")

        result = self._call_b(task_id, name, args, approved=False)
        if result.error_type == "needs_approval":
            result = self._seek_approval(task_id, name, args)
        return result

    def _seek_approval(self, task_id: str, name: str, args: dict) -> ToolResult:
        granted = False
        if self._approver is not None:
            try:
                granted = bool(self._approver(ApprovalRequest(self.spec.agent_id, task_id, name, args)))
            except Exception:
                log.exception("approver failed; treating %s as declined", name)
        if granted:
            return self._call_b(task_id, name, args, approved=True)
        return _error(
            "needs_approval",
            f"A human declined `{name}`, so it was not executed. "
            "Carry on without it, or explain why it is needed.",
        )

    def _call_b(self, task_id: str, name: str, args: dict, *, approved: bool) -> ToolResult:
        try:
            return self._rt.execute_tool(
                self.spec.agent_id, task_id, name, args,
                timeout_s=self.spec.tool_timeout_s, approved=approved,
            )
        except Exception as exc:  # contract says execute_tool never raises; guard anyway
            log.exception("execute_tool raised for %s", name)
            return _error("internal_error", f"Runtime raised while running `{name}`: {exc!r}")

    def _run_internal(self, task_id: str, name: str, args: dict) -> ToolResult:
        try:
            return self._internal[name].handler(ToolContext(self.spec.agent_id, task_id), args)
        except Exception as exc:
            log.exception("internal tool %s failed", name)
            return _error("internal_error", f"Orchestrator tool `{name}` failed: {exc!r}")

    # --- setup ---------------------------------------------------------------------------

    def _build_toolset(self) -> tuple[set[str], list[dict]]:
        b_schemas = self._rt.list_tools()
        b_names = {_tool_name(s) for s in b_schemas}
        if self.spec.tools is not None:
            unknown = set(self.spec.tools) - b_names
            if unknown:
                raise ValueError(f"{self.spec.agent_id}: runtime has no tools {sorted(unknown)}")
            b_schemas = [s for s in b_schemas if _tool_name(s) in self.spec.tools]
            b_names = set(self.spec.tools)
        clash = b_names & self._internal.keys()
        if clash:
            raise ValueError(f"internal tools clash with runtime tools: {sorted(clash)}")
        return b_names, b_schemas + [t.schema for t in self._internal.values()]

    def _system_message(self, user_input: str) -> dict:
        content = self.spec.system_prompt
        if self._memory is not None:
            try:
                recalled = self._memory(self.spec.agent_id, user_input) or ""
            except Exception:  # memory improves a run; it must never sink one
                log.exception("memory lookup failed for %s", self.spec.agent_id)
                recalled = ""
            if recalled.strip():
                content += "\n\n## Lessons from your past tasks\n" + recalled.strip()
        return {"role": "system", "content": content}

    def _past_deadline(self, start: float) -> bool:
        limit = self.spec.deadline_s
        return limit is not None and self._clock() - start >= limit


# --- message helpers ---------------------------------------------------------------------


def _tool_name(schema: dict) -> str:
    # OpenAI shape is {"type": "function", "function": {"name": ...}}; accept flat too.
    return schema.get("function", schema).get("name", "")


def _assistant_message(resp: LLMResponse) -> dict:
    msg: dict = {"role": "assistant", "content": resp.content or ""}
    if resp.tool_calls:
        msg["tool_calls"] = [
            {
                "id": c["id"],
                "type": "function",
                "function": {
                    "name": c.get("name", ""),
                    "arguments": c["args"] if isinstance(c.get("args"), str)
                    else json.dumps(c.get("args") or {}, ensure_ascii=False),
                },
            }
            for c in resp.tool_calls
        ]
    return msg


def _tool_message(call_id: str, result: ToolResult) -> dict:
    text = result.output if result.ok else f"[{result.error_type}] {result.output}"
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def _error(kind: str, message: str) -> ToolResult:
    return ToolResult(ok=False, output=message, error_type=kind, duration_ms=0)


def _add_usage(total: dict, usage: dict | None) -> None:
    for key in total:
        total[key] += int((usage or {}).get(key) or 0)
