"""The generic agent loop: call the model -> run its tool calls -> feed results back -> repeat.

Every role (PM, developer, QA, ...) runs on this one loop. Roles differ only in
their `AgentSpec` (prompt, which of B's tools they see) and the internal tools passed in
(delegate, ... — handled by the orchestrator, never sent to module B).

Human-in-the-loop works by suspending the run, not by blocking a thread. When the model
calls `ask_human` or a tool on the approval list (or B answers `needs_approval`), `run()`
returns early with stop_reason="waiting_human" and a `Suspension` holding the whole run
state as plain data. Once the human answers, `resume()` turns the answer into that tool
call's result and carries on from exactly where the run stopped.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Literal

from .contracts import LLMResponse, RuntimeAPI, ToolResult
from .tracing import TraceCallback, emit
from .context import compact_messages

log = logging.getLogger(__name__)

StopReason = Literal[
    "final_answer", "waiting_human", "max_steps", "deadline", "llm_error", "stuck", "crash", "queue_timeout",
    "goal_budget", "goal_deadline", "empty_final"
]

ASK_HUMAN = "ask_human"

# Tools that pause for a human before they run: the critical tools in module_api.md §6.
# Keep it short; every entry costs a round trip to a person. B still blocks its own
# critical tools even if one is missing here, so this list can add checks, never remove them.
DEFAULT_APPROVAL_TOOLS = frozenset({"git_push", "delete_file"})
CLOSING_BLOCKED_TOOLS = frozenset({'delegate', 'ask_pm', 'web_search', 'web_fetch', 'delete_file', 'git_push'})

# This text is all the model sees about when to ask, so it steers how often runs pause.
ASK_HUMAN_DESCRIPTION = (
    "Ask the human a question and pause until they reply. Use it only when you cannot do the "
    "task correctly without their input: the request is ambiguous in a way that changes the "
    "result, or you need something only they know (a preference, a target repo or branch, an "
    "account). Don't ask about anything your other tools can find out, and don't ask for "
    "permission to run a tool; risky actions are confirmed with the human automatically. For "
    "small choices, pick a sensible default, say what you assumed, and keep going. Ask one "
    "specific question, and offer options when there are any."
)

CUT_OFF_NOTICE = (
    "Your last reply was empty or cut off at the length limit, so nothing was done. Reply "
    "again, briefly: call a tool, or give a short final answer. Write a long file in parts."
)

ASK_HUMAN_SCHEMA = {
    "type": "function",
    "function": {
        "name": ASK_HUMAN,
        "description": ASK_HUMAN_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "One specific question; list the options if there are any.",
                }
            },
            "required": ["question"],
        },
    },
}


@dataclass
class AgentSpec:
    agent_id: str
    system_prompt: str
    tools: list[str] | None = None  # names of B's tools this agent may use; None = all
    temperature: float = 0.7
    max_steps: int = 20  # model calls per task, across resumes
    deadline_s: float | None = None  # active-time budget per task; waits on humans and teammates excluded
    tool_timeout_s: int = 60
    max_repeat_errors: int = 3  # same failing call this many times in a row ends the run
    allow_ask_human: bool = True
    approval_tools: frozenset[str] = DEFAULT_APPROVAL_TOOLS  # pause for a human before running
    max_repeat_successes: int = 3  # identical call AND result; 0 disables the no-progress guard
    finalize_steps: int = 0  # opt-in: reserve final calls for integration and delivery
    context_chars: int = 0
    tool_result_chars: int = 1600
    defer_cleanup: bool = False
    final_response_retries: int = 0

    def __post_init__(self):
        for name in ('finalize_steps', 'context_chars', 'tool_result_chars', 'final_response_retries'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < (1 if name == 'tool_result_chars' else 0):
                raise ValueError('Invalid execution control: ' + name)
        if self.final_response_retries > 1:
            raise ValueError('Only one supplementary final response is allowed')


@dataclass
class ToolContext:
    agent_id: str
    task_id: str
    # The run's conversation up to this call, as a copy: the last assistant message is the
    # one that made the call, and calls after this one in the same batch have no reply yet.
    messages: list[dict] = field(default_factory=list)


@dataclass
class InternalTool:
    """A tool the orchestrator answers itself. Its name must not clash with B's tools."""

    schema: dict  # OpenAI function-calling schema, same shape as list_tools() entries
    handler: Callable[[ToolContext, dict], ToolResult]
    # True when the call blocks on other agents (delegate, ask_pm). That time is theirs, so
    # it stays out of this agent's active time and never counts against its deadline.
    waits_on_others: bool = False


