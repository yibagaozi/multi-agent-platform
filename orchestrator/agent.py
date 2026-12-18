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
import posixpath
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Literal

from .contracts import LLMResponse, RuntimeAPI, ToolResult
from .tracing import TraceCallback, emit
from .context import compact_messages, handoff_chars, merge_user_messages, message_size
from .progress import TaskProgress
from .evidence import EvidenceData, EvidenceStore, recent_evidence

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
WEB_TOOLS = frozenset({'web_search', 'web_fetch'})
WEB_CACHE_HEADERS = ('[source-status: available; cache-hit]', '[source-status: available; shared-cache-hit]',
                     '[unavailable; cache-hit]', '[unavailable; shared-cache-hit]')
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

STALLED_NOTICE = (
    "Execution control: repeated page scan detected. Read only unseen ranges. Delegate now if "
    "appropriate and available, otherwise apply the requested change using a small "
    "script or a targeted edit. For analysis, summarize evidence already collected."
)

READ_TOOLS = frozenset({"read_file", "read_evidence"})
WRITE_IN_PARTS = (
    'Write large files in parts. If update_file is unavailable, delegate or produce a smaller complete file. '
    'Otherwise write a minimal skeleton for a new file. Preserve existing work. '
    'Use update_file on ONE short unique anchor per section (under 2000 characters). '
    'Replace NEXT_1 with the section plus NEXT_2, advance the marker each time, remove the final '
    'marker and verify. Inspect the current file before retrying a failed edit.'
)
CONTEXT_GUIDANCE = (
    '\nLarge files do not fit in chat. Avoid paging through whole files. Use run_python '
    'when available to locate relevant definitions and print short snippets, then patch '
    'in place and verify. When leading a team, delegate implementation early, before '
    'reading the implementation yourself. Preserve unrelated work. For extensions, '
    'use update_file with short unique anchors or run_python to patch one section '
    'at a time. Do not rewrite a whole large file in one tool call. ' + WRITE_IN_PARTS + ' '
    'Route clarification questions through ask_human or ask_pm when available. '
    'A final reply ends the task. Only send it after delivery or to report a blocker.'
)
WORKSPACE_MUTATORS = frozenset({
    "write_file", "update_file", "run_python", "run_tests", "git_merge", "git_sync", "delete_file"
})
READ_HISTORY_RESETS = WORKSPACE_MUTATORS - {"run_python"}
SCAN_NEUTRAL = frozenset({"list_dir", ASK_HUMAN})
WRITE_RESET_TOOLS = frozenset({
    "run_python", "run_tests", "delegate", "ask_pm", "git_merge", "git_publish"
})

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
    context_mode: Literal['excerpt', 'lazy'] = 'excerpt'

    def __post_init__(self):
        if self.context_mode not in ('excerpt', 'lazy'):
            raise ValueError('Invalid execution control: context_mode')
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
    # Only this actor's own side runs, completed while this call was blocked.
    consultations: list[TaskProgress] = field(default_factory=list)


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
    output_fingerprint: str = ""
    output_excerpt: str = ""
    turn: int = 0
    msg_index: int = -1
    seen_full: bool = True
    output_len: int = 0
    retried_truncated: bool = False

    @property
    def repeat_eligible(self) -> bool:
        return self.seen_full or self.retried_truncated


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
    final_only: bool = False
    redirected_question: bool = False
    step_limit: int | None = None
    write_counts: dict[str, int] = field(default_factory=dict)
    nudged_intent: bool = False
    stall_notices: int = 0
    pm_consultation: bool = False
    progress: TaskProgress = field(default_factory=TaskProgress)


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
    forced_final: bool = False
    progress: TaskProgress | None = None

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


def _evidence_detail(name: str, args: object) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "url", "query", "branch"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())[:40]
    return ""


