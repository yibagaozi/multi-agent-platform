"""The team: agents with roles, delegation between them, and the chats a human talks through.

Tasks. Every human message (group or private) and every `assign()` call starts a goal task;
`delegate` starts sub-tasks under it. Ids nest — "t1763-4" -> "t1763-4.1" -> "t1763-4.1.2" —
so a sub-task's parent is its id minus the last ".n", and the number of dots is its depth.
Each finished task is logged once through module B's event log with kind="task" and
name="goal" or "subtask"; module C counts those for completion rate and execution time.
A task event's duration is wall time from assignment to result, human waits included.

Delegation. One `delegate` call may list several assignments; they run in parallel, each on
a different teammate. Who may delegate to whom comes from the roles. A teammate that is busy
takes new work in arrival order once it is free (each agent has a FIFO line). The team keeps
a wait-for graph — an edge X -> Y while X waits on Y — and refuses a delegation only when its
edge would close a cycle, since that wait could never end. A wait in line is capped by
`queue_timeout_s`; a sub-task's time counts from the moment it was delegated. An agent's own
`deadline_s` clock stops while it waits on teammates in `delegate` or `ask_pm`; every task
runs on the deadline of the agent doing it.

Questions. Teammates without `can_ask_human` ask the lead with `ask_pm`. The lead answers
in a side run on the asker's task id, without interrupting its own task, and asks the human
only when it cannot decide. While the lead waits in `delegate`, that side run starts from a
copy of its conversation, so it answers with its plan in view, and the answers are added to
the `delegate` result, so its own task sees them too. Approvals for critical tools still go
straight to the human.

Code. Every agent's workspace is a clone of the team's git repository (module B), on a branch
named after the agent; main holds the integrated, tested version, which QA publishes. The
team does the bookkeeping the model would otherwise forget, through B's own tools. It saves
an agent's work to its branch (`git_submit`) before the agent delegates and when its task
ends. A task starts from main (`git_sync`), and a sub-task also from the branch of whoever
delegated it (`git_merge`): a developer gets the PM's skeleton, and a developer fixing a bug
gets QA's integrated code and failing test. A sub-task's result says which branch to merge.

Humans are reached through one callback, `human(agent_id, request)`, serialised so parallel
agents ask one at a time. `auto_human()` answers unattended runs.

Sessions. Agents remember earlier tasks. `new_session()` forgets every conversation when a
caller explicitly starts an independent session. Related tasks in one evaluation scenario
must retain that history and their workspaces. Module C uses a fresh process and sandbox
root at scenario boundaries rather than resetting between related tasks.
"""

from __future__ import annotations

import dataclasses
from contextlib import nullcontext
import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .agent import Agent, AgentSpec, HumanRequest, InternalTool, MemoryProvider, RunResult, ToolContext
from .contracts import RuntimeAPI, ToolResult
from .roles import DEFAULT_TEAM, Role
from .tracing import TraceCallback, emit
from .budget import GoalBudget, GoalPolicy
from .evidence import EvidenceStore
from .delivery import workspace_digest, inventory, primary_files, handoff as delivery_handoff
from .progress import TaskProgress
from .continuation import is_continue

log = logging.getLogger(__name__)

DELEGATE = "delegate"
ASK_PM = "ask_pm"
# Module B's tools the team runs on an agent's behalf.
SYNC, MERGE, SUBMIT = "git_sync", "git_merge", "git_submit"
# Stop reasons a sub-task is run again for, and those whose unfinished work is still saved.
RETRYABLE = frozenset({"llm_error"})
OUT_OF_BUDGET = frozenset({"deadline", "max_steps", "goal_budget", "goal_deadline", "empty_final", "unverified_finish"})
RECOVERABLE_STUCK = frozenset({"read:no_progress", "write:no_progress"})

HumanHandler = Callable[[str, HumanRequest], dict]  # (agent_id, request) -> {"approved", "answer"}
Listener = Callable[[str, str], None]  # (speaker, text), for showing the conversation live

NO_HUMAN = ("No human is available right now. Make a reasonable assumption, say what you "
            "assumed, and continue.")
NO_RESULT_YET = "No result yet: this call is still in progress."

ASK_PM_SCHEMA = {
    "type": "function",
    "function": {
        "name": ASK_PM,
        "description": (
            "Ask the PM when you are blocked: a requirement is unclear, a decision is not yours "
            "to make, or something outside your task is in the way. The PM answers, or asks the "
            "human for you. Don't ask about anything your other tools can find out."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string",
                             "description": "One specific question, with the context the PM needs and the options."}
            },
            "required": ["question"],
        },
    },
}


def auto_human(approve: bool = False) -> HumanHandler:
    """Answers for unattended runs such as batch evaluation."""

    def answer(agent_id: str, request: HumanRequest) -> dict:
        if request.kind == "approval":
            return {"approved": approve, "answer": "" if approve else "Unattended run: critical actions are off."}
        return {"answer": NO_HUMAN}

    return answer


@dataclass
class Member:
    agent_id: str
    role: Role
    agent: Agent
    delegates_to: frozenset[str]  # agent ids this member may hand work to
    history: list[dict] = field(default_factory=list)  # this agent's own conversation, all tasks
    history_goal: str | None = None  # tool exchanges belong only to this root


@dataclass
class _Waiting:
    """The lead's conversation while it waits in `delegate`, and what it answered meanwhile."""

    messages: list[dict]  # ready to continue: calls still in flight have a placeholder reply
    consultations: list[TaskProgress]
    answered: list[tuple[str, str, str]] = field(default_factory=list)  # (asker, question, answer)


