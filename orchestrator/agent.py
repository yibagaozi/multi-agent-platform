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
import math
import posixpath
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Literal

from .budget import WorkWindow
from .contracts import LLMResponse, RuntimeAPI, ToolResult
from .tracing import TraceCallback, emit
from .context import compact_messages, merge_user_messages, message_size
from .delivery import handoff as delivery_handoff, inventory as delivery_inventory, workspace_digest
from .finish import (FINISH, FINISH_SCHEMA, carry_unaccounted_issues, format_rejection, issue_reminder,
                     outstanding_issues, parse_finish_args, verify_finish)
from .progress import TaskProgress, _norm_path as _workspace_path, edit_path
from .review import RECORD_FINDING, REVIEW_PROMPT, REVIEW_TOOLS, Review
from .evidence import EvidenceData, EvidenceStore, recent_evidence

log = logging.getLogger(__name__)

StopReason = Literal[
    "final_answer", "waiting_human", "max_steps", "deadline", "llm_error", "stuck", "crash", "queue_timeout",
    "goal_budget", "goal_deadline", "empty_final", "unverified_finish"
]

ASK_HUMAN = "ask_human"

# Tools that pause for a human before they run: the critical tools in module_api.md §6.
# Keep it short; every entry costs a round trip to a person. B still blocks its own
# critical tools even if one is missing here, so this list can add checks, never remove them.
DEFAULT_APPROVAL_TOOLS = frozenset({"git_push", "delete_file"})
WEB_TOOLS = frozenset({'web_search', 'web_fetch'})
WEB_CACHE_HEADERS = ('[source-status: available; cache-hit]', '[source-status: available; shared-cache-hit]',
                     '[unavailable; cache-hit]', '[unavailable; shared-cache-hit]')
CLOSING_BLOCKED_TOOLS = frozenset({'delegate', 'ask_pm', 'web_search', 'web_fetch', 'delete_file', 'git_push'})
READ_FOOTER = re.compile(
    r'\n\[Lines (\d{1,12})-(\d{1,12}) of (\d{1,12})\. Call read_file with start_line=(\d{1,12}) to read on\.\]\Z'
)

# This text is all the model sees about when to ask, so it steers how often runs pause.
ASK_HUMAN_DESCRIPTION = (
    "Ask the human requester a question and pause until they reply. The requester expects to be "
    "consulted about the request itself: before you commit to an approach, ask about open points "
    "that would change the result, such as rules or edge cases the request leaves unclear, sources "
    "that conflict or look outdated, audience, scope or emphasis, and risk tolerance or timing, "
    "especially where the request invites questions. Put them in one message as a short numbered "
    "list, each with the default you will use if they do not say, then continue with their "
    "answers. If no one answers, go ahead with your defaults and state them in the delivery. "
    "Don't ask about anything your other tools can find out, and don't ask for permission to run "
    "a tool; risky actions are confirmed with the human automatically."
)

CUT_OFF_NOTICE = (
    "Your last reply was empty or cut off at the length limit, so nothing was done. Reply "
    "again, briefly: call a tool, or give a short final answer. Write a long file in parts."
)