def _group_turns(outcomes: list[ToolOutcome]) -> list[list[ToolOutcome]]:
    turns: list[list[ToolOutcome]] = []
    last_key: int | None = None
    for idx, item in enumerate(outcomes):
        key = item.turn if item.turn > 0 else -(idx + 1)
        if turns and key == last_key:
            turns[-1].append(item)
        else:
            turns.append([item])
            last_key = key
    return turns


def repeated_error(outcomes: list[ToolOutcome], limit: int) -> str | None:
    """Return the fingerprint if the last `limit` tool calls are the same failure, else None.

    "In a row" is what separates being stuck from debugging: a model that edits a file
    between two failing test runs breaks the streak; one that just re-runs does not.
    Read/write `no_progress` rejections are counted per stalled turn rather than per call
    within a parallel batch. A limit below 1 disables the check.
    """
    if limit < 1 or not outcomes:
        return None
    turns = _group_turns(outcomes)
    last_turn_idx = len(turns) - 1

    # Read no_progress: count stalled turns (at most +1 per turn). Only genuine progress
    # resets the counter. A script alone doesn't prove the page changed. The
    # next read is allowed through and its fingerprint decides that.
    seen_pages: set[tuple[tuple[str, str, str], str]] = set()
    read_stalled = 0
    write_stalled = 0
    for idx, batch in enumerate(turns):
        is_current = idx == last_turn_idx
        read_progress = False
        write_progress = False
        has_read_reject = False
        has_write_reject = False
        for item in batch:
            if item.error_type == "no_progress" and item.name in READ_TOOLS:
                has_read_reject = True
                continue
            if item.error_type == "no_progress" and item.name == "write_file":
                has_write_reject = True
                continue
            if not item.ok:
                continue
            if item.name == "list_dir":
                continue
            if item.name in READ_TOOLS:
                if item.output_len > 0 or not item.output_fingerprint:
                    key = (read_range(item.name, item.args), item.output_fingerprint)
                    if is_current or item.repeat_eligible:
                        if key not in seen_pages:
                            read_progress = True
                        if item.repeat_eligible:
                            seen_pages.add(key)
            else:
                if item.name not in {ASK_HUMAN, 'run_python'}:
                    read_progress = True
                write_progress = True
                if item.name in READ_HISTORY_RESETS:
                    seen_pages.clear()
        if read_progress:
            read_stalled = 0
        elif has_read_reject:
            read_stalled += 1
        if write_progress:
            write_stalled = 0
        elif has_write_reject:
            write_stalled += 1

    if read_stalled >= limit:
        return "read:no_progress"
    if write_stalled >= limit:
        return "write:no_progress"

    if len(outcomes) < limit:
        return None
    tail_outcomes = outcomes[-limit:]
    if any(o.error_type == "no_progress" and o.name in (READ_TOOLS | {"write_file"}) for o in tail_outcomes):
        return None
    tail = {error_fingerprint(o) for o in tail_outcomes}
    if len(tail) == 1 and None not in tail:
        return tail.pop()
    return None


def repeated_success(outcomes: list[ToolOutcome], limit: int) -> tuple[str, str] | None:
    """Ignore suppressed calls and unshown truncated reads; a different action/result permits verification again."""
    actual = [item for item in outcomes
              if item.error_type != "no_progress" and (item.seen_full or item.name not in READ_TOOLS)]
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
        line = args.get('start_line')
        if line is None or (type(line) is int and line < 1):
            line = 1
        return name, _norm_path(args.get('path')), str(line)
    return name, str(args.get('id')), str(args.get('offset', 0))


def _scan_neutral(item: ToolOutcome) -> bool:
    return item.name in SCAN_NEUTRAL or item.error_type in {'no_progress', 'research_budget', 'invalid_args'}


def _retried_truncated(outcomes: list[ToolOutcome], current: ToolOutcome) -> bool:
    """A crowded batch can truncate a page that was previously shown intact."""
    target = read_range(current.name, current.args)
    for prior in reversed(outcomes):
        if prior.ok and prior.name in READ_HISTORY_RESETS:
            break
        if (prior.turn < current.turn and prior.ok and prior.name == current.name
                and prior.output_fingerprint == current.output_fingerprint
                and read_range(prior.name, prior.args) == target):
            return True
    return False