class Team:
    def __init__(
        self,
        runtime: RuntimeAPI,
        members: Iterable[tuple[str, Role]] = DEFAULT_TEAM,
        *,
        lead: str = "pm",
        human: HumanHandler | None = None,
        memory: MemoryProvider | None = None,
        on_message: Listener | None = None,
        max_depth: int = 2,  # e.g. pm -> qa -> dev, and no further
        subtask_retries: int = 1,
        history_limit: int = 60,  # messages of past conversation each agent keeps
        queue_timeout_s: float = 300,  # longest wait in a busy teammate's line
        id_prefix: str | None = None,
        spec_overrides: dict | None = None,  # e.g. {"temperature": 0.2, "deadline_s": 300}
        on_trace: TraceCallback | None = None,
        goal_policy: GoalPolicy | None = None,
    ) -> None:
        roster = list(members)
        ids = [agent_id for agent_id, _ in roster]
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate agent ids in {ids}")
        if lead not in ids:
            raise ValueError(f"lead {lead!r} is not one of {ids}")
        self._prefix = id_prefix or f"t{int(time.time())}"
        if "." in self._prefix:
            raise ValueError("id_prefix must not contain '.'; dots mark sub-tasks")

        missing = {SYNC, MERGE, SUBMIT} - {s.get("function", s).get("name") for s in runtime.list_tools()}
        if missing:
            raise ValueError(f"the team shares code through module B's git tools; runtime lacks {sorted(missing)}")

        self._rt = runtime
        self._human = human or auto_human()
        self._on_message = on_message
        self._on_trace = on_trace
        self._goal_policy = goal_policy
        self._budgets = {}
        self._human_answers = []
        self._goal_scopes = {}
        self._goal_records = {}
        self.lead = lead
        self.max_depth = max_depth
        self.subtask_retries = subtask_retries
        self.history_limit = history_limit
        self.queue_timeout_s = queue_timeout_s
        self.group: list[tuple[str, str]] = []  # (speaker, text), the shared group transcript

        # Parallel delegation means several threads touch these; one lock guards them all, and
        # `_free` (a condition on that lock) wakes anyone in line when a teammate frees up.
        self._lock = threading.Lock()
        self._free = threading.Condition(self._lock)
        self._human_lock = threading.Lock()  # one question on the terminal at a time
        self._consult_lock = threading.Lock()  # the lead answers one teammate at a time
        self._goals = 0
        self._children: dict[str, int] = {}
        self._busy: set[str] = set()  # agents running a task right now
        self._lines: dict[str, deque] = {}  # agent -> tickets of tasks waiting for it, oldest first
        self._waits: dict[str, set[str]] = {}  # wait-for graph: agent -> agents it is waiting on
        self._texts: dict[str, str] = {}  # task id -> the brief it was started with
        self._waiting: dict[str, _Waiting] = {}  # the lead's task id -> its conversation while it delegates
        self._task_before: dict[str, dict | None] = {}  # active task id -> post-sync workspace digest

        self.members: dict[str, Member] = {}
        for agent_id, role in roster:
            runtime.create_sandbox(agent_id)
            targets = [(a, r) for a, r in roster if r.name in role.delegates_to and a != agent_id]
            tools = ([InternalTool(_delegate_schema(targets), self._delegate, waits_on_others=True,
                                   available=self._can_delegate)]
                     if targets else [])
            if agent_id != lead:
                tools.append(InternalTool(ASK_PM_SCHEMA, self._ask_pm, waits_on_others=True))
            settings = {"tools": list(role.tools), "allow_ask_human": role.can_ask_human, **(spec_overrides or {})}
            agent = Agent(AgentSpec(agent_id, role.prompt, **settings), runtime,
                          internal_tools=tools, memory=memory, on_trace=on_trace,
                          budget_provider=self._budget, evidence_provider=self._evidence,
                          verification_provider=self._verification_context)
            self.members[agent_id] = Member(agent_id, role, agent, frozenset(a for a, _ in targets))

    # --- what humans and the evaluator call -----------------------------------------------

    def assign(self, goal: str) -> RunResult:
        """Give a goal to the lead agent. This is the entry point for batch evaluation."""
        return self._run_task(self.lead, self._new_goal_id(), goal, kind="goal")

    def group_message(self, text: str, *, new_goal: bool = False) -> RunResult:
        """A human message in the group chat: @agent addresses one teammate, else the lead."""
        if not new_goal and is_continue(text):
            with self._lock:
                last = next((tid for tid in reversed(self._goal_records)
                             if self._goal_scopes.get(tid) is None), None)
            if last is None:
                raise ValueError('没有可继续的群聊原任务')
            return self.continue_goal(last, text)
        self._post("human", text)
        target = self._mentioned(text) or self.lead
        res = self._run_task(target, self._new_goal_id(), self._group_prompt(text), kind="goal", subject=text)
        self._post(target, res.output)
        return res

    def direct_message(self, agent_id: str, text: str) -> RunResult:
        """A private message to one agent; the group does not see it."""
        if agent_id not in self.members:
            raise ValueError(f"no agent {agent_id!r}; agents: {', '.join(self.members)}")
        if is_continue(text):
            with self._lock:
                last = next((tid for tid in reversed(self._goal_records)
                             if self._goal_scopes.get(tid) == agent_id), None)
            if last is None:
                raise ValueError('没有可继续的私聊原任务')
            return self.continue_goal(last, text)
        task_id = self._new_goal_id()
        with self._lock:
            self._goal_scopes[task_id] = agent_id
        return self._run_task(agent_id, task_id, text, kind="goal")

    def continue_goal(self, task_id: str, instruction: str = 'Continue the unfinished work.') -> RunResult:
        """Continue one original goal, using its remaining repair allowance, not a new budget."""
        with self._lock:
            original = self._goal_records.get(task_id)
            if original is None or '.' in task_id:
                raise ValueError('No original goal in this session matches the continuation')
            if original.get('resuming') or original.get('result') is None or original['result'].ok:
                raise ValueError('The goal is running or has already returned a final answer')
            budget = self._budget(task_id)
            if not budget or budget.recoveries >= budget.policy.recovery_rounds:
                raise ValueError('原任务没有剩余补做额度；不会创建新目标或重置预算。请查看现有交付摘要。')
            original['resuming'] = True
        try:
            if self._goal_scopes.get(task_id) is None:
                self._post('human', instruction)
            res = self._run_task(original['agent_id'], task_id, original['text'], kind='goal',
                                 continuation=instruction)
            if self._goal_scopes.get(task_id) is None:
                self._post(original['agent_id'], res.output)
            return res
        finally:
            with self._lock:
                original.pop('resuming', None)

    def new_session(self) -> None:
        """Forget every conversation, so the next goal starts as if the team had just been built.

        Batch evaluation calls this before each test task, together with module B's
        `reset_all()`: a conversation is only true of the workspace it happened in, so the
        two are cleared together. Task ids keep counting, so they stay unique in the event
        log, and module C's memory is untouched.

        Raises RuntimeError while a task is running: that task would write its messages
        into the new session when it finished.
        """
        with self._lock:
            if self._busy:
                raise RuntimeError(f"{', '.join(sorted(self._busy))} still working; "
                                   "start a new session only between tasks")
            for member in self.members.values():
                member.history = []
                member.history_goal = None
            self.group = []
            self._texts.clear()
            self._children.clear()
            self._human_answers.clear()
            self._goal_scopes.clear()
            self._budgets.clear()
            self._goal_records.clear()
            self._task_before.clear()

    # --- running tasks --------------------------------------------------------------------

    def _run_task(self, agent_id: str, task_id: str, text: str, *, kind: str, start: float | None = None,
                  subject: str | None = None, base: str | None = None,
                  continuation: str | None = None) -> RunResult:
        """Run a task on `agent_id` once it is free.

        `subject` names its commits (default: text); `base` is the delegator, whose branch the
        agent starts from on top of main.
        """
        member = self.members[agent_id]
        if kind == 'goal' and self._goal_policy and continuation is None:
            with self._lock:
                self._budgets[task_id] = GoalBudget(self._goal_policy, agent_id)
        start = time.time() if start is None else start  # a sub-task's clock starts when delegated
        if kind == 'goal':
            with self._lock:
                if continuation is None:
                    self._goal_records[task_id] = {'agent_id': agent_id, 'text': text,
                        'start': start, 'segments': [], 'checks': [], 'result': None,
                        'participants': {agent_id}, 'evidence': EvidenceStore(),
                        'delegated_branches': set(), 'merged_branches': set()}
                goal_data = self._goal_records[task_id]
                start = goal_data['start']
        elif task_id.split('.')[0] in self._goal_records:
            with self._lock:
                self._goal_records[task_id.split('.')[0]]['participants'].add(agent_id)
        emit(self._on_trace, "task_resume" if continuation is not None else "task_start", agent_id, task_id, kind=kind, text=text,
             parent_task_id=task_id.rsplit(".", 1)[0] if kind == "subtask" else None)
        # A continuation starts its own clock after admission, even if the old deadline expired.
        if not self._claim(agent_id, self._budget(task_id) if continuation is None else None):
            res = RunResult(False, "queue_timeout",
                            f"{agent_id} stayed busy for {self.queue_timeout_s:g} s, so this task never started.",
                            0, 0, {"prompt_tokens": 0, "completion_tokens": 0}, progress=TaskProgress())
            if kind == 'goal':
                if continuation is not None:
                    res = dataclasses.replace(goal_data['result'], stop_reason='queue_timeout', output=res.output)
                budget = self._budget(task_id)
                if budget:
                    delivery, summary = delivery_handoff(task_id, res, inventory(self._rt, goal_data['participants'], agent_id))
                    res = dataclasses.replace(res, output=summary, delivery=delivery)
                    budget.freeze()
                with self._lock:
                    goal_data['result'] = res
            self._log_task(kind, agent_id, task_id, start, text, res, continuation=continuation is not None)
            return res
        try:
            with self._lock:
                self._texts[task_id] = text
            budget = self._budget(task_id)
            if continuation is not None:
                if not budget or goal_data['result'].ok or not budget.begin_recovery():
                    raise ValueError('原任务没有剩余补做额度；不会创建新目标或重置预算。请查看现有交付摘要。')
            attempts = 1 + (self.subtask_retries if kind == "subtask" else 0)
            prompt = (self._recovery_prompt(task_id, continuation) if continuation is not None else
                      text + self._sync(agent_id, task_id, base))
            # Compare this actor's visible files after sync, across all retries
            # and recoveries. Never count the delegator's incoming changes.
            need_digest = bool(budget or member.agent.spec.completion == 'finish')
            if continuation is None:
                before = workspace_digest(self._rt, agent_id) if need_digest else None
                if kind == 'goal':
                    goal_data['before'] = before
            else:
                before = goal_data.get('before')
            with self._lock:
                self._task_before[task_id] = before
            attempt_facts = []
            for _ in range(attempts):
                res = self._attempt(member, task_id, prompt,
                                    max_steps=budget.policy.recovery_calls if continuation is not None else None)
                attempt_facts.append(res.progress)
                # Only a failed model call is worth a fresh start. Out of time, out of steps
                # or stuck would end the same way again.
                if res.ok or res.stop_reason not in RETRYABLE:
                    break
                prompt = (f"{text}\n\nA previous attempt failed ({res.stop_reason}): {res.output}\n"
                          "Your workspace still holds its files, so continue from them.")
            if kind == 'goal':
                self._remember_segment(task_id, res)
                while budget and self._can_recover(goal_data, res) and budget.begin_recovery():
                    if res.stop_reason != 'stuck':
                        self._save(agent_id, task_id, 'checkpoint before bounded recovery')
                    emit(self._on_trace, 'goal_recovery', agent_id, task_id,
                         previous_stop_reason=res.stop_reason, error_fingerprint=res.error_fingerprint,
                         budget=budget.snapshot())
                    res = self._attempt(member, task_id, self._recovery_prompt(task_id),
                                        max_steps=budget.policy.recovery_calls)
                    self._remember_segment(task_id, res)
                segments = goal_data['segments']
                attempt_facts = [segment.progress for segment in segments]
                checks = [check for segment in segments for check in segment.tool_checks]
                checks += goal_data['checks']
                res = dataclasses.replace(res, steps=sum(s.steps for s in segments),
                    duration_ms=sum(s.duration_ms for s in segments),
                    usage={key: sum(s.usage.get(key, 0) for s in segments)
                           for key in dict.fromkeys(k for s in segments for k in s.usage)},
                    new_messages=[m for s in segments for m in s.new_messages], tool_checks=checks,
                    attempts=[{'stop_reason': s.stop_reason, 'ok': s.ok, 'steps': s.steps,
                               'active_ms': s.duration_ms, 'output': s.output,
                               **({'verification': s.verification} if s.verification is not None else {})}
                              for s in segments])
                if budget:
                    observed = inventory(self._rt, goal_data['participants'], agent_id)
                    delivery, fallback = delivery_handoff(task_id, res, observed)
                    res = dataclasses.replace(res, delivery=delivery,
                        output=res.output + '\n\n' + fallback if res.ok else fallback)
            elif task_id.split('.')[0] in self._goal_records:
                with self._lock:
                    self._goal_records[task_id.split('.')[0]]['checks'].extend(res.tool_checks)
            # Still claimed, so no other task is writing to this workspace while it is saved.
            saved = self._save(agent_id, task_id, subject or text) if _keeps_work(res) else None
            progress = TaskProgress.combine(attempt_facts)
            if need_digest and before is not None:
                progress.compare_workspace(before, workspace_digest(self._rt, agent_id))
            progress.branch_saved = saved is not None and saved.ok
            if saved is not None and not saved.ok:
                progress.branch_error = saved.output[:1000] or saved.error_type
            res = dataclasses.replace(res, progress=progress)
            if kind == 'goal':
                with self._lock:
                    goal_data['result'] = res
            if kind == "subtask":
                root = task_id.split('.')[0]
                if root in self._goal_records:
                    with self._lock:
                        record = self._goal_records.get(root)
                        if record is not None:
                            if progress.branch_saved:
                                record['delegated_branches'].add(agent_id)
                            record['merged_branches'].update(progress.merged_branches)
                handoff = self._hand_off(agent_id, res, saved)
                if budget and (_loop_stuck(res)
                               or res.stop_reason in {'empty_final', 'max_steps', 'deadline', 'unverified_finish'}):
                    budget.note_interruption(agent_id)
                if budget and progress.changed_paths == [] and progress.deleted_paths == []:
                    handoff += ('\nNo visible deliverable files changed during this assignment. '
                                'If an edit was required, verify it and implement missing work before delivery.')
                res = dataclasses.replace(res, output=res.output + handoff)
            self._log_task(kind, agent_id, task_id, start, text, res, continuation=continuation is not None)
            if kind == 'goal' and budget:
                budget.freeze()
        finally:
            with self._lock:
                self._task_before.pop(task_id, None)
            self._release(agent_id)
        return res

    def _can_recover(self, goal_data: dict, res: RunResult) -> bool:
        if res.ok:
            return False
        if res.stop_reason in OUT_OF_BUDGET:
            return True
        if not _loop_stuck(res):
            return False
        prior_stuck = {
            s.error_fingerprint for s in goal_data['segments'][:-1]
            if not s.ok and s.stop_reason == 'stuck' and s.error_fingerprint
        }
        return res.error_fingerprint not in prior_stuck

    def _remember_segment(self, task_id, result):
        self._goal_records[task_id]['segments'].append(result)
        emit(self._on_trace, 'goal_segment_finish', self._goal_records[task_id]['agent_id'], task_id,
             ok=result.ok, stop_reason=result.stop_reason, steps=result.steps)

    def _recovery_prompt(self, task_id, instruction=None):
        original = self._goal_records[task_id]
        observed = inventory(self._rt, original['participants'], original['agent_id'])
        selected, count = primary_files(observed['files'], limit=12)
        files = '\n'.join(f"- {f['agent_id']}/{f['path']}" for f in selected)
        if count > len(selected):
            files += f'\n({count - len(selected)} additional unique paths omitted; inspect workspace if needed.)'
        previous = original['segments'][-1] if original['segments'] else original.get('result')
        notes = ''
        if previous:
            notes = f'Previous stop: {previous.stop_reason}.\n'
            if previous.stop_reason == 'unverified_finish' and previous.verification:
                fails = previous.verification.get('hard_fails') or []
                if fails:
                    notes += 'Unresolved verification failures: ' + '; '.join(fails) + '.\n'
            if previous.stop_reason == 'stuck':
                fp = previous.error_fingerprint or 'unknown'
                notes += f'Failure fingerprint: {fp}.\n'
                if fp == 'read:no_progress':
                    notes += (
                        'Blocked pattern: repeated reading of already-seen files or evidence pages made no progress. '
                        'Prioritize integrating saved files, running one focused validation, and delivering.\n'
                    )
                elif fp == 'write:no_progress':
                    notes += (
                        'Blocked pattern: repeated full-file overwrites of the same path made no progress. '
                        'Preserve completed files, use targeted update_file only for missing pieces, verify once, and deliver.\n'
                    )
            notes += f'Previous handoff: {previous.output[:400]}\n'
        checks = [c for segment in original['segments'] for c in segment.tool_checks] + original['checks']
        return (f"Continue the SAME original goal {task_id}.\nOriginal requirements:\n{original['text']}\n\n"
                f"Actual available workspace files (not proof of acceptance):\n{files or '(none observed)'}\n\n"
                + notes + f"Recent code/test observations: {[{'tool': c['tool'], 'ok': c['ok'], 'output': c['output'][:160]} for c in checks[-2:]]}\n"
                + (f"Additional human instruction: {instruction}\n" if instruction else '')
                + 'This is bounded recovery, not fresh research. Preserve completed files. Merge already '
                  'saved teammate branches as needed, fill only remaining requirements, run one focused '
                  'validation, submit/publish internally, then give a short final handoff. Do not delegate, '
                  'browse, delete, or push remotely. Do not invent verification or requirements. If unable '
                  'to finish, state exact limitations and actual saved paths.')

    def _evidence(self, task_id):
        with self._lock:
            record = self._goal_records.get(task_id.split('.')[0])
            return record['evidence'] if record else None

    def _verification_context(self, task_id: str) -> dict:
        root = task_id.split('.')[0]
        with self._lock:
            before = self._task_before.get(task_id)
            record = self._goal_records.get(root)
            if record is not None and '.' not in task_id:
                prior = [s.progress for s in record['segments'] if s.progress is not None]
                merged = set(record['merged_branches'])
                for seg in record['segments']:
                    if seg.progress is not None:
                        merged.update(seg.progress.merged_branches)
                unmerged = sorted(b for b in record['delegated_branches']
                                  if b not in merged and b != record['agent_id'])
            else:
                prior, unmerged = [], []
        return {'before_digest': before, 'prior_progress': prior, 'unmerged_branches': unmerged}

    def _can_delegate(self, agent_id: str, task_id: str) -> bool:
        """Whether at least one delegation target could pass depth, cycle and budget checks."""
        if agent_id == self.lead and "." in task_id:
            return False
        if task_id.count(".") >= self.max_depth:
            return False
        with self._lock:
            allowed = self.members[agent_id].delegates_to
            targets = [t for t in allowed if not _reaches(self._waits, t, agent_id)]
            budget = self._budget(task_id)
        if not targets:
            return False
        return budget.can_delegate(targets) if budget else True

    def _budget(self, task_id):
        return self._budgets.get(task_id.split('.')[0])

    def _claim(self, agent_id: str, budget=None) -> bool:
        """Wait in `agent_id`'s line until it is free and this ticket is first; False on timeout."""
        with self._free:
            line = self._lines.setdefault(agent_id, deque())
            ticket = object()
            line.append(ticket)
            try:
                ready = self._free.wait_for(lambda: agent_id not in self._busy and line[0] is ticket,
                                            timeout=min(self.queue_timeout_s, budget.seconds_left())
                                            if budget else self.queue_timeout_s)
                if ready:
                    self._busy.add(agent_id)
                return ready
            finally:
                line.remove(ticket)
                self._free.notify_all()  # the next ticket may be first now

    def _release(self, agent_id: str) -> None:
        with self._free:
            self._busy.discard(agent_id)
            self._free.notify_all()

    def _attempt(self, member: Member, task_id: str, prompt: str, *,
                 fork: list[dict] | None = None, max_steps=None, pm_consultation: bool = False) -> RunResult:
        """Run one task on `member`, pausing for the human as often as it asks.

        With `fork`, the run continues from that conversation instead of the member's history
        and leaves the history alone: a fork is a side branch, and whoever made it carries
        the conclusion back.
        """
        try:
            root = task_id.split('.')[0]
            with self._lock:
                scope = self._goal_scopes.get(root)
                answers = [text for owner, text in self._human_answers
                           if owner is None or scope is not None and owner == scope]
                history = list(member.history) if fork is None else fork
                history_goal = member.history_goal
            if answers:
                prompt += '\n\nConfirmed human requirements in this scenario:\n' + '\n'.join(answers)
            settings = {'max_steps': max_steps} if max_steps is not None else {}
            if pm_consultation:
                settings['pm_consultation'] = True
            if fork is None and member.agent.spec.context_chars and history_goal != root:
                # Keep conversation and handoffs across related goals, but never inject
                # another goal's tool observations or read_evidence calls into this one.
                history = [m for m in history if m['role'] != 'tool' and not m.get('tool_calls')]
            res = member.agent.run(task_id, prompt, history=history, **settings)
            while res.waiting_for_human:
                reply = self._ask(member.agent_id, res.suspension.request, task_id=task_id)
                res = member.agent.resume(res.suspension, **reply)
        except Exception as exc:  # a bug here must cost one task, not the session or the eval run
            log.exception("task %s on %s crashed", task_id, member.agent_id)
            return RunResult(False, "crash", f"Crashed: {exc!r}", 0, 0,
                             {"prompt_tokens": 0, "completion_tokens": 0})
        if fork is None:
            with self._lock:
                added = (_trim_stuck_loop(res.new_messages, res.error_fingerprint)
                         if res.stop_reason == 'stuck' else res.new_messages)
                member.history = _recent(history + added, self.history_limit)
                member.history_goal = root
        return res

    def _ask(self, agent_id: str, request: HumanRequest, *, task_id: str | None = None) -> dict:
        try:
            with self._human_lock:
                budget = self._budget(task_id) if task_id else None
                with budget.human_wait() if budget else nullcontext():
                    reply = self._human(agent_id, request) or {}
        except Exception:
            log.exception("human handler failed; treating it as no answer")
            emit(self._on_trace, "human_handler_error", agent_id, task_id,
                 error="human handler failed; treated as no answer")
            reply = {}
        answer = str(reply.get("answer") or "")
        if request.kind == "approval":
            return {"approved": bool(reply.get("approved")), "answer": answer}
        if answer and answer != NO_HUMAN:
            with self._lock:
                scope = self._goal_scopes.get(task_id.split('.')[0]) if task_id else agent_id
                self._human_answers.append((scope, request.prompt + '\nHuman answer: ' + answer))
        return {"answer": answer}

    def _log_task(self, kind: str, agent_id: str, task_id: str, start: float, text: str, res: RunResult,
                  continuation=False) -> None:
        if res.progress is not None:
            emit(self._on_trace, "task_progress", agent_id, task_id, kind=kind,
                 continuation=continuation, progress=dataclasses.asdict(res.progress))
        emit(self._on_trace, "task_finish", agent_id, task_id, kind=kind, text=text,
             execution_ok=res.ok, stop_reason=res.stop_reason, output=res.output,
             wall_ms=int((time.time() - start) * 1000), active_ms=res.duration_ms,
             usage=res.usage, new_messages=res.new_messages,
             continuation=continuation, delivery=res.delivery, attempts=res.attempts,
             budget=self._budget(task_id).snapshot() if self._budget(task_id) else None)
        try:
            self._rt.log_event(
                "task_update" if continuation else "task", kind, agent_id, task_id, start, ok=res.ok,
                error_type=None if res.ok else res.stop_reason,
                args=text, output=res.output, tokens=res.usage,
            )
        except Exception:
            log.exception("could not log task %s", task_id)

    # --- delegation -----------------------------------------------------------------------

    def _delegate(self, ctx: ToolContext, args: dict) -> ToolResult:
        if ctx.agent_id == self.lead and "." in ctx.task_id:
            return _fail("permission_denied",
                         "You are answering a teammate's question: answer it, or ask the human. Don't delegate.")
        if ctx.task_id.count(".") >= self.max_depth:
            return _fail("permission_denied", "Delegation is nested too deep; do this part yourself.")

        assignments = args.get("assignments")
        if assignments is None and "agent" in args:  # accept the single form too
            assignments = [{"agent": args.get("agent"), "task": args.get("task")}]
        if not isinstance(assignments, list) or not assignments:
            return _fail("invalid_args", "`assignments` must list at least one {agent, task}.")

        allowed = self.members[ctx.agent_id].delegates_to
        jobs: list[tuple[str, str]] = []
        for item in assignments:
            target = item.get("agent") if isinstance(item, dict) else None
            task = item.get("task") if isinstance(item, dict) else None
            if target == ctx.agent_id:
                return _fail("invalid_args", "You cannot delegate to yourself; do it, or pick a teammate.")
            if target not in allowed:
                return _fail("invalid_args", f"You cannot delegate to `{target}`. You can delegate to: "
                                             f"{', '.join(sorted(allowed))}.")
            if not isinstance(task, str) or not task.strip():
                return _fail("invalid_args", f"The task for `{target}` must describe the work to do.")
            jobs.append((target, task.strip()))
        names = [target for target, _ in jobs]
        if len(set(names)) != len(names):
            return _fail("invalid_args", "Give each parallel task a different teammate.")

        delegated_at = time.time()
        with self._lock:
            # Check and record in one step, so two threads can't each pass the check and then
            # add edges that close a cycle together.
            for target in names:
                if _reaches(self._waits, target, ctx.agent_id):
                    return _fail("permission_denied",
                                 f"{target} is waiting on you, directly or through a teammate, so waiting "
                                 f"for {target} would never end. Put what you need from them in your reply instead.")
            budget = self._budget(ctx.task_id)
            rejection = budget.assign(jobs) if budget else None
            if rejection:
                return _fail('goal_budget', rejection)
            self._waits.setdefault(ctx.agent_id, set()).update(names)
            planned = [(target, self._child_id(ctx.task_id), task) for target, task in jobs]
            if ctx.agent_id == self.lead:  # teammates may ask it questions while it waits
                self._waiting[ctx.task_id] = _Waiting(_fork(ctx.messages), ctx.consultations)

        def work(job: tuple[str, str, str]):
            target, sub_id, task = job
            self._post(ctx.agent_id, f"@{target} {task}")
            res = self._run_task(target, sub_id, f"Task from {ctx.agent_id}:\n{task}", kind="subtask",
                                 start=delegated_at, subject=task, base=ctx.agent_id)
            self._post(target, res.output)
            return target, sub_id, res

        parts = []
        try:
            # The teammates start from the team repository, so whatever the delegator has
            # written so far must be on its branch before they do.
            saved = self._save(ctx.agent_id, ctx.task_id, f"hand off to {', '.join(names)}")
            if not saved.ok:
                parts.append(f"Your work could not be saved to your branch before they started, so "
                             f"they could not merge it ({saved.error_type}): {saved.output}")
            if len(planned) == 1:
                results = [work(planned[0])]
            else:
                with ThreadPoolExecutor(max_workers=len(planned)) as pool:
                    results = list(pool.map(work, planned))
        finally:
            with self._lock:
                self._waits[ctx.agent_id].difference_update(names)
                waiting = self._waiting.pop(ctx.task_id, None)

        # Keep all actors' facts ahead of any long narrative. The unprofiled
        # text-mode API retains its existing delegation text for scripted clients.
        if budget or any(res.verification is not None for _, _, res in results):
            headers = [res.progress.header(target) for target, _, res in results if res.progress is not None]
            if headers:
                parts.insert(0, "\n".join(headers))
        for target, sub_id, res in results:
            if res.ok:
                parts.append(f"{target} finished sub-task {sub_id}:\n{res.output}")
            else:
                parts.append(f"{target} could not finish sub-task {sub_id} ({res.stop_reason}): {res.output}")
        if waiting and waiting.answered:  # said in a side run, so this run has not seen it yet
            notes = "\n".join(f"- {asker} asked: {question}\n  You answered: {answer}"
                              for asker, question, answer in waiting.answered)
            parts.append(f"While they worked, you answered these questions:\n{notes}")
        all_ok = all(res.ok for _, _, res in results)
        return ToolResult(all_ok, "\n\n---\n\n".join(parts), None if all_ok else "runtime_error",
                          max(res.duration_ms for _, _, res in results))

    # --- the team repository --------------------------------------------------------------

    def _sync(self, agent_id: str, task_id: str, base: str | None) -> str:
        """Bring main, then `base`'s branch, into the agent's branch.

        Returns a note for the agent's brief about whatever could not be brought in. B undoes
        a merge that conflicts, so the workspace is still the agent's own work either way.
        """
        notes = []
        res = self._git(agent_id, task_id, SYNC, {})
        if not res.ok:
            notes.append(f"main could not be brought into your branch ({res.error_type}): {res.output}")
        if base is not None:
            res = self._git(agent_id, task_id, MERGE, {"branch": base})
            if not res.ok:
                notes.append(f"{base}'s branch could not be merged into yours ({res.error_type}): {res.output}")
        return "".join(f"\n\nNote: {note}" for note in notes)

    def _hand_off(self, agent_id: str, res: RunResult, saved: ToolResult | None) -> str:
        """Describe the final branch save for whoever delegated this work."""
        if saved is None:
            return f"\n\n{agent_id}'s changes from this task were not saved to its branch."
        if not saved.ok:
            return (f"\n\n{agent_id}'s work could not be saved to the team repository "
                    f"({saved.error_type}): {saved.output}")
        if not res.ok:
            reason = (f"ran out of {'time' if res.stop_reason == 'deadline' else 'steps'} before finishing"
                      if res.stop_reason in {'max_steps', 'deadline'} else
                      f'stopped before final delivery ({res.stop_reason})')
            return (f"\n\n{agent_id} {reason}. "
                    f"Its saved work is on its branch; check it before "
                    f'git_merge(branch="{agent_id}").')
        return (f"\n\n{agent_id}'s work is on its branch of the team repository; "
                f'git_merge(branch="{agent_id}") brings it in.')

    def _save(self, agent_id: str, task_id: str, subject: str) -> ToolResult:
        """Commit everything in the agent's workspace and push it to the agent's branch."""
        return self._git(agent_id, task_id, SUBMIT, {"message": _commit_message(task_id, subject)})

    def _git(self, agent_id: str, task_id: str, name: str, args: dict) -> ToolResult:
        # Run through execute_tool like any tool call, so the event log shows it under the task.
        try:
            return self._rt.execute_tool(agent_id, task_id, name, args)
        except Exception as exc:  # the contract says execute_tool never raises; guard anyway
            log.exception("%s for %s raised", name, agent_id)
            return ToolResult(False, f"{name} raised {exc!r}", "internal_error", 0)

    # --- escalation -----------------------------------------------------------------------

    def _ask_pm(self, ctx: ToolContext, args: dict) -> ToolResult:
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return _fail("invalid_args", "`ask_pm` needs a non-empty `question`.")
        question = question.strip()
        goal = self._texts.get(ctx.task_id.split(".")[0], "")
        brief = self._texts.get(ctx.task_id, "")
        prompt = (
            f"{ctx.agent_id} is blocked on {ctx.task_id} and asks you:\n{question}\n\n"
            f"Their task:\n{brief}\n\nThe overall goal:\n{goal}\n\n"
            "Answer from what you know about the goal and your plan; you can look things up. If "
            "only the human can decide, ask them once with ask_human, in one clear question that "
            "carries the context, and pass on their answer. Reply with the answer only."
        )
        self._post(ctx.agent_id, f"@{self.lead} {question}")
        with self._consult_lock:
            with self._lock:
                waiting = self._waiting.get(ctx.task_id.split(".")[0])
            # A commitment can directly answer a teammate, with or without a delegation fork.
            res = self._attempt(self.members[self.lead], ctx.task_id, prompt, pm_consultation=True,
                                fork=waiting.messages if waiting else None)
            with self._lock:
                record = self._goal_records.get(ctx.task_id.split('.')[0])
                if record is not None:
                    record['checks'].extend(res.tool_checks)
                if waiting and res.progress is not None:
                    # The lead was blocked on delegate. Merge its own side-run
                    # facts at this point, before the next lead tool executes.
                    waiting.consultations.append(res.progress)
            if waiting and res.ok:
                # The next question in this delegation sees this one, and so does the lead's
                # own task once `delegate` returns. The asker is still blocked here, so the
                # delegation cannot have ended and `waiting` is still the live record.
                waiting.messages += [{"role": "user", "content": prompt},
                                     {"role": "assistant", "content": res.output}]
                waiting.answered.append((ctx.agent_id, question, res.output))
        self._post(self.lead, res.output)
        if res.ok:
            return ToolResult(True, res.output, None, res.duration_ms)
        return ToolResult(False, f"The PM could not answer ({res.stop_reason}): {res.output}",
                          "runtime_error", res.duration_ms)

    # --- chat plumbing --------------------------------------------------------------------

    def _mentioned(self, text: str) -> str | None:
        for name in re.findall(r"@([\w.-]+)", text):
            if name in self.members:
                return name
        return None

    def _group_prompt(self, text: str) -> str:
        with self._lock:
            earlier = self.group[-9:-1]  # keep eight prior entries; full trace stays on disk
        lines = "\n".join(f"{who}: {_clip(what, 300)}" for who, what in earlier)
        context = f"Group chat so far:\n{lines}\n\n" if lines else ""
        return f"{context}New message in the group chat from the human:\n{text}"

    def _post(self, speaker: str, text: str) -> None:
        with self._lock:
            self.group.append((speaker, text))
        emit(self._on_trace, "group_message", speaker, None, text=text)
        if self._on_message is not None:
            try:
                self._on_message(speaker, text)
            except Exception:
                log.exception("message listener failed")

    def _new_goal_id(self) -> str:
        with self._lock:
            self._goals += 1
            return f"{self._prefix}-{self._goals}"

    def _child_id(self, parent: str) -> str:
        """Next sub-task id under `parent`. Call with self._lock held."""
        self._children[parent] = self._children.get(parent, 0) + 1
        return f"{parent}.{self._children[parent]}"