WRITE_IN_PARTS = (
    'Write large files in parts. If update_file is unavailable, produce a smaller complete file. '
    'Otherwise write a minimal skeleton for a new file. Preserve existing work. '
    'Use update_file on ONE short unique anchor per section (under 2000 characters). '
    'Replace NEXT_1 with the section plus NEXT_2, advance the marker each time, remove the final '
    'marker and verify. Inspect the current file before retrying a failed edit.'
)
CONTEXT_GUIDANCE = (
    '\nLarge files do not fit in chat. Avoid paging through whole files. Use run_python '
    'when available to locate relevant definitions and print short snippets, then patch '
    'in place and verify. '
    'Preserve unrelated work. Prefer update_file with short unique anchors or a batch of edits. '
    'Do not rewrite a whole large file in one tool call. ' + WRITE_IN_PARTS + ' '
    'For approximate length targets, trim at most once, then deliver. '
    'Batch related checks in one run_python script when available. '
    'A final reply ends the task. Only send it after delivery or to report a blocker.'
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
    finalize_steps: int = 0  # opt-in: reserve final calls for integration and delivery
    context_chars: int = 0
    defer_cleanup: bool = False
    completion: Literal['text', 'finish'] = 'text'
    # A model call that fails for a passing reason (timeout, dropped connection, rate limit,
    # server error) is asked again in place this many times, after waiting model_retry_wait_s,
    # then twice and four times as long. The deadline still applies to the waits.
    model_retries: int = 3
    model_retry_wait_s: float = 15.0

    def __post_init__(self):
        if self.completion not in ('text', 'finish'):
            raise ValueError('Invalid execution control: completion')
        if isinstance(self.model_retries, bool) or not isinstance(self.model_retries, int) or self.model_retries < 0:
            raise ValueError('Invalid execution control: model_retries')
        wait = self.model_retry_wait_s
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not math.isfinite(wait) or wait < 0:
            raise ValueError('Invalid execution control: model_retry_wait_s')
        for name in ('finalize_steps', 'context_chars'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError('Invalid execution control: ' + name)


@dataclass
class ToolContext:
    agent_id: str
    task_id: str
    # The run's conversation up to this call, as a copy: the last assistant message is the
    # one that made the call, and calls after this one in the same batch have no reply yet.
    messages: list[dict] = field(default_factory=list)
    # Only this actor's own side runs, completed while this call was blocked.
    consultations: list[TaskProgress] = field(default_factory=list)
    delegated_work: bool = False
    saved_branches: list[str] = field(default_factory=list)
    merged_by_children: list[str] = field(default_factory=list)
    window: WorkWindow | None = None


@dataclass
class InternalTool:
    """A tool the orchestrator answers itself. Its name must not clash with B's tools."""

    schema: dict  # OpenAI function-calling schema, same shape as list_tools() entries
    handler: Callable[[ToolContext, dict], ToolResult]
    # True when the call blocks on other agents (delegate, ask_pm). That time is theirs, so
    # it stays out of this agent's active time and never counts against its deadline.
    waits_on_others: bool = False
    # Optional predicate (agent_id, task_id) -> bool; when False, hide from model schemas
    # while keeping execution-side rejection as backstop.
    available: Callable[[str, str], bool] | None = None


MemoryProvider = Callable[[str, str], str]  # (agent_id, task text) -> lessons to inject


@dataclass
class ToolOutcome:
    name: str
    args: dict
    ok: bool
    error_type: str | None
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
    evidence: EvidenceData = field(default_factory=EvidenceData)
    references: dict = field(default_factory=dict)
    written: list[str] = field(default_factory=list)
    partial_reads: dict[str, tuple[int, int]] = field(default_factory=dict)
    final_only: bool = False
    review_wrap: bool = False
    redirected_question: bool = False
    step_limit: int | None = None
    text_nudged: bool = False
    text_fallback_rejected: bool = False
    finish_rejections: int = 0
    last_finish_reject_err: str | None = None
    final_only_reason: StopReason = "max_steps"
    calls_left: int = 2  # model calls left when the current reply was requested, that one included
    pm_consultation: bool = False
    progress: TaskProgress = field(default_factory=TaskProgress)
    before_digest: dict | None = None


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
    progress: TaskProgress | None = None
    verification: dict | None = None
    # Teammate-reported issues (id, from, text) this run's delivery did not name as fixed or open.
    outstanding_issues: list[dict] = field(default_factory=list)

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


def _norm_path(path: object) -> str:
    return posixpath.normpath(str(path).replace("\\", "/"))


def _record_page(state: RunState, path: str, start: int, output: str) -> None:
    # The last page has no footer. Reinsert partial pages in most-recent order.
    previous = state.partial_reads.pop(path, None)
    footer = READ_FOOTER.search(output)
    if not footer:
        return
    first, end, total, next_line = map(int, footer.groups())
    start = start if type(start) is int else 1
    if first == max(start, 1) and first <= end < total and next_line == end + 1:
        if previous and previous[1] == total:
            end = max(end, previous[0])
        state.partial_reads[path] = (end, total)


def _evidence_detail(name: str, args: object) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "url", "query", "branch"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())[:40]
    return ""


def repeated_error(outcomes: list[ToolOutcome], limit: int) -> str | None:
    """Return the fingerprint if the last `limit` tool calls are the same failure, else None.

    "In a row" is what separates being stuck from debugging: a model that edits a file
    between two failing test runs breaks the streak; one that just re-runs does not.
    `finish` calls are excluded (bounded separately by finish rejection limits).
    A limit below 1 disables the check.
    """
    if limit < 1 or len(outcomes) < limit:
        return None
    tail_outcomes = outcomes[-limit:]
    if any(o.name == FINISH for o in tail_outcomes):
        return None
    tail = {error_fingerprint(o) for o in tail_outcomes}
    if len(tail) == 1 and None not in tail:
        return tail.pop()
    return None


_QUESTION_MARK = re.compile(r"""[?？](?=\s|$|["'”’)\]*])""")
_DECISION_REQUEST = re.compile(
    r"\b(?:like|need|await(?:ing)?|want)\s+your\s+(?:sign-?off|approval|confirmation|go-ahead|decision)\b"
    r"|\bplease confirm\b.*?\bbefore\b|确认后再|批准后再|等[你您](?:确认|批准|拍板)"
    r"|请您?确认(?:是否|用哪|选题|方案|方向|范围|后再|再)",
    re.I,
)
_OPTIONAL_FOLLOWUP = re.compile(
    r"需要我|还需要|要不要我|\b(?:would you like|do you want me|let me know if you(?:['’]d| would) like"
    r"|if you need any|anything else)\b", re.I,
)


def _needs_human_redirect(text: str, outcomes: list[ToolOutcome]) -> bool:
    if any(o.ok and o.name == 'git_publish' for o in outcomes):
        return False
    has_work = any(o.ok and o.name in {'run_python', 'delegate', 'git_merge'} for o in outcomes)
    paragraph = re.split(r'\n\s*\n', text.strip())[-1]
    if _DECISION_REQUEST.search(paragraph) or (
            re.search(r'\bbefore I (?:proceed|brief|start|delegate|implement|write|draft)\b', paragraph, re.I)
            and re.search(r'\b(?:approve|sign-?off|confirm|go-ahead|your call)\b', paragraph, re.I)):
        return True
    if has_work and _OPTIONAL_FOLLOWUP.search(paragraph):
        return False
    return bool(_QUESTION_MARK.search(paragraph) or
                (not has_work and len(_QUESTION_MARK.findall(text[-800:])) >= 2))


class Agent:
    def __init__(
        self,
        spec: AgentSpec,
        runtime: RuntimeAPI,
        *,
        internal_tools: list[InternalTool] | None = None,
        memory: MemoryProvider | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        on_trace: TraceCallback | None = None,
        budget_provider=None,
        evidence_provider: Callable[[str], EvidenceStore] | None = None,
        verification_provider: Callable[[str], dict] | None = None,
        review: Review | None = None,
    ) -> None:
        self._review = review
        self._work = None
        self.spec = spec
        self._rt = runtime
        self._internal = {_tool_name(t.schema): t for t in internal_tools or []}
        self._memory = memory
        self._clock = clock
        self._sleep = sleep
        self._on_trace = on_trace
        self._budget_provider = budget_provider
        self._evidence_provider = evidence_provider
        self._verification_provider = verification_provider
        self._b_tools, self._all_tools, self._schemas = self._build_toolset()

    def worker(self, window: WorkWindow) -> Agent:
        # A PM consultation can run beside the same member's normal task.
        worker = copy.copy(self)
        worker._work = window
        return worker

    @property
    def _timer(self):
        return self._review or self._work

    def reviewer(self, review: Review) -> Agent:
        # Keep role, history and tools intact for the member's next production assignment.
        spec = replace(self.spec, system_prompt=REVIEW_PROMPT, tools=sorted(self._b_tools & REVIEW_TOOLS),
                       completion='finish', allow_ask_human=False)
        return Agent(spec, self._rt, internal_tools=[InternalTool(RECORD_FINDING, review.record)],
                     clock=self._clock, sleep=self._sleep, on_trace=self._on_trace, review=review,
                     budget_provider=self._budget_provider, evidence_provider=self._evidence_provider,
                     verification_provider=self._verification_provider)

    def _evidence(self, state):
        store = self._evidence_provider(state.task_id) if self._evidence_provider else None
        return store if store is not None else EvidenceStore(state.evidence)

    def _evidence_view(self, state):
        entries = self._evidence(state).snapshot()
        refs = {i: ref for i, ref in state.references.items()
                if (ref[0] if isinstance(ref, tuple) else ref) in entries}
        return refs, entries

    def run(self, task_id: str, user_input: str, history: list[dict] | None = None, *,
            max_steps: int | None = None, pm_consultation: bool = False) -> RunResult:
        start = self._clock()
        messages = [self._system_message(user_input), *(history or [])]
        before = (workspace_digest(self._rt, self.spec.agent_id)
                  if self.spec.completion == 'finish' and not pm_consultation and not self._verification_provider
                  else None)
        state = RunState(self.spec.agent_id, task_id, messages, first_new=len(messages),
                         step_limit=max_steps, pm_consultation=pm_consultation, before_digest=before)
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
            had_queued = bool(state.queued)
            while state.queued:
                call = state.queued.pop(0)
                if (self._timer and self._timer.seconds_left() <= 0
                        and call.get('name') != FINISH
                        and not (self._review and call.get('name') == 'record_finding')):
                    self._record(state, call.get('id', ''), call.get('name', ''), call.get('args'),
                                 _error('deadline', 'Assignment expired. Tool was not executed.'))
                    continue
                if (self.spec.completion == 'finish' and not state.pm_consultation
                        and call.get("name") == FINISH):
                    done = self._handle_finish_call(state, call, start)
                    if done is not None:
                        return done
                    continue
                outcome = self._dispatch(state, call)
                if isinstance(outcome, HumanRequest):
                    return self._suspend(state, outcome, start)
                self._record(state, call.get("id", ""), call.get("name", ""), call.get("args"), outcome)
            if self._work and self._work.seconds_left() <= 0:
                return self._finish(state, start, False, 'deadline', self._stopped(state, 'deadline'))
            if had_queued and self.spec.completion == 'finish' and not state.pm_consultation:
                if state.final_only:
                    return self._finish_program_handoff(state, start, state.final_only_reason)
                if state.finish_rejections >= 3 and state.last_finish_reject_err is not None:
                    err = state.last_finish_reject_err
                    data = {
                        "status": "unverified",
                        "hard_fails": [err],
                        "warnings": [],
                        "unknowns": [],
                        "declared_artifacts": [],
                        "declared_checks": [],
                        "open_issues": [],
                        "review_findings": [],
                        "source": "finish_tool",
                    }
                    self._trace(state, "finish_verification", accepted=True, unverified=True, report=data)
                    state.progress.verification_note = f"finish: unverified | fails: {err[:48]}"
                    return self._finish(
                        state, start, False, "unverified_finish",
                        state.last_text or self._stopped(state, "unverified_finish"),
                        verification=data,
                    )

            if state.outcomes:
                fingerprint = repeated_error(state.outcomes, self.spec.max_repeat_errors)
                if fingerprint:
                    last, n = state.outcomes[-1], self.spec.max_repeat_errors
                    log.warning("%s/%s stuck on %s", state.agent_id, state.task_id, fingerprint)
                    output = (f"Stopped: `{last.name}` failed with {last.error_type} "
                              f"{n} times in a row with the same arguments.")
                    return self._finish(state, start, False, "stuck", output, fingerprint=fingerprint)

            limit = self._step_limit(state)
            if state.steps >= limit:
                output = self._stopped(state, "max_steps")
                return self._finish(state, start, False, "max_steps", output)
            if self._past_deadline(state, start):
                return self._finish(state, start, False, "deadline", self._stopped(state, "deadline"))

            budget = self._budget_provider(state.task_id) if self._budget_provider else None
            owner = bool(budget and state.task_id.count('.') == 0 and state.agent_id == budget.owner)
            if budget:
                stopped = budget.take_call(owner, review=self._review is not None)
                if stopped:
                    return self._finish(state, start, False, stopped, self._stopped(state, stopped))
            left = limit - state.steps
            local_last = left <= 1
            time_closing = time_final = False
            if budget:
                shared_left = budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls)
                left = min(left, shared_left)
                if self.spec.finalize_steps or self._work:
                    time_closing, time_final = budget.closing_state(owner, self._work)
            closing = time_closing or bool(self.spec.finalize_steps and left <= self.spec.finalize_steps)
            state.final_only = time_final or bool(self.spec.finalize_steps and left <= 1)
            if state.final_only:
                left = 1
            state.calls_left = left
            if state.final_only:
                if time_final:
                    state.final_only_reason = 'deadline' if self._work else 'goal_deadline'
                else:
                    state.final_only_reason = 'max_steps' if local_last else 'goal_budget'
            use_finish = self.spec.completion == 'finish' and not state.pm_consultation
            blocked = set()
            if state.pm_consultation:
                blocked.add(FINISH)
            if closing or budget and budget.phase == 'recovery':
                blocked.update(CLOSING_BLOCKED_TOOLS)
            elif budget and not budget.can_web(state.agent_id):
                blocked.update(WEB_TOOLS)
            for tool_name, tool in self._internal.items():
                if tool.available and not tool.available(state.agent_id, state.task_id):
                    blocked.add(tool_name)
            state.review_wrap = bool(self._review and self._review.wrapping_up())
            if state.final_only:
                schemas = [FINISH_SCHEMA] if use_finish else []
            elif state.review_wrap:
                schemas = [RECORD_FINDING, FINISH_SCHEMA]
            else:
                schemas = [s for s in self._schemas if _tool_name(s) not in blocked]
            control = ''
            if self._review:
                control = self._review.control(wrap=state.review_wrap and not state.final_only)
                if budget:
                    control += f' Shared calls available including this call: {left}.'
                if state.final_only:
                    control += ' FINAL CALL ONLY: call finish now.'
            elif self.spec.finalize_steps or budget:
                if state.final_only:
                    phase_msg = ('FINAL CALL ONLY: call finish now '
                                 'with saved paths, checks run, open issues and any review findings.'
                                 if use_finish else
                                 'FINAL RESPONSE ONLY. State actual artifacts, checks and limitations.')
                elif closing and self._work:
                    phase_msg = 'CLOSING: save your work now, stop polishing and ' + (
                        'call finish alone.' if use_finish else 'report your results.')
                elif closing:
                    phase_msg = ('CLOSING: merge existing work, save required artifacts, perform one focused '
                                 'check, then call finish alone.'
                                 if use_finish else
                                 'CLOSING: merge existing work, save required artifacts, perform one focused check and deliver.')
                else:
                    phase_msg = 'Save usable work early. Stop polishing once the brief is met.'
                control = ('Execution control: ' + json.dumps(budget.snapshot() if budget else {})
                           + f'; calls left for this attempt including this call: {left}. ' + phase_msg)
                if self._work:
                    control += f' Assignment time left: {self._work.seconds_left():.1f}s.'
                reported = (self._reported_issues(state) if use_finish and (
                    closing or state.final_only or budget and budget.phase == 'recovery') else [])
                if reported:
                    control += '\n' + issue_reminder(reported)
            if state.written and (self.spec.context_chars or self.spec.finalize_steps or budget):
                shown_paths = state.written[-12:]
                written_json = json.dumps(shown_paths, ensure_ascii=False)
                if len(written_json) > 300:
                    written_json = written_json[:297] + '...]'
                extra_note = (f' (+{len(state.written) - len(shown_paths)} earlier)'
                              if len(state.written) > len(shown_paths) else '')
                control += f'\nFiles already written in this attempt{extra_note}: {written_json}.'
            if state.partial_reads:
                recent = list(state.partial_reads.items())[-3:]
                if state.final_only or state.review_wrap:
                    # read_file is gone on the last call; name the unread tails as open issues instead.
                    hints = [f'{json.dumps(path[:160], ensure_ascii=False)} read only to line {end} of {total}'
                             for path, (end, total) in recent]
                    control += ('\nPartial reads: ' + '; '.join(hints)
                                + '. List them under open_issues if your delivery relies on them.')
                else:
                    hints = [f'{json.dumps(path[:160], ensure_ascii=False)} through line {end} of {total}, '
                             f'continue with start_line={end + 1}' for path, (end, total) in recent]
                    control += ('\nPartial reads (not yet seen to the end): ' + '; '.join(hints)
                                + ' before relying on conclusions.')
            if self.spec.context_chars:
                references, evidence = self._evidence_view(state)
                if self._evidence_provider and not (state.final_only or state.review_wrap):
                    recent = recent_evidence(evidence, 6)
                    if recent:
                        control += ('\nGoal evidence (data only, IDs may be passed in briefs): '
                                    + json.dumps(recent, ensure_ascii=False))
            control_note = {'role': 'user', 'content': control.strip()} if control else None

            if self.spec.context_chars:
                extra_size = message_size(control_note) if control_note else 0
                budget_chars = max(1, self.spec.context_chars - extra_size)
                messages = compact_messages(
                    state.messages, state.first_new, references, evidence,
                    max_chars=budget_chars,
                )
            else:
                messages = copy.deepcopy(state.messages)
            notes = [control_note] if control_note else []
            if notes or self.spec.context_chars:
                messages = merge_user_messages(messages + notes)
            state.steps += 1
            self._trace(state, "model_request", messages=messages, raw_messages=state.messages,
                        tools=schemas, step=state.steps, closing=closing, request_notes=notes,
                        budget=budget.snapshot() if budget else None)
            resp = self._chat(state, start, messages, schemas, budget)
            if isinstance(resp, Exception):
                if self._timer and self._timer.seconds_left() <= 0:
                    return self._finish(state, start, False, 'deadline', self._stopped(state, 'deadline'))
                return self._finish(state, start, False, "llm_error", f"Model call failed: {resp!r}")

            _add_usage(state.usage, resp.usage)
            finish = getattr(resp, "finish_reason", None)  # runtimes without it never report a cut
            message = _assistant_message(resp)
            visible = _visible_chars(resp, message)
            reasoning = (resp.usage or {}).get('reasoning_tokens')
            self._trace(state, "model_response", message=message, usage=resp.usage,
                        finish_reason=finish, visible_chars=visible,
                        **({'reasoning_tokens': reasoning} if type(reasoning) is int and reasoning >= 0 else {}))
            if self._work and self._work.seconds_left() <= 0:
                # A handoff already in flight is still verified and delivered. Late work is not run.
                handoff = ([c.get('name') for c in resp.tool_calls or []] == [FINISH] if use_finish
                           else not resp.tool_calls and (resp.content or '').strip() and finish != 'length')
                if not handoff:
                    return self._finish(state, start, False, 'deadline', self._stopped(state, 'deadline'))
            if not resp.tool_calls and (not (resp.content or '').strip() or finish == "length"):
                # An empty or cut-off reply is not an answer.
                if use_finish and state.final_only:
                    return self._finish_program_handoff(state, start, state.final_only_reason)
                if state.messages[-1].get("content") == CUT_OFF_NOTICE:
                    return self._finish(state, start, False, "llm_error",
                                        state.last_text or "The model's replies were empty or cut off.")
                state.messages.append({"role": "user", "content": CUT_OFF_NOTICE})
                continue
            state.messages.append(message)
            if resp.content:
                state.last_text = resp.content
            if not resp.tool_calls:
                # A conversational question never reaches the human handler. Give
                # the goal owner one chance to route it, within the normal budget.
                question_redirect = (
                    owner and self.spec.allow_ask_human and left > 2
                    and not state.redirected_question and not state.written
                    and _needs_human_redirect(resp.content, state.outcomes)
                )
                if not use_finish:
                    if question_redirect:
                        state.redirected_question = True
                        state.messages.append({'role': 'user', 'content': (
                            'Execution control: a prose question cannot pause this run. If input is needed, '
                            'use ask_human now. Otherwise finish the requested work. Never assume approval. '
                            'If already done, return the actual handoff and limitations.')})
                        continue
                    return self._finish(state, start, True, "final_answer", resp.content)
                if state.final_only:
                    return self._finish_program_handoff(state, start, state.final_only_reason)
                if not state.text_nudged:
                    state.text_nudged = True
                    if question_redirect:
                        state.redirected_question = True
                        state.messages.append({'role': 'user', 'content': (
                            'Execution control: a prose question cannot pause this run. If input is needed, '
                            'use ask_human now. Otherwise finish the requested work. Never assume approval. '
                            'If already done, call finish(...) with the actual handoff and limitations.')})
                    else:
                        state.messages.append({'role': 'user', 'content': (
                            'Execution control: To deliver, call finish(...). To ask the human, call '
                            'ask_human. Otherwise continue with tools.')})
                    continue
                done = self._verify_and_complete(
                    state, start,
                    {'summary': resp.content, 'artifacts': [], 'checks': [], 'open_issues': []},
                    source='text_fallback', left=left,
                )
                if done is not None:
                    return done
                continue
            state.text_nudged = False
            batch_size = len(resp.tool_calls)
            state.queued = [dict(call, cut_off=finish == 'length', batch_size=batch_size, visible_chars=visible)
                            for call in resp.tool_calls]

    def _record(self, state: RunState, call_id: str, name: str, args, result: ToolResult) -> None:
        state.messages.append(_tool_message(call_id, result))
        msg_idx = len(state.messages) - 1
        if name == 'read_evidence':
            if result.ok and isinstance(args, dict) and isinstance(args.get('id'), str):
                state.references[msg_idx] = (args['id'], args.get('offset', 0))
        elif self.spec.context_chars:
            item = {'name': name, 'ok': result.ok, 'text': state.messages[-1]['content'],
                    'detail': _evidence_detail(name, args)}
            if name in {'write_file', 'update_file'}:
                item['edit_path'] = edit_path(args)
            eid = self._evidence(state).add(item)
            if eid:
                state.references[msg_idx] = eid
        if result.ok and isinstance(args, dict):
            if name in {'git_merge', 'git_sync'}:
                state.partial_reads.clear()
            elif isinstance(args.get('path'), str):
                path = _norm_path(args['path'])
                # Same file whether named /workspace/a, ./a or a.
                key = _workspace_path(args['path']) or path
                if name == 'read_file':
                    _record_page(state, key, args.get('start_line', 1), result.output)
                elif name in {'write_file', 'update_file', 'delete_file'}:
                    state.partial_reads.pop(key, None)
                    if name != 'delete_file' and path not in state.written:
                        state.written.append(path)
        self._trace(state, "tool_result", name=name, args=args, ok=result.ok,
                    error_type=result.error_type, message=state.messages[-1],
                    evidence_id=state.references.get(msg_idx) if name != 'read_evidence' else None)
        outcome = ToolOutcome(
            name,
            args if isinstance(args, dict) else {},
            result.ok,
            result.error_type,
            result.output[:1000],
        )
        state.outcomes.append(outcome)
        if self._review:
            # A tool blocked during wrap-up didn't run and cannot count as a failed test.
            if name not in self._all_tools or result.error_type in {'closing', 'deadline', 'goal_deadline'}:
                return
            self._review.observe(outcome)
        state.progress.observe(outcome)

    def _reject_invalid_finish(self, state: RunState, call_id: str, args, err: str, start: float) -> RunResult | None:
        self._record(state, call_id, FINISH, args, _error("invalid_args", err))
        last_try = state.final_only or state.finish_rejections >= 2 or not self._can_call_again(state, start)
        if self._review and last_try and isinstance(args, dict):
            # Even a malformed summary can accompany a usable last list. No retry is possible.
            findings = args.get('review_findings')
            if isinstance(findings, list):
                self._review.merge([f for f in findings if isinstance(f, str) and f.strip()])
        if state.final_only:
            return None  # caller drains batch then returns _finish_program_handoff
        state.finish_rejections += 1
        state.last_finish_reject_err = err
        return None  # caller drains any sibling calls before checking finish_rejections >= 3

    def _handle_finish_call(self, state: RunState, call: dict, start: float) -> RunResult | None:
        call_id, args = call.get("id", ""), call.get("args")
        if call.get("batch_size", 1) > 1:
            return self._reject_invalid_finish(
                state, call_id, args, "Call `finish` alone after your other tool calls complete.", start
            )
        if not isinstance(args, dict):
            cause = ('Arguments cut off at the token limit (finish_reason=length)'
                     if call.get('cut_off') else 'Invalid JSON')
            return self._reject_invalid_finish(
                state, call_id, args, f"{cause} for `finish`. Call `finish` with a valid JSON object.", start
            )
        parsed, err = parse_finish_args(args)
        if err is not None:
            return self._reject_invalid_finish(state, call_id, args, err, start)
        return self._verify_and_complete(state, start, parsed, source="finish_tool", call_id=call_id, raw_args=args)

    def _verify_and_complete(
        self,
        state: RunState,
        start: float,
        parsed: dict,
        *,
        source: Literal["finish_tool", "text_fallback"],
        call_id: str | None = None,
        raw_args: dict | None = None,
        left: int = 2,
    ) -> RunResult | None:
        vctx = self._verification_provider(state.task_id) if self._verification_provider else {}
        before = vctx.get("before_digest", state.before_digest)
        prior = vctx.get("prior_progress", [])
        effective = TaskProgress.combine([*prior, state.progress]) if prior else state.progress
        unmerged = [b for b in vctx.get("unmerged_branches", []) if b not in effective.merged_branches]
        late_review = self._review and self._review.seconds_left() <= 0
        if self._review:
            parsed['review_findings'] = self._review.merge(parsed.get('review_findings', []))
            budget = self._budget_provider(state.task_id) if self._budget_provider else None
            if late_review and (source != 'finish_tool' or budget and budget.seconds_left() <= 0):
                if source == 'finish_tool':
                    self._record(state, call_id or '', FINISH, raw_args,
                                 _error('deadline', 'Review expired. Findings retained.'))
                return self._finish(state, start, False, 'deadline', '',
                                    verification={'open_issues': parsed['open_issues']})
        report = verify_finish(
            runtime=self._rt,
            agent_id=state.agent_id,
            progress=effective,
            summary=parsed["summary"],
            artifacts=parsed["artifacts"],
            checks=parsed["checks"],
            open_issues=parsed["open_issues"],
            review_findings=parsed.get("review_findings", []),
            before_digest=before,
            unmerged_branches=unmerged,
            source=source,
            reported_issues=vctx.get("reported_issues", []),
            resolved_issues=parsed.get("resolved_issues", []),
        )
        # A rejection only helps if another model call can follow; otherwise deliver as unverified.
        can_retry = (state.finish_rejections < 2 and not state.final_only and self._can_call_again(state, start)
                     and (source == "finish_tool" or not state.text_fallback_rejected and left > 1))
        if report.unaccounted_issues and not can_retry:
            # No further attempt: deliver, but never drop a teammate's reported problem silently.
            carried = carry_unaccounted_issues(report)
            parsed = {**parsed, "summary": parsed["summary"] + "\n\nIssues teammates reported that were not "
                      "addressed before delivery:\n" + "\n".join(f"- {line}" for line in carried)}
        data = report.to_dict()
        if report.hard_fails:
            if source == "finish_tool" and can_retry:
                state.finish_rejections += 1
                self._trace(state, "finish_verification", accepted=False, unverified=False, report=data)
                self._record(state, call_id or "", FINISH, raw_args,
                             _error("verification_failed", format_rejection(report)))
                return None
            if source == "text_fallback" and can_retry:
                state.text_fallback_rejected = True
                state.finish_rejections += 1
                self._trace(state, "finish_verification", accepted=False, unverified=False, report=data)
                state.messages.append({
                    "role": "user",
                    "content": "Execution control: " + format_rejection(report)
                               + "\nFix these issues and call finish(...), or report unresolved gaps in open_issues.",
                })
                return None
            self._trace(state, "finish_verification", accepted=True, unverified=True, report=data)
            if source == "finish_tool":
                self._record(state, call_id or "", FINISH, raw_args,
                             ToolResult(True, "Finish recorded as unverified.", None, 0))
                state.messages.append({"role": "assistant", "content": parsed["summary"]})
            state.progress.verification_note = report.fact_summary()
            if state.final_only:
                return self._finish_program_handoff(state, start, "unverified_finish", verification=data)
            return self._finish(state, start, False, "unverified_finish", parsed["summary"], verification=data)

        if late_review:
            parsed['summary'] += '\nReview ran over its time limit while the final reply was in flight.'
        self._trace(state, "finish_verification", accepted=True, unverified=False, report=data)
        if source == "finish_tool":
            self._record(state, call_id or "", FINISH, raw_args,
                         ToolResult(True, "Delivery verified.", None, 0))
            state.messages.append({"role": "assistant", "content": parsed["summary"]})
        state.progress.verification_note = report.fact_summary()
        return self._finish(state, start, True, "final_answer", parsed["summary"], verification=data)

    def _can_call_again(self, state: RunState, start: float) -> bool:
        """Whether the loop can make another model call after this one: steps, shared calls, time."""
        if state.calls_left <= 1 or self._past_deadline(state, start):
            return False
        budget = self._budget_provider(state.task_id) if self._budget_provider else None
        return not (budget and budget.seconds_left() <= 0)

    def _reported_issues(self, state: RunState) -> list[dict]:
        if not self._verification_provider:
            return []
        return self._verification_provider(state.task_id).get("reported_issues", [])

    def _finish_program_handoff(
        self, state: RunState, start: float, reason: StopReason, *, verification: dict | None = None
    ) -> RunResult:
        partial = self._finish(state, start, False, reason, self._stopped(state, reason), verification=verification)
        if not self._review and hasattr(self._rt, "create_sandbox"):
            observed = delivery_inventory(self._rt, [state.agent_id], state.agent_id)
            delivery, summary = delivery_handoff(state.task_id, partial, observed)
            partial = replace(partial, output=summary, delivery=delivery)
        return partial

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
        verification: dict | None = None,
    ) -> RunResult:
        state.active_ms += int((self._clock() - start) * 1000)
        if self._review and not ok and not suspension:
            output = self._review.interrupted(reason, state.partial_reads)
            verification = {**(verification or {}), 'status': 'unverified',
                            'review_findings': list(self._review.findings)}
        outstanding = [] if suspension else outstanding_issues(self._reported_issues(state), verification)
        self._trace(state, "agent_pause" if suspension else "agent_finish", ok=ok,
                    stop_reason=reason, output=output, active_ms=state.active_ms,
                    usage=state.usage, new_messages=state.messages[state.first_new:],
                    verification=verification,
                    **({'outstanding_issues': [item['id'] for item in outstanding]} if outstanding else {}))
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
            progress=copy.deepcopy(state.progress),
            verification=verification,
            tool_checks=[{'tool': item.name, 'ok': item.ok, 'error_type': item.error_type,
                          'output': item.output_excerpt, 'attempt_id': state.attempt_id}
                         for item in state.outcomes if item.name in {'run_tests', 'run_python'}],
            outstanding_issues=outstanding,
        )

    def _chat(self, state: RunState, start: float, messages, schemas, budget):
        """Ask the model, waiting out passing failures. Returns the reply or the last error.

        A retry resends the same request: nothing ran in between, so it neither repeats a tool
        nor counts as another step or another call against the goal budget.
        """
        for retry in range(self.spec.model_retries + 1):
            if self._timer and self._timer.seconds_left() <= 0:
                return TimeoutError('Assignment expired')
            try:
                return self._rt.chat(
                    messages,
                    schemas or None,
                    agent_id=state.agent_id,
                    task_id=state.task_id,
                    temperature=self.spec.temperature,
                )
            except Exception as exc:
                log.warning("chat failed for %s/%s: %r", state.agent_id, state.task_id, exc)
                wait = self.spec.model_retry_wait_s * 2 ** retry
                time_left = [budget.seconds_left()] if budget else []
                if self._timer:
                    time_left.append(self._timer.seconds_left())
                if self.spec.deadline_s is not None:
                    elapsed = state.active_ms / 1000 + self._clock() - start
                    time_left.append(self.spec.deadline_s - elapsed)
                if (not getattr(exc, 'transient', False) or retry == self.spec.model_retries
                        or any(wait >= left for left in time_left)):
                    return exc
                self._trace(state, "model_retry", error=repr(exc)[:300], retry=retry + 1, wait_s=wait)
                self._sleep(wait)

    def _step_limit(self, state):
        if self._review:
            return math.inf  # only the shared call budget and clocks apply
        return state.step_limit if state.step_limit is not None else self.spec.max_steps

    def _past_deadline(self, state: RunState, start: float) -> bool:
        if self._timer and self._timer.seconds_left() <= 0:
            return True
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
        if state.review_wrap and name != 'record_finding':
            return _error('closing', 'Only record_finding and finish are available.')
        if not isinstance(args, dict):  # B hands back invalid JSON as raw text; cut-offs may also yield non-objects
            if call.get('cut_off') or (isinstance(args, str) and self.spec.context_chars and len(args) > 4000
                                       and name in {'write_file', 'update_file', 'run_python'}):
                cause = ('Arguments cut off at the token limit (finish_reason=length)'
                         if call.get('cut_off') else 'Invalid JSON')
                size_note = f' ({len(args)} characters)' if isinstance(args, str) else ''
                advice = (WRITE_IN_PARTS if name in {'write_file', 'update_file', 'run_python'}
                          else 'Retry with a smaller complete JSON object.')
                if call.get('cut_off') and call.get('visible_chars', 500) < 500 and name in {'write_file', 'update_file'}:
                    advice = 'Skip long deliberation and write the first part of the file immediately. ' + advice
                return _error('invalid_args', f'{cause} for {name}{size_note}. Nothing ran. ' + advice)
            if isinstance(args, str):
                return _error("invalid_args",
                              f"The arguments for `{name}` were not valid JSON, so it did not run: "
                              f"{args[:300]!r}. Send the call again with a JSON object. If a long "
                              "argument was cut off, write the file in smaller parts.")
            return _error("invalid_args", f"Arguments for `{name}` must be a JSON object.")

        # Some providers still emit tools omitted from the current schema.
        if name == 'read_evidence' and self.spec.context_chars:
            eid, offset = args.get('id'), args.get('offset', 0)
            if not isinstance(eid, str) or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                return _error('invalid_args', 'read_evidence needs a string id and nonnegative integer offset.')
            entries = self._evidence(state).snapshot()
            item = entries.get(eid)
            if not item:
                return _error('invalid_args', 'Unknown evidence ID for this goal. Recent valid IDs: '
                              + json.dumps(recent_evidence(entries, include_errors=True), ensure_ascii=False))
            size = min(12000, max(1, self.spec.context_chars // 2))
            end = offset + size
            page = item['text'][offset:end]
            if end < len(item['text']):
                page += f'\n[More: read_evidence id={eid} offset={end}]'
            return ToolResult(True, page, None, 0)
        budget = self._budget_provider(task_id) if self._budget_provider else None
        if budget and budget.seconds_left() <= 0 and not (self._review and name == 'record_finding'):
            return _error('goal_deadline', 'Goal time expired; this tool call was not executed.')
        owner = bool(budget and '.' not in task_id and state.agent_id == budget.owner)
        limit = self._step_limit(state)
        left = limit - state.steps + 1
        if budget:
            left = min(left, budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls))
        closing = ((self.spec.finalize_steps or self._work) and
                   (left <= self.spec.finalize_steps or budget and budget.closing_state(owner, self._work)[0]))
        if (closing or budget and budget.phase == 'recovery') and name in CLOSING_BLOCKED_TOOLS:
            return _error('closing', 'Closing phase: integrate saved work and deliver; this call was not executed.')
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
        budget = self._budget_provider(task_id) if name in WEB_TOOLS and self._budget_provider else None
        if budget and not budget.take_web(self.spec.agent_id):
            return _error('research_budget', 'Research limit reached. Use existing evidence; write required outputs with explicit uncertainties.')
        timeout = self.spec.tool_timeout_s
        if self._timer:
            timeout = min(timeout, max(1, int(self._timer.seconds_left())))
        try:
            result = self._rt.execute_tool(
                self.spec.agent_id, task_id, name, args,
                timeout_s=timeout, approved=approved,
            )
            if budget and (result.error_type == 'needs_approval' or result.output.startswith(WEB_CACHE_HEADERS)):
                budget.refund_web(self.spec.agent_id)
            return result
        except Exception as exc:  # contract says execute_tool never raises; guard anyway
            log.exception("execute_tool raised for %s", name)
            return _error("internal_error", f"Runtime raised while running `{name}`: {exc!r}")

    def _run_internal(self, state: RunState, name: str, args: dict) -> ToolResult:
        tool = self._internal[name]
        began = self._clock()
        context = ToolContext(self.spec.agent_id, state.task_id, list(state.messages), window=self._work)
        try:
            return tool.handler(context, args)
        except Exception as exc:
            log.exception("internal tool %s failed", name)
            return _error("internal_error", f"Orchestrator tool `{name}` failed: {exc!r}")
        finally:
            if context.consultations:
                state.progress = TaskProgress.combine([state.progress, *context.consultations])
            if context.delegated_work:
                state.progress.had_delegate_or_merge = True
            for branch in context.merged_by_children:
                if branch in state.progress.pending_merges:
                    state.progress.pending_merges.remove(branch)
            for branch in context.saved_branches:
                if branch not in context.merged_by_children and branch not in state.progress.pending_merges:
                    state.progress.pending_merges.append(branch)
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
        if self.spec.completion == 'finish' and FINISH in self._internal:
            raise ValueError(f"`{FINISH}` is reserved for the agent loop")

        b_schemas = self._rt.list_tools()
        b_names = {_tool_name(s) for s in b_schemas}
        if self.spec.tools is not None:
            unknown = set(self.spec.tools) - b_names
            if unknown:
                raise ValueError(f"{self.spec.agent_id}: runtime has no tools {sorted(unknown)}")
            b_schemas = [s for s in b_schemas if _tool_name(s) in self.spec.tools]
            b_names = set(self.spec.tools)

        local_names = set(self._internal) | {ASK_HUMAN}
        if self.spec.completion == 'finish':
            local_names.add(FINISH)
        clash = b_names & local_names
        if clash:
            raise ValueError(f"orchestrator tools clash with runtime tools: {sorted(clash)}")

        schemas = b_schemas + [t.schema for t in self._internal.values()]
        all_names = b_names | set(self._internal)
        if self.spec.allow_ask_human:
            schemas.append(ASK_HUMAN_SCHEMA)
            all_names.add(ASK_HUMAN)
        if self.spec.completion == 'finish':
            schemas.append(FINISH_SCHEMA)
            all_names.add(FINISH)
        if self.spec.context_chars:
            schemas.append({'type': 'function', 'function': {'name': 'read_evidence',
                'description': 'Read retained tool evidence by ID (e1, e2, ...) within this goal, '
                               'including teammate results. Up to 12000 characters per page.',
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
        if self._review:
            return {"role": "system", "content": content}
        if self.spec.context_chars:
            content += CONTEXT_GUIDANCE
        if self.spec.completion == 'finish':
            content += (
                "\nCall finish alone after all edits and checks. List only real workspace paths and "
                "checks actually run. Put your own gaps and failing checks in open_issues and defects "
                "in reviewed work in review_findings."
            )
            if 'delegate' in self._internal:
                content += (" If teammates reported issues (R1, R2, ...), start an entry of "
                            "resolved_issues or open_issues with each ID.")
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


def _visible_chars(resp: LLMResponse, message: dict) -> int:
    # Runtime exposes the original JSON. Scripted clients may only supply parsed args.
    raw = (getattr(resp, 'message', None) or {}).get('tool_calls')
    size = len(resp.content or '')
    if raw:
        return size + sum(len(c['function']['arguments']) for c in raw)
    for call, saved in zip(resp.tool_calls or [], message.get('tool_calls', [])):
        args = call.get('args')
        size += len(args if isinstance(args, str) else saved['function']['arguments'])
    return size


def _tool_message(call_id: str, result: ToolResult) -> dict:
    text = result.output if result.ok else f"[{result.error_type}] {result.output}"
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def _error(kind: str, message: str) -> ToolResult:
    return ToolResult(ok=False, output=message, error_type=kind, duration_ms=0)


def _add_usage(total: dict, usage: dict | None) -> None:
    for key in ('cached_tokens', 'reasoning_tokens'):
        value = (usage or {}).get(key)
        if type(value) is int and value >= 0:
            total.setdefault(key, 0)
    for key in total:
        val = (usage or {}).get(key)
        total[key] += val if type(val) is int and val >= 0 else 0