def repeated_reads(outcomes: list[ToolOutcome], limit: int) -> bool:
    """Catch a second pass over identical seen pages, including alternating A/B/A/B."""
    if limit < 1:
        return False
    reads = []
    for item in reversed(outcomes):
        if _scan_neutral(item) or item.name == 'run_python':
            continue
        if item.name not in READ_TOOLS or not item.ok:
            break
        if not item.repeat_eligible:
            continue
        reads.append(item)
    seen = set()
    repeats = total_repeats = 0
    for item in reversed(reads):
        # The first prioritized retry can establish a baseline even if still
        # abbreviated. Only another eligible copy counts against that baseline.
        pair = (read_range(item.name, item.args), item.output_fingerprint)
        if pair in seen:
            repeats += 1
            total_repeats += 1
        elif item.output_len > 0:
            repeats = 0
        seen.add(pair)
    return repeats >= limit or total_repeats >= 2 * limit


_ACTION_INTENT = re.compile(
    r"^(?:(?:let me|(?:(?:next|now),?\s+)?i(?:['’]ll| will))\s+"
    r"(?:(?:now|first)\s+)?(?:start by\s+)?"
    r"(?:read(?:ing)?|check(?:ing)?(?!\s+again\b)|inspect(?:ing)?|look(?:ing)?|open(?:ing)?|"
    r"revis(?:e|ing)|edit(?:ing)?|updat(?:e|ing)|fix(?:ing)?|writ(?:e|ing)|creat(?:e|ing)|"
    r"implement(?:ing)?|run(?:ning)?|test(?:ing)?|delegat(?:e|ing)|merg(?:e|ing)|verif(?:y|ying))\b"
    r"|(?:接下来[，,]?我会|我接下来会|我会?先|让我先?)(?:读取?|查看|检查|修改|编写|实现|运行|测试)(?!了|过))",
    re.I,
)