def _delegate_schema(targets: list[tuple[str, Role]]) -> dict:
    roster = "; ".join(f"{agent_id} ({role.summary})" for agent_id, role in targets)
    return {
        "type": "function",
        "function": {
            "name": DELEGATE,
            "description": (
                f"Hand work to teammates and wait until they finish. Teammates: {roster}. Several "
                "assignments in one call run in parallel, each on a different teammate. They cannot "
                "see your conversation, so each task must be self-contained: inputs, file names, "
                "and what to hand back. Your work so far is saved to your branch first, and each "
                "teammate starts from main plus your branch, so the files you wrote reach them. "
                "Their work is saved to their own branches; nobody needs to sync or submit. "
                "You wait for the slowest one, so hand out the work as soon as the plan is clear "
                "instead of doing it yourself first, put every piece that can run at once in one "
                "call, and keep each task to what the goal needs. Work that needs another task's "
                "result, such as testing code that is still being written, goes in a later call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "assignments": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "agent": {"type": "string", "enum": [a for a, _ in targets],
                                          "description": "Who should do it."},
                                "task": {"type": "string",
                                         "description": "What to do, with every detail needed and what to hand back."},
                            },
                            "required": ["agent", "task"],
                        },
                    }
                },
                "required": ["assignments"],
            },
        },
    }