MemoryProvider = Callable[[str, str], str]  # (agent_id, task text) -> lessons to inject


@dataclass
class ToolOutcome:
    name: str
    args: dict
    ok: bool
    error_type: str | None
    output_fingerprint: str = ""
    output_excerpt: str = ""


@dataclass
class HumanRequest:
    kind: Literal["approval", "question"]
    call_id: str  # the tool call the human's answer will be attached to
    tool: str
    args: dict
    prompt: str  # what to show the human


@dataclass
class RunState:
    """Everything needed to continue a run. Plain data, so it can be stored and resumed later."""

    agent_id: str
    task_id: str
    messages: list[dict]  # full transcript, system message included
    first_new: int  # index of this task's first message
    queued: list[dict] = field(default_factory=list)  # tool calls left to run before the next model call
    steps: int = 0
    active_ms: int = 0  # time spent running; waiting for a human or a teammate is not counted
    usage: dict = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0})
    outcomes: list[ToolOutcome] = field(default_factory=list)
    last_text: str = ""
    attempt_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    evidence: dict = field(default_factory=dict)
    references: dict = field(default_factory=dict)
    written: list[str] = field(default_factory=list)
    final_only: bool = False
    redirected_question: bool = False
    step_limit: int | None = None


@dataclass
class Suspension:
    request: HumanRequest
    state: RunState


@dataclass
class RunResult:
    ok: bool
    stop_reason: StopReason
    output: str  # final answer, the prompt for the human, or why the run stopped
    steps: int  # model calls made
    duration_ms: int  # active time; waiting for a human or a teammate is not counted
    usage: dict
    # This task's messages from the user's message onward. Persist them as history once the
    # run has finished; while it is waiting for a human, continue with resume() instead.
    new_messages: list[dict] = field(default_factory=list)
    error_fingerprint: str | None = None  # the repeated failure, when stop_reason == "stuck"
    suspension: Suspension | None = None  # set when stop_reason == "waiting_human"
    tool_checks: list[dict] = field(default_factory=list)
    delivery: dict = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)
    supplementary_final: bool = False

    @property
    def waiting_for_human(self) -> bool:
        return self.suspension is not None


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


def repeated_success(outcomes: list[ToolOutcome], limit: int) -> tuple[str, str] | None:
    """Ignore suppressed calls; a different action/result permits verification again."""
    actual = [item for item in outcomes if item.error_type != "no_progress"]
    if limit < 1 or len(actual) < limit:
        return None
    tail = actual[-limit:]
    if not all(item.ok and item.output_fingerprint for item in tail):
        return None
    keys = {(item.name, json.dumps(item.args, sort_keys=True, ensure_ascii=False, default=str),
             item.output_fingerprint) for item in tail}
    if len(keys) == 1:
        name, args, _ = keys.pop()
        return name, args
    return None


def read_range(name, args):
    if name == 'read_file':
        return name, str(args.get('path')), str(args.get('start_line') or 1)
    return name, str(args.get('id')), str(args.get('offset', 0))