def _is_intent_only(text: str) -> bool:
    """Only a pending action in the closing sentence invalidates a handoff."""
    tail = re.split(r'(?<=[.!?])\s+|(?<=[。！？])|\n+', text.strip().rstrip('*。！？'))[-1]
    tail = tail.lstrip('>*- \t')
    action = _ACTION_INTENT.match(tail)
    if not action or re.match(r'\s*[:：]\s*\S', tail[action.end():]):
        return False
    return not re.search(
        r"\b(?:if (?:you|needed|necessary|requested|desired)|unless|notify|happy to|glad to"
        r"|once|when|after|later|in a follow-up)\b|如果|如需|若需|待|等", tail, re.I)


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
        on_trace: TraceCallback | None = None,
        budget_provider=None,
        evidence_provider: Callable[[str], EvidenceStore] | None = None,
    ) -> None:
        self.spec = spec
        self._rt = runtime
        self._internal = {_tool_name(t.schema): t for t in internal_tools or []}
        self._memory = memory
        self._clock = clock
        self._on_trace = on_trace
        self._budget_provider = budget_provider
        self._evidence_provider = evidence_provider
        self._b_tools, self._all_tools, self._schemas = self._build_toolset()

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
        state = RunState(self.spec.agent_id, task_id, messages, first_new=len(messages),
                         step_limit=max_steps, pm_consultation=pm_consultation)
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
        state.write_counts.clear()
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
                    if fingerprint == 'read:no_progress':
                        output = f'Stopped: {n} repeated page requests made no progress.'
                    elif fingerprint == 'write:no_progress':
                        output = f'Stopped: {n} repeated full-file rewrites made no progress.'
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
            local_last = left == 1
            if budget:
                shared_left = budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls)
                local_last = local_last and shared_left > 1
                left = min(left, shared_left)
            closing = bool(self.spec.finalize_steps and left <= self.spec.finalize_steps)
            state.final_only = bool(self.spec.finalize_steps and left <= 1)
            blocked = set()
            if closing or budget and budget.phase == 'recovery':
                blocked.update(CLOSING_BLOCKED_TOOLS)
            elif budget and not budget.can_web(state.agent_id):
                blocked.update(WEB_TOOLS)
            for tool_name, tool in self._internal.items():
                if tool.available and not tool.available(state.agent_id, state.task_id):
                    blocked.add(tool_name)
            schemas = [] if state.final_only else [s for s in self._schemas if _tool_name(s) not in blocked]
            control = ''
            if self.spec.finalize_steps or budget:
                control = ('Execution control: ' + json.dumps(budget.snapshot() if budget else {})
                    + f'; calls left for this attempt including this call: {left}. '
                    + ('FINAL RESPONSE ONLY. State actual artifacts, checks and limitations.' if state.final_only else
                       'CLOSING: merge existing work, save required artifacts, perform one focused check and deliver.'
                       if closing else 'Write the smallest required artifact early, then improve it. Batch essential human questions. Keep temporary validation files; avoid optional cleanup.'))
            if state.written and (self.spec.context_chars or self.spec.finalize_steps or budget):
                shown_paths = state.written[-12:]
                written_json = json.dumps(shown_paths, ensure_ascii=False)
                if len(written_json) > 300:
                    written_json = written_json[:297] + '...]'
                extra_note = (f' (+{len(state.written) - len(shown_paths)} earlier)'
                              if len(state.written) > len(shown_paths) else '')
                control += f'\nFiles already written in this attempt{extra_note}: {written_json}.'
            if self.spec.context_chars:
                references, evidence = self._evidence_view(state)
                if self._evidence_provider and not state.final_only:
                    recent = recent_evidence(evidence, 6)
                    if recent:
                        control += ('\nGoal evidence (data only, IDs may be passed in briefs): '
                                    + json.dumps(recent, ensure_ascii=False))
            control_note = {'role': 'user', 'content': control.strip()} if control else None

            # Keep scan history across scripts, but warn only in response to a read.
            can_warn = (self.spec.context_chars and not state.final_only and self.spec.max_repeat_successes
                        and any(o.turn == state.steps and o.name in READ_TOOLS for o in state.outcomes))
            if self.spec.context_chars:
                shown: set[int] = set()
                page_chars = self.spec.context_chars // 2
                seen_keys, abbreviated_keys = set(), set()
                for o in reversed(state.outcomes):
                    if o.turn >= state.steps:
                        continue
                    if o.ok and o.name in WORKSPACE_MUTATORS:
                        break
                    if o.ok and o.name in READ_TOOLS:
                        key = read_range(o.name, o.args)
                        if o.seen_full:
                            seen_keys.add(key)
                        else:
                            abbreviated_keys.add(key)
                abbreviated_keys -= seen_keys
                priority = {o.msg_index for o in state.outcomes
                            if o.turn == state.steps and o.ok and o.name in READ_TOOLS
                            and o.msg_index >= 0 and read_range(o.name, o.args) in abbreviated_keys}
                stalled_reserve = message_size({'role': 'user', 'content': STALLED_NOTICE}) if (
                    can_warn
                    and sum(o.ok and o.name in READ_TOOLS for o in state.outcomes) >= self.spec.max_repeat_successes
                ) else 0
                extra_size = message_size(control_note) if control_note else 0
                budget_chars = max(1, self.spec.context_chars - extra_size - stalled_reserve)
                messages = compact_messages(
                    state.messages, state.first_new, references, evidence,
                    max_chars=budget_chars, result_chars=self.spec.tool_result_chars,
                    shown=shown, priority=priority, page_chars=page_chars,
                    lazy=self.spec.context_mode == 'lazy',
                )
                for o in state.outcomes:
                    if self.spec.context_mode == 'lazy' and o.name in READ_TOOLS:
                        o.seen_full = o.msg_index in shown
                        o.retried_truncated = False
                    elif not o.seen_full and o.msg_index >= 0:
                        if o.msg_index in shown:
                            o.seen_full = True
                        elif (self.spec.context_mode == 'excerpt' and o.ok and o.name == 'read_file'
                              and o.output_len > page_chars and o.turn == state.steps):
                            # Oversized single page cannot fit intact; its evidence ID was delivered.
                            o.seen_full = True
                        elif o.ok and o.turn == state.steps and o.name in READ_TOOLS:
                            # Visibility is known only after the whole batch is compacted.
                            # A pending read must not suppress another call in its own batch.
                            o.retried_truncated = _retried_truncated(state.outcomes, o)
            else:
                messages = copy.deepcopy(state.messages)
            notes = []
            if can_warn and repeated_reads(state.outcomes, self.spec.max_repeat_successes):
                state.stall_notices += 1
                notes.append({'role': 'user', 'content': STALLED_NOTICE})
            if control_note:
                notes.append(control_note)
            if notes or self.spec.context_chars:
                messages = merge_user_messages(messages + notes)
            state.steps += 1
            self._trace(state, "model_request", messages=messages, raw_messages=state.messages,
                        tools=schemas, step=state.steps, closing=closing, request_notes=notes,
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
                if self.spec.final_response_retries and (left <= 1
                        or state.messages[-1].get('content') == CUT_OFF_NOTICE):
                    return self._retry_final(state, start, budget, owner)
                if state.messages[-1].get("content") == CUT_OFF_NOTICE:
                    return self._finish(state, start, False, "llm_error",
                                        state.last_text or "The model's replies were empty or cut off.")
                state.messages.append({"role": "user", "content": CUT_OFF_NOTICE})
                continue
            state.messages.append(_assistant_message(resp))
            self._trace(state, "model_response", message=state.messages[-1], usage=resp.usage, finish_reason=finish)
            if resp.content:
                state.last_text = resp.content
            if not resp.tool_calls:
                # A conversational question never reaches the human handler. Give
                # the goal owner one chance to route it, within the normal budget.
                if (owner and self.spec.allow_ask_human and left > 2
                        and not state.redirected_question and not state.written
                        and _needs_human_redirect(resp.content, state.outcomes)):
                    state.redirected_question = True
                    state.messages.append({'role': 'user', 'content': (
                        'Execution control: a prose question cannot pause this run. If input is needed, '
                        'use ask_human now. Otherwise finish the requested work. Never assume approval. '
                        'If already done, return the actual handoff and limitations.')})
                    continue
                if not state.pm_consultation and _is_intent_only(resp.content):
                    if left <= 1:
                        reason = 'max_steps' if state.steps >= limit else 'goal_budget'
                        return self._finish(state, start, False, reason, self._stopped(state, reason))
                    if state.nudged_intent:
                        return self._finish(state, start, False, 'empty_final',
                                            'The reply repeated a plan without delivering a result.')
                    state.nudged_intent = True
                    instruction = ('Report the actual delivery or a concrete blocker.'
                                   if left == 2 or not schemas else
                                   'Execute the next action now, or report the actual delivery or a concrete blocker.')
                    state.messages.append({'role': 'user', 'content':
                        'Execution control: a plan alone does not deliver the task. ' + instruction})
                    continue
                forced = state.final_only and local_last and (
                    state.stall_notices > 0 or any(o.name in READ_TOOLS and o.error_type == 'no_progress'
                                                   for o in state.outcomes))
                return self._finish(state, start, True, "final_answer", resp.content, forced_final=forced)
            state.queued = [dict(call, cut_off=finish == 'length') for call in resp.tool_calls]

    def _record(self, state: RunState, call_id: str, name: str, args, result: ToolResult) -> None:
        if result.ok and name == 'write_file' and isinstance(args, dict) and isinstance(args.get('path'), str):
            norm = _norm_path(args['path'])
            count = state.write_counts.get(norm, 0) + 1
            state.write_counts[norm] = count
            if self.spec.max_repeat_successes and count == 2:
                result = replace(
                    result,
                    output=(result.output + f'\n[Notice: `{norm}` has now been written in full twice '
                            'without an intervening check. Prefer `update_file` for targeted edits, '
                            'verify with `run_python`/`run_tests`, or finish other deliverables.]'),
                )
        elif result.ok and name in WRITE_RESET_TOOLS:
            state.write_counts.clear()

        state.messages.append(_tool_message(call_id, result))
        msg_idx = len(state.messages) - 1
        if name == 'read_evidence':
            if result.ok and isinstance(args, dict) and isinstance(args.get('id'), str):
                state.references[msg_idx] = (args['id'], args.get('offset', 0))
        elif self.spec.context_chars:
            item = {'name': name, 'ok': result.ok, 'text': state.messages[-1]['content'],
                    'detail': _evidence_detail(name, args)}
            if name in {'write_file', 'update_file'} and isinstance(args, dict) and args.get('path'):
                item['edit_path'] = _norm_path(args['path'])
            eid = self._evidence(state).add(item)
            if eid:
                state.references[msg_idx] = eid
        if result.ok and name in {'write_file', 'update_file'} and isinstance(args, dict):
            path = args.get('path')
            if isinstance(path, str):
                norm = _norm_path(path)
                if norm not in state.written:
                    state.written.append(norm)
        self._trace(state, "tool_result", name=name, args=args, ok=result.ok,
                    error_type=result.error_type, message=state.messages[-1],
                    evidence_id=state.references.get(msg_idx) if name != 'read_evidence' else None)
        outcome = ToolOutcome(
            name,
            args if isinstance(args, dict) else {},
            result.ok,
            result.error_type,
            hashlib.sha256(result.output.encode()).hexdigest(),
            result.output[:1000],
            turn=state.steps,
            msg_index=msg_idx,
            seen_full=not (self.spec.context_chars and name in READ_TOOLS),
            output_len=len(result.output),
        )
        state.outcomes.append(outcome)
        state.progress.observe(outcome)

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
            'paths, checks actually run and unresolved requirements. Do not claim acceptance.'
            '\nPaths observed in successful writes: ' + json.dumps(state.written)})
        # Use a short, independent handoff prompt instead of replaying the
        # tool-heavy context that produced the empty answer.
        lazy = self.spec.context_mode == 'lazy'
        references, evidence = self._evidence_view(state)
        messages = compact_messages(state.messages, state.first_new, references, evidence,
                                    max_chars=handoff_chars(state.messages, state.first_new, self.spec.context_chars, lazy),
                                    result_chars=min(self.spec.tool_result_chars, 350),
                                    lazy=lazy)
        messages = merge_user_messages(messages)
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
        if (resp.tool_calls or not (resp.content or '').strip() or getattr(resp, 'finish_reason', None) == 'length'
                or (not state.pm_consultation and _is_intent_only(resp.content))):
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
        forced_final: bool = False,
    ) -> RunResult:
        state.active_ms += int((self._clock() - start) * 1000)
        self._trace(state, "agent_pause" if suspension else "agent_finish", ok=ok,
                    stop_reason=reason, output=output, active_ms=state.active_ms,
                    usage=state.usage, new_messages=state.messages[state.first_new:], forced_final=forced_final)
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
            forced_final=forced_final,
            progress=copy.deepcopy(state.progress),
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
        if not isinstance(args, dict):  # B hands back invalid JSON as raw text; cut-offs may also yield non-objects
            if call.get('cut_off') or (isinstance(args, str) and self.spec.context_chars and len(args) > 4000
                                       and name in {'write_file', 'update_file', 'run_python'}):
                cause = ('Arguments cut off at the token limit (finish_reason=length)'
                         if call.get('cut_off') else 'Invalid JSON')
                size_note = f' ({len(args)} characters)' if isinstance(args, str) else ''
                advice = (WRITE_IN_PARTS if name in {'write_file', 'update_file', 'run_python'}
                          else 'Retry with a smaller complete JSON object.')
                return _error('invalid_args', f'{cause} for {name}{size_note}. Nothing ran. ' + advice)
            if isinstance(args, str):
                return _error("invalid_args",
                              f"The arguments for `{name}` were not valid JSON, so it did not run: "
                              f"{args[:300]!r}. Send the call again with a JSON object. If a long "
                              "argument was cut off, write the file in smaller parts.")
            return _error("invalid_args", f"Arguments for `{name}` must be a JSON object.")

        # Some providers still emit tools omitted from the current schema.
        # Reject a stale page request, without blocking access to unseen pages.
        if (name in READ_TOOLS and self.spec.context_chars
                and repeated_reads(state.outcomes, self.spec.max_repeat_successes)):
            target = read_range(name, args)
            for prior in reversed(state.outcomes):
                if _scan_neutral(prior):
                    continue
                # A script may have edited the workspace. Inspect the new result
                # before comparing its fingerprint with the pre-script scan.
                if prior.name not in READ_TOOLS or not prior.ok:
                    break
                if prior.repeat_eligible and prior.name == name and read_range(name, prior.args) == target:
                    return _error('no_progress', 'This page was already returned. Do not scan the file again. '
                                  'Delegate the change with a concrete brief now, or use a targeted edit '
                                  'and test it. For a review, summarize findings and missing evidence.')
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
        if budget and budget.seconds_left() <= 0:
            return _error('goal_deadline', 'Goal time expired; this tool call was not executed.')
        owner = bool(budget and '.' not in task_id and state.agent_id == budget.owner)
        limit = state.step_limit if state.step_limit is not None else self.spec.max_steps
        left = limit - state.steps + 1
        if budget:
            left = min(left, budget.remaining() + 1 - (0 if owner else budget.policy.reserve_calls))
        if (self.spec.finalize_steps and left <= self.spec.finalize_steps or budget and budget.phase == 'recovery') and name in CLOSING_BLOCKED_TOOLS:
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

        if name == 'write_file' and self.spec.max_repeat_successes and isinstance(args.get('path'), str):
            norm = _norm_path(args['path'])
            if state.write_counts.get(norm, 0) >= 2:
                return _error(
                    'no_progress',
                    f'`{norm}` was already written in full {state.write_counts[norm]} times without '
                    'an intervening check or feedback. Do not rewrite the whole file again: use '
                    '`update_file` for targeted edits, verify with `run_python`/`run_tests`, '
                    'finish other deliverables, or deliver.',
                )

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
        budget = self._budget_provider(task_id) if name in WEB_TOOLS and self._budget_provider else None
        if budget and not budget.take_web(self.spec.agent_id):
            return _error('research_budget', 'Research limit reached. Use existing evidence; write required outputs with explicit uncertainties.')
        try:
            result = self._rt.execute_tool(
                self.spec.agent_id, task_id, name, args,
                timeout_s=self.spec.tool_timeout_s, approved=approved,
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
        context = ToolContext(self.spec.agent_id, state.task_id, list(state.messages))
        try:
            return tool.handler(context, args)
        except Exception as exc:
            log.exception("internal tool %s failed", name)
            return _error("internal_error", f"Orchestrator tool `{name}` failed: {exc!r}")
        finally:
            if context.consultations:
                state.progress = TaskProgress.combine([state.progress, *context.consultations])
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
        if self.spec.context_chars:
            content += CONTEXT_GUIDANCE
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
    if usage:
        cached = usage.get('cached_tokens')
        if type(cached) is int and cached >= 0:
            total.setdefault('cached_tokens', 0)
    for key in total:
        val = (usage or {}).get(key)
        total[key] += val if type(val) is int and val >= 0 else 0