def _reaches(waits: dict[str, set[str]], start: str, goal: str) -> bool:
    """True if `goal` can be reached from `start` by following who-waits-on-whom edges.

    Adding the edge goal -> start closes a cycle exactly when this holds. The graph is kept
    acyclic by checking every new edge, so this walk always ends.
    """
    stack, seen = [start], set()
    while stack:
        agent = stack.pop()
        if agent == goal:
            return True
        if agent not in seen:
            seen.add(agent)
            stack.extend(waits.get(agent, ()))
    return False


def _fork(messages: list[dict]) -> list[dict]:
    """Copy a conversation that is waiting on tool calls so that it can be continued.

    The model may only be called again once every tool call has a reply, so calls still in
    flight get a placeholder. The system message is dropped: the agent adds its own.
    """
    fork = [m for m in messages if m.get("role") != "system"]
    for i in range(len(fork) - 1, -1, -1):
        calls = fork[i].get("tool_calls")
        if fork[i].get("role") == "assistant" and calls:
            replied = {m.get("tool_call_id") for m in fork[i + 1:] if m.get("role") == "tool"}
            fork += [{"role": "tool", "tool_call_id": c["id"], "content": NO_RESULT_YET}
                     for c in calls if c["id"] not in replied]
            break
    return fork


def _recent(messages: list[dict], limit: int) -> list[dict]:
    """Keep the last `limit` messages without orphaning a tool reply.

    The cut moves forward to a user message, which is where a task starts. When the newest
    task alone is longer than the limit, its brief is kept with as many of its last steps as
    fit, so the agent still knows what it was asked and how it ended.
    """
    if len(messages) <= limit:
        return list(messages)
    tail = messages[-limit:]
    for i, message in enumerate(tail):
        if message.get("role") == "user":
            return tail[i:]
    brief = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if brief is None:
        return []
    steps = messages[len(messages) - limit + 1:]  # one slot goes to the brief
    for i, message in enumerate(steps):
        if message.get("role") == "assistant":  # its tool replies come after it, so none is orphaned
            return [brief, *steps[i:]]
    return [brief]