def repeated_reads(outcomes: list[ToolOutcome], limit: int) -> bool:
    """Catch a second pass over identical pages, including alternating A/B/A/B."""
    if limit < 1:
        return False
    pages = set()
    repeats = 0
    for item in reversed(outcomes):
        if item.error_type == 'no_progress' or item.name == 'list_dir':
            continue
        if item.name not in {'read_file', 'read_evidence'} or not item.ok:
            break
        key = (read_range(item.name, item.args), item.output_fingerprint)
        if key in pages:
            repeats += 1
            if repeats >= limit:
                return True
        pages.add(key)
    return False


class Agent:
    def __init__(
        self,
        spec: AgentSpec,
        runtime: RuntimeAPI,
        *,
        internal_tools: list[InternalTool] | None = None,
        memory: MemoryProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_trace: TraceCallback | None = None,
        budget_provider=None,
    ) -> None:
        self.spec = spec
        self._rt = runtime
        self._internal = {_tool_name(t.schema): t for t in internal_tools or []}
        self._memory = memory
        self._clock = clock
        self._on_trace = on_trace
        self._budget_provider = budget_provider
        self._b_tools, self._all_tools, self._schemas = self._build_toolset()

    def run(self, task_id: str, user_input: str, history: list[dict] | None = None, *,
            max_steps: int | None = None) -> RunResult:
        start = self._clock()
        messages = [self._system_message(user_input), *(history or [])]
        state = RunState(self.spec.agent_id, task_id, messages, first_new=len(messages))
        state.step_limit = max_steps
        messages.append({"role": "user", "content": user_input})
        self._trace(state, "agent_start", messages=messages)
        return self._drive(state, start)

    def resume(self, suspension: Suspension, *, answer: str = "", approved: bool = False) -> RunResult:
        """Continue a run that stopped with stop_reason="waiting_human".

        For a question, `answer` is the human's reply. For an approval, `approved` decides
        whether the tool runs, and `answer` can carry the reason for a refusal. The
        suspension itself is left untouched, so a failed resume can be retried from it.
        """
        state = copy.deepcopy(suspension.state)
        if state.agent_id != self.spec.agent_id:
            raise ValueError(f"suspension belongs to {state.agent_id}, not {self.spec.agent_id}")
        start = self._clock()
        req = suspension.request
        self._trace(state, "human_reply", kind=req.kind, tool=req.tool,
                    call_id=req.call_id, answer=answer, approved=approved)
        if req.kind == "question":
            result = ToolResult(True, answer.strip() or "(The human gave no answer.)", None, 0)
        elif approved:
            result = self._call_b(state.task_id, req.tool, req.args, approved=True)
        else:
            reason = f" Their reason: {answer.strip()}" if answer.strip() else ""
            result = _error(
                "needs_approval",
                f"A human declined `{req.tool}`, so it was not executed.{reason} "
                "Carry on without it, or explain why it is needed.",
            )
        self._record(state, req.call_id, req.tool, req.args, result)
        return self._drive(state, start)

    # --- the loop ------------------------------------------------------------------------

    def _drive(self, state: RunState, start: float) -> RunResult:
        # Guards are checked only between batches: every tool_call id in an assistant
        # message needs a matching tool message, or the next chat() call is rejected.
        while True:
            while state.queued:
                call = state.queued.pop(0)
                outcome = self._dispatch(state, call)
                if isinstance(outcome, HumanRequest):
                    return self._suspend(state, outcome, start)
                self._record(state, call.get("id", ""), call.get("name", ""), call.get("args"), outcome)

            if state.outcomes:
                fingerprint = repeated_error(state.outcomes, self.spec.max_repeat_errors)
                if fingerprint:
                    last, n = state.outcomes[-1], self.spec.max_repeat_errors
                    log.warning("%s/%s stuck on %s", state.agent_id, state.task_id, fingerprint)
                    output = (f"Stopped: `{last.name}` failed with {last.error_type} "
                              f"{n} times in a row with the same arguments.")
                    return self._finish(state, start, False, "stuck", output, fingerprint=fingerprint)

            limit = state.step_limit if state.step_limit is not None else self.spec.max_steps
            if state.steps >= limit:
                output = self._stopped(state, "max_steps")
                return self._finish(state, start, False, "max_steps", output)
            if self._past_deadline(state, start):
                return self._finish(state, start, False, "deadline", self._stopped(state, "deadline"))

            budget = self._budget_provider(state.task_id) if self._budget_provider else None
            owner = bool(budget and state.task_id.count('.') == 0 and state.agent_id == budget.owner)
            if budget:
                stopped = budget.take_call(owner)
                if stopped:
                    return self._finish(state, start, False, stopped, self._stopped(state, stopped))
            left = limit - state.steps
            if budget:
                left = min(left, budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls))
            closing = bool(self.spec.finalize_steps and left <= self.spec.finalize_steps)
            state.final_only = bool(self.spec.finalize_steps and left <= 1)
            schemas = self._schemas
            if closing or budget and budget.phase == 'recovery':
                schemas = [s for s in schemas if _tool_name(s) not in CLOSING_BLOCKED_TOOLS]
            stalled = self.spec.context_chars and repeated_reads(state.outcomes, self.spec.max_repeat_successes)
            if stalled:
                schemas = [s for s in schemas if _tool_name(s) not in {'read_file', 'read_evidence'}]
            if state.final_only:
                schemas = []
            messages = (compact_messages(state.messages, state.first_new, state.references,
                         state.evidence, max_chars=self.spec.context_chars,
                         result_chars=self.spec.tool_result_chars)
                        if self.spec.context_chars else copy.deepcopy(state.messages))
            if self.spec.finalize_steps or budget:
                messages[0]['content'] += ('\nExecution control: ' + json.dumps(budget.snapshot() if budget else {})
                    + f'; calls left for this attempt including this call: {left}. '
                    + ('FINAL RESPONSE ONLY. State actual artifacts, checks and limitations.' if state.final_only else
                       'CLOSING: merge existing work, save required artifacts, perform one focused check and deliver.'
                       if closing else 'Write the smallest required artifact early, then improve it. Batch essential human questions. Keep temporary validation files; avoid optional cleanup.'))

            if self.spec.context_chars and not state.final_only:
                messages[0]['content'] += (
                    '\nLarge files do not fit in chat. Avoid paging through whole files. Use run_python '
                    'when available to locate relevant definitions and print short snippets, then patch '
                    'in place and verify. When leading a team, delegate implementation early, before '
                    'reading the implementation yourself. Preserve unrelated work. For extensions, '
                    'use update_file with short unique anchors or run_python to patch one section '
                    'at a time. Do not rewrite a whole large file in one tool call. '
                    'Route clarification questions through ask_human or ask_pm when available. '
                    'A final reply ends the task. Only send it after delivery or to report a blocker.')
            if stalled and not state.final_only:
                messages.append({'role': 'user', 'content': (
                    'Execution control: repeated page scan detected. Stop scanning. Delegate now if '
                    'appropriate and available, otherwise apply the requested change using a small '
                    'script or a targeted edit. For analysis, summarize evidence already collected.')})
            state.steps += 1
            self._trace(state, "model_request", messages=messages, raw_messages=state.messages,
                        tools=schemas, step=state.steps, closing=closing,
                        budget=budget.snapshot() if budget else None)
            try:
                resp = self._rt.chat(
                    messages,
                    schemas or None,
                    agent_id=state.agent_id,
                    task_id=state.task_id,
                    temperature=self.spec.temperature,
                )
            except Exception as exc:  # B already retried; don't multiply retries here
                log.exception("chat failed for %s/%s", state.agent_id, state.task_id)
                return self._finish(state, start, False, "llm_error", f"Model call failed: {exc!r}")

            _add_usage(state.usage, resp.usage)
            finish = getattr(resp, "finish_reason", None)  # runtimes without it never report a cut
            if not resp.tool_calls and (not (resp.content or '').strip() or finish == "length"):
                # An empty or cut-off reply is not an answer. Ask once for a short one, then stop.
                self._trace(state, "model_response", message=_assistant_message(resp),
                            usage=resp.usage, finish_reason=finish)
                if self.spec.final_response_retries and (state.final_only or state.steps >= limit
                        or state.messages[-1].get('content') == CUT_OFF_NOTICE):
                    return self._retry_final(state, start, budget, owner)
                if state.messages[-1].get("content") == CUT_OFF_NOTICE:
                    return self._finish(state, start, False, "llm_error",
                                        state.last_text or "The model's replies were empty or cut off.")
                state.messages.append({"role": "user", "content": CUT_OFF_NOTICE})
                continue
            state.messages.append(_assistant_message(resp))
            self._trace(state, "model_response", message=state.messages[-1], usage=resp.usage)
            if resp.content:
                state.last_text = resp.content
            if not resp.tool_calls:
                # A conversational question never reaches the human handler. Give
                # the goal owner one chance to route it, within the normal budget.
                if (owner and self.spec.allow_ask_human and left > 1
                        and not state.redirected_question and not state.written
                        and (resp.content or '').rstrip().endswith(('?', '？'))):
                    state.redirected_question = True
                    state.messages.append({'role': 'user', 'content': (
                        'Execution control: a prose question cannot pause this run. If input is needed, '
                        'use ask_human now. Otherwise finish the requested work. Never assume approval. '
                        'If already done, return the actual handoff and limitations.')})
                    continue
                return self._finish(state, start, True, "final_answer", resp.content or "")
            state.queued = list(resp.tool_calls)

    def _record(self, state: RunState, call_id: str, name: str, args, result: ToolResult) -> None:
        state.messages.append(_tool_message(call_id, result))
        eid = state.attempt_id + ':' + str(len(state.messages) - 1)
        state.references[len(state.messages) - 1] = eid
        state.evidence[eid] = {'name': name, 'ok': result.ok, 'text': state.messages[-1]['content']}
        if result.ok and name in {'write_file', 'update_file'} and isinstance(args, dict):
            path = args.get('path')
            if isinstance(path, str) and path not in state.written:
                state.written.append(path)
        self._trace(state, "tool_result", name=name, args=args, ok=result.ok,
                    error_type=result.error_type, message=state.messages[-1])
        state.outcomes.append(
            ToolOutcome(name, args if isinstance(args, dict) else {}, result.ok, result.error_type,
                        hashlib.sha256(result.output.encode()).hexdigest(), result.output[:1000])
        )

    def _retry_final(self, state, start, budget, owner):
        """One independent, tool-free reply; never promote reasoning to a final answer."""
        # A worker may spend one ordinary call, never the owner's reserved
        # capacity or the separate goal-level supplementary response.
        if budget:
            allowed = budget.take_final_call(True) if owner else budget.take_call(False) is None
            if not allowed:
                return self._finish(state, start, False, 'empty_final', self._stopped(state, 'empty_final'))
        state.steps += 1
        state.final_only = True
        state.messages.append({'role': 'user', 'content':
            'The final reply had no usable answer. This is the sole supplementary response. '
            'Do not reason at length or request tools. Give a short user-facing handoff: actual saved '
            'paths, checks actually run and unresolved requirements. Do not claim acceptance.'})
        # Use a short, independent handoff prompt instead of replaying the
        # tool-heavy context that produced the empty answer.
        messages = compact_messages(state.messages, state.first_new, state.references, state.evidence,
                                    max_chars=min(self.spec.context_chars or 6000, 6000),
                                    result_chars=min(self.spec.tool_result_chars, 350))
        messages[-1]['content'] += '\nPaths observed in successful writes: ' + json.dumps(state.written)
        self._trace(state, 'model_request', messages=messages, raw_messages=state.messages,
                    tools=[], step=state.steps, closing=True, final_response_retry=True,
                    budget=budget.snapshot() if budget else None)
        try:
            resp = self._rt.chat(messages, None, agent_id=state.agent_id, task_id=state.task_id,
                                 temperature=self.spec.temperature)
        except Exception as exc:
            return self._finish(state, start, False, 'empty_final', f'Final supplementary reply failed: {exc!r}')
        _add_usage(state.usage, resp.usage)
        state.messages.append(_assistant_message(resp))
        self._trace(state, 'model_response', message=state.messages[-1], usage=resp.usage,
                    finish_reason=getattr(resp, 'finish_reason', None), final_response_retry=True)
        for call in resp.tool_calls or []:
            self._record(state, call.get('id', ''), call.get('name', ''), call.get('args'),
                         _error('closing', 'Supplementary response cannot execute any tools.'))
        if resp.tool_calls or not (resp.content or '').strip() or getattr(resp, 'finish_reason', None) == 'length':
            return self._finish(state, start, False, 'empty_final', self._stopped(state, 'empty_final'))
        return replace(self._finish(state, start, True, 'final_answer', resp.content), supplementary_final=True)

    def _suspend(self, state: RunState, request: HumanRequest, start: float) -> RunResult:
        log.info("%s/%s waiting for human (%s)", state.agent_id, state.task_id, request.kind)
        self._trace(state, "human_request", kind=request.kind, tool=request.tool,
                    args=request.args, call_id=request.call_id, prompt=request.prompt)
        return self._finish(state, start, False, "waiting_human", request.prompt,
                            suspension=Suspension(request, state))

    def _finish(
        self,
        state: RunState,
        start: float,
        ok: bool,
        reason: StopReason,
        output: str,
        *,
        fingerprint: str | None = None,
        suspension: Suspension | None = None,
    ) -> RunResult:
        state.active_ms += int((self._clock() - start) * 1000)
        self._trace(state, "agent_pause" if suspension else "agent_finish", ok=ok,
                    stop_reason=reason, output=output, active_ms=state.active_ms,
                    usage=state.usage, new_messages=state.messages[state.first_new:])
        return RunResult(
            ok=ok,
            stop_reason=reason,
            output=output,
            steps=state.steps,
            duration_ms=state.active_ms,
            usage=dict(state.usage),
            new_messages=state.messages[state.first_new:],
            error_fingerprint=fingerprint,
            suspension=suspension,
            tool_checks=[{'tool': item.name, 'ok': item.ok, 'error_type': item.error_type,
                          'output': item.output_excerpt, 'attempt_id': state.attempt_id}
                         for item in state.outcomes if item.name in {'run_tests', 'run_python'}],
        )

    def _past_deadline(self, state: RunState, start: float) -> bool:
        limit = self.spec.deadline_s
        return limit is not None and state.active_ms / 1000 + self._clock() - start >= limit

    def _trace(self, state: RunState, event: str, **payload) -> None:
        emit(self._on_trace, event, state.agent_id, state.task_id,
             attempt_id=state.attempt_id, **payload)

    # --- tool dispatch -------------------------------------------------------------------

    def _stopped(self, state, reason):
        return (f'Stopped without final delivery: {reason}. Written paths (not acceptance evidence): '
                + json.dumps(state.written, ensure_ascii=False)
                + '. Inspect saved artifacts; unfinished requirements remain unverified.')

    def _dispatch(self, state: RunState, call: dict) -> ToolResult | HumanRequest:
        task_id = state.task_id
        name, args, call_id = call.get("name", ""), call.get("args"), call.get("id", "")
        if state.final_only:
            return _error('closing', 'Final response only: tool call was not executed. Report saved work and limitations.')
        if isinstance(args, str):  # B hands back arguments that were not valid JSON as the raw text
            if self.spec.context_chars and len(args) > 4000 and name in {'write_file', 'update_file', 'run_python'}:
                return _error('invalid_args',
                              f'Invalid JSON ({len(args)} characters). Nothing ran. Do not resend the file. '
                              'For an existing file use update_file on ONE short unique anchor, keeping '
                              'the anchor in the replacement for later inserts. For a new file write a '
                              'minimal skeleton first. Add one small section per call (under 2000 characters), '
                              'then verify. Never overwrite previously working features.')
            return _error("invalid_args",
                          f"The arguments for `{name}` were not valid JSON, so it did not run: "
                          f"{args[:300]!r}. Send the call again with a JSON object. If a long "
                          "argument was cut off, write the file in smaller parts.")
        if not isinstance(args, dict):
            return _error("invalid_args", f"Arguments for `{name}` must be a JSON object.")

        # Some providers still emit tools omitted from the current schema.
        # Reject a stale page request, without blocking access to unseen pages.
        if (name in {'read_file', 'read_evidence'} and self.spec.context_chars
                and repeated_reads(state.outcomes, self.spec.max_repeat_successes)):
            for prior in reversed(state.outcomes):
                if prior.name not in {'read_file', 'read_evidence', 'list_dir'}:
                    break
                if prior.ok and prior.name == name and read_range(name, prior.args) == read_range(name, args):
                    return _error('no_progress', 'This page was already returned. Do not scan the file again. '
                                  'Delegate the change with a concrete brief now, or use a targeted edit '
                                  'and test it. For a review, summarize findings and missing evidence.')
        if name == 'read_evidence' and self.spec.context_chars:
            eid, offset = args.get('id'), args.get('offset', 0)
            if not isinstance(eid, str) or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                return _error('invalid_args', 'read_evidence needs a string id and nonnegative integer offset.')
            item = state.evidence.get(eid)
            if not item:
                return _error('invalid_args', 'Unknown evidence ID in this attempt.')
            size = min(12000, max(1, self.spec.context_chars // 2))
            end = offset + size
            page = item['text'][offset:end]
            if end < len(item['text']):
                page += f'\n[More: read_evidence id={eid} offset={end}]'
            return ToolResult(True, page, None, 0)
        budget = self._budget_provider(task_id) if self._budget_provider else None
        if budget and budget.seconds_left() <= 0:
            return _error('goal_deadline', 'Goal time expired; this tool call was not executed.')
        owner = bool(budget and '.' not in task_id and state.agent_id == budget.owner)
        limit = state.step_limit if state.step_limit is not None else self.spec.max_steps
        left = limit - state.steps + 1
        if budget:
            left = min(left, budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls))
        if (self.spec.finalize_steps and left <= self.spec.finalize_steps or budget and budget.phase == 'recovery') and name in CLOSING_BLOCKED_TOOLS:
            return _error('closing', 'Closing phase: integrate saved work and deliver; this call was not executed.')
        if name in {'web_search', 'web_fetch'} and name in self._b_tools and budget and not budget.take_web(state.agent_id):
            return _error('research_budget', 'Research limit reached. Use existing evidence; write required outputs with explicit uncertainties.')
        if self.spec.defer_cleanup and name == 'delete_file' and args.get('path') in state.written:
            parts = str(args['path']).replace('\\', '/').split('/')
            if any(part in {'.scratch', '.validation'} for part in parts):
                return _error('cleanup_deferred', 'Temporary file retained until after delivery. No deletion or approval occurred.')

        if name == ASK_HUMAN and self.spec.allow_ask_human:
            question = args.get("question")
            if not isinstance(question, str) or not question.strip():
                return _error("invalid_args", "`ask_human` needs a non-empty `question` string.")
            return HumanRequest("question", call_id, name, args, question.strip())

        if name in self._internal:
            return self._run_internal(state, name, args)
        if name not in self._b_tools:
            available = ", ".join(sorted(self._all_tools))
            return _error("invalid_args", f"Unknown tool `{name}`. Available: {available}")

        previous = repeated_success(state.outcomes, self.spec.max_repeat_successes)
        if previous == (name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)):
            return _error("no_progress", "This exact tool call already succeeded repeatedly with the "
                          "same output. It was not executed again. Use the existing evidence to "
                          "report your findings, or take a different action if something must change.")

        if name in self.spec.approval_tools:
            return self._approval_request(call_id, name, args)
        result = self._call_b(task_id, name, args, approved=False)
        if result.error_type == "needs_approval":  # B is the last gate even when our list misses a tool
            log.warning("`%s` needed approval but is not in approval_tools", name)
            return self._approval_request(call_id, name, args)
        return result

    def _approval_request(self, call_id: str, name: str, args: dict) -> HumanRequest:
        shown = json.dumps(args, ensure_ascii=False)[:500]
        prompt = f"{self.spec.agent_id} wants to run `{name}` with {shown}. Allow?"
        return HumanRequest("approval", call_id, name, args, prompt)

    def _call_b(self, task_id: str, name: str, args: dict, *, approved: bool) -> ToolResult:
        try:
            return self._rt.execute_tool(
                self.spec.agent_id, task_id, name, args,
                timeout_s=self.spec.tool_timeout_s, approved=approved,
            )
        except Exception as exc:  # contract says execute_tool never raises; guard anyway
            log.exception("execute_tool raised for %s", name)
            return _error("internal_error", f"Runtime raised while running `{name}`: {exc!r}")

    def _run_internal(self, state: RunState, name: str, args: dict) -> ToolResult:
        tool = self._internal[name]
        began = self._clock()
        try:
            return tool.handler(ToolContext(self.spec.agent_id, state.task_id, list(state.messages)), args)
        except Exception as exc:
            log.exception("internal tool %s failed", name)
            return _error("internal_error", f"Orchestrator tool `{name}` failed: {exc!r}")
        finally:
            if tool.waits_on_others:
                # _finish and _past_deadline add the whole stretch since `start`, this wait
                # included, so taking it off here leaves only the agent's own time. A call
                # that crashed after waiting still waited.
                state.active_ms -= int((self._clock() - began) * 1000)

    # --- setup ---------------------------------------------------------------------------

    def _build_toolset(self) -> tuple[set[str], set[str], list[dict]]:
        if ASK_HUMAN in self._internal:
            raise ValueError(f"`{ASK_HUMAN}` is reserved for the agent loop")
        if self.spec.context_chars and 'read_evidence' in self._internal:
            raise ValueError('read_evidence is reserved for the agent loop')

        b_schemas = self._rt.list_tools()
        b_names = {_tool_name(s) for s in b_schemas}
        if self.spec.tools is not None:
            unknown = set(self.spec.tools) - b_names
            if unknown:
                raise ValueError(f"{self.spec.agent_id}: runtime has no tools {sorted(unknown)}")
            b_schemas = [s for s in b_schemas if _tool_name(s) in self.spec.tools]
            b_names = set(self.spec.tools)

        local_names = set(self._internal) | {ASK_HUMAN}
        clash = b_names & local_names
        if clash:
            raise ValueError(f"orchestrator tools clash with runtime tools: {sorted(clash)}")

        schemas = b_schemas + [t.schema for t in self._internal.values()]
        all_names = b_names | set(self._internal)
        if self.spec.allow_ask_human:
            schemas.append(ASK_HUMAN_SCHEMA)
            all_names.add(ASK_HUMAN)
        if self.spec.context_chars:
            schemas.append({'type': 'function', 'function': {'name': 'read_evidence',
                'description': 'Read full retained tool evidence in this attempt, up to 12000 characters per page.',
                'parameters': {'type': 'object', 'properties': {'id': {'type': 'string'},
                               'offset': {'type': 'integer'}}, 'required': ['id']}}})
            all_names.add('read_evidence')
        return b_names, all_names, schemas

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
                    # Arguments that were not a JSON object go back as {}: some servers parse
                    # the history's arguments and reject the whole request otherwise. The
                    # tool reply quotes what the model actually sent.
                    "arguments": json.dumps(c["args"] if isinstance(c.get("args"), dict) else {},
                                            ensure_ascii=False),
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