def _trim_stuck_loop(messages: list[dict], fingerprint: str | None) -> list[dict]:
    """Drop trailing repeated-loop batches from history before recovery, preserving earlier work."""
    if fingerprint not in RECOVERABLE_STUCK or len(messages) <= 1:
        return list(messages)
    blocks: list[list[dict]] = []
    for msg in messages[1:]:
        if msg.get("role") != "tool" or not blocks:
            blocks.append([])
        blocks[-1].append(msg)
    error_prefixes = ("[no_progress]", "[research_budget]", "[invalid_args]", "[network_error]")
    while blocks:
        block = blocks[-1]
        head = block[0]
        if head.get("role") == "user" and str(head.get("content", "")).startswith("Execution control:"):
            blocks.pop()
            continue
        if head.get("role") == "assistant" and head.get("tool_calls"):
            names = {c.get("id"): c.get("function", {}).get("name") for c in head["tool_calls"]}
            replies = block[1:]
            if fingerprint == "read:no_progress":
                productive = any(
                    names.get(m.get("tool_call_id")) not in {"read_file", "read_evidence", "list_dir"}
                    and not str(m.get("content", "")).startswith(error_prefixes)
                    for m in replies
                )
                if not productive:
                    blocks.pop()
                    continue
            elif fingerprint == "write:no_progress":
                has_reject = any(str(m.get("content", "")).startswith("[no_progress]") for m in replies)
                only_loop = all(names.get(m.get("tool_call_id")) in {"write_file", "list_dir"} for m in replies)
                if only_loop and (has_reject or all(names.get(m.get("tool_call_id")) == "list_dir" for m in replies)):
                    blocks.pop()
                    continue
        break
    return [messages[0], *(m for b in blocks for m in b)]


def _keeps_work(res: RunResult) -> bool:
    """Whether a task's changes go onto the agent's branch when the task ends.

    Finished work is saved. So is work that ran out of time or steps: it is usually most of
    the task, and the delegator is told it is unfinished. So is a run stopped for looping
    (re-reading or re-writing): the rejected calls never ran, so the workspace holds its last
    successful edits. A crashed, failed or otherwise stuck run is not saved, so nobody merges
    a broken attempt. The retries inside one task need no save: they run in the same
    workspace. Changes left unsaved stay in the workspace and go out with the agent's next
    saved task.
    """
    return res.ok or res.stop_reason in OUT_OF_BUDGET or _loop_stuck(res)


def _loop_stuck(res: RunResult) -> bool:
    return res.stop_reason == 'stuck' and res.error_fingerprint in RECOVERABLE_STUCK


def _commit_message(task_id: str, subject: str) -> str:
    """One line for the team repository's log, e.g. `t-1.2: Write textstats/words.py ...`."""
    first = next((line.strip() for line in subject.splitlines() if line.strip()), "work")
    return _clip(f"{task_id}: {first}", 72)


def _clip(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _fail(kind: str, message: str) -> ToolResult:
    return ToolResult(ok=False, output=message, error_type=kind, duration_ms=0)
