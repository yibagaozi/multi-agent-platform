"""A single cooperative budget shared by every attempt under one goal."""
from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
import math

DELEGATION_CUTOFF_S = 90
CLOSING_S = 60
OWNER_FINAL_S = 20
DELEGATE_FINAL_S = 30
MIN_REVIEW_S = 45  # a shorter review is refused
REVIEW_RESERVE_S = 150  # left to the lead for fixing and delivering
PENDING_REVIEW_S = 120
MIN_WORK_S = 120


@dataclass(frozen=True)
class WorkWindow:
    """A cutoff on the goal clock, shared by a production batch and its descendants."""
    goal: 'GoalBudget'
    duration: float
    reserve: float

    def seconds_left(self):
        return max(0, self.goal.seconds_left() - self.reserve)


@dataclass(frozen=True)
class GoalPolicy:
    max_model_calls: int = 120
    active_seconds: float = 600
    reserve_calls: int = 8
    max_subtasks: int = 6
    max_dispatches_per_agent: int = 2
    max_web_calls: int = 24
    web_calls_per_agent: int = 8
    recovery_rounds: int = 0  # raw API opt-in; evaluation profiles enable bounded repair
    recovery_calls: int = 16
    recovery_seconds: float = 120
    review_seconds: float = 180

    def __post_init__(self):
        for name in ('max_model_calls', 'reserve_calls', 'max_subtasks',
                     'max_dispatches_per_agent', 'max_web_calls', 'web_calls_per_agent',
                     'recovery_rounds', 'recovery_calls'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(name + ' must be a nonnegative integer')
        if self.max_model_calls < 1 or self.reserve_calls >= self.max_model_calls:
            raise ValueError('reserve_calls must be smaller than max_model_calls')
        if isinstance(self.active_seconds, bool) or not math.isfinite(self.active_seconds) or self.active_seconds <= 0:
            raise ValueError('active_seconds must be positive')
        if (isinstance(self.review_seconds, bool) or not isinstance(self.review_seconds, (int, float))
                or not math.isfinite(self.review_seconds) or self.review_seconds < MIN_REVIEW_S):
            raise ValueError(f'review_seconds must be finite and at least {MIN_REVIEW_S}')
        if self.recovery_rounds and self.recovery_calls < 2:
            raise ValueError('recovery_calls must be at least two')
        if isinstance(self.recovery_seconds, bool) or not math.isfinite(self.recovery_seconds) or self.recovery_seconds <= 0:
            raise ValueError('recovery_seconds must be positive')


class GoalBudget:
    def __init__(self, policy: GoalPolicy, owner: str, clock=time.monotonic):
        self.policy, self.owner, self.clock = policy, owner, clock
        self.started = clock()
        self.calls = self.web_calls = self.subtasks = 0
        self.targets, self.assignments = {}, {}
        self.interrupted = set()
        self.review_started = False
        self.paused_at, self.paused = None, 0.0
        self.phase, self.recoveries, self.recovery_used = 'execution', 0, 0
        self.base_calls, self.recovery_started = 0, 0.0
        self.frozen_at, self.idle = None, 0.0
        self.lock = threading.RLock()

    def _elapsed(self):
        now = self.paused_at if self.paused_at is not None else self.frozen_at
        return (self.clock() if now is None else now) - self.started - self.paused - self.idle

    def freeze(self):
        with self.lock:
            if self.frozen_at is None:
                self.frozen_at = self.clock()

    def begin_recovery(self):
        with self.lock:
            if self.recoveries >= self.policy.recovery_rounds:
                return False
            if self.frozen_at is not None:
                self.idle += self.clock() - self.frozen_at
                self.frozen_at = None
            self.recoveries += 1
            self.phase, self.recovery_used = 'recovery', 0
            self.recovery_started = self._elapsed()
            return True

    def seconds_left(self):
        with self.lock:
            if self.phase == 'recovery':
                return max(0.0, self.policy.recovery_seconds - (self._elapsed() - self.recovery_started))
            return max(0.0, self.policy.active_seconds - self._elapsed())

    def work_window(self):
        with self.lock:
            left = self.seconds_left()
            reserve = REVIEW_RESERVE_S + (0 if self.review_started else PENDING_REVIEW_S)
            duration = min(left, max(MIN_WORK_S, left - reserve))
            return WorkWindow(self, duration, left - duration)

    def closing_state(self, owner_run, work=None):
        """Closing and final-only windows for the current phase, including short goals."""
        with self.lock:
            left = self.seconds_left()
            if self.phase == 'recovery':
                duration = self.policy.recovery_seconds
                return left <= min(CLOSING_S, .35 * duration), left <= min(OWNER_FINAL_S, .15 * duration)
            duration = self.policy.active_seconds
            if work:
                left, duration = work.seconds_left(), work.duration
            final = OWNER_FINAL_S if owner_run else DELEGATE_FINAL_S
            return left <= min(CLOSING_S, .2 * duration), left <= min(final, .1 * duration)

    def remaining(self):
        with self.lock:
            return max(0, self.policy.recovery_calls - self.recovery_used) if self.phase == 'recovery' else max(0, self.policy.max_model_calls - self.base_calls)

    def take_call(self, owner_run=False, *, review=False):
        with self.lock:
            if self.seconds_left() <= 0:
                return 'goal_deadline'
            if self.phase == 'recovery' and not owner_run:
                return 'goal_budget'
            floor = 0 if owner_run else self.policy.reserve_calls
            if self.remaining() <= floor:
                return 'goal_budget'
            self.review_started |= review
            self.calls += 1
            if self.phase == 'recovery':
                self.recovery_used += 1
            else:
                self.base_calls += 1
            return None

    def can_web(self, agent_id):
        with self.lock:
            return (self.phase != 'recovery' and self.web_calls < self.policy.max_web_calls
                    and self.targets.get('web:' + agent_id, 0) < self.policy.web_calls_per_agent)

    def take_web(self, agent_id):
        with self.lock:
            if not self.can_web(agent_id):
                return False
            key = 'web:' + agent_id
            self.web_calls += 1
            self.targets[key] = self.targets.get(key, 0) + 1
            return True

    def refund_web(self, agent_id):
        """Release one reservation when the runtime served a cached observation."""
        with self.lock:
            key = 'web:' + agent_id
            if self.targets.get(key, 0) > 0:
                self.targets[key] -= 1
                self.web_calls -= 1

    def _target_available(self, agent):
        allowed = self.policy.max_dispatches_per_agent
        if allowed and agent in self.interrupted:
            allowed += 1
        return self.targets.get(agent, 0) < allowed

    def _dispatch_open(self):
        return (self.phase != 'recovery'
                and self.seconds_left() > min(DELEGATION_CUTOFF_S, .2 * self.policy.active_seconds)
                and self.remaining() > self.policy.reserve_calls)

    def can_delegate(self, targets):
        """Whether a fresh single assignment could pass the budget gate."""
        with self.lock:
            return (self._dispatch_open()
                    and self.subtasks < self.policy.max_subtasks
                    and any(self._target_available(agent) for agent in targets))

    def note_interruption(self, agent):
        """At most one extra assignment per interrupted worker, within the same goal."""
        with self.lock:
            self.interrupted.add(agent)

    def assign(self, jobs):
        """Reserve accepted assignments atomically; retries share the same call budget."""
        with self.lock:
            if self.phase == 'recovery':
                return 'Recovery is for the owner to integrate existing work; no new delegation is allowed.'
            if not self._dispatch_open():
                return 'Goal is closing: integrate saved work and deliver; do not delegate again.'
            if self.subtasks + len(jobs) > self.policy.max_subtasks:
                return 'Goal subtask limit reached. Use existing results; no fresh subtask budget is available.'
            for agent, task in jobs:
                key = (agent, ' '.join(task.casefold().split()))
                if key in self.assignments:
                    return 'This exact assignment was already dispatched; use its saved result instead of repeating it.'
                if not self._target_available(agent):
                    return (f'{agent} has reached the per-goal dispatch limit. Do not delegate again to this agent. '
                            'Inspect the saved changes and implement missing edits yourself if permitted, or report gaps.')
            for agent, task in jobs:
                self.assignments[(agent, ' '.join(task.casefold().split()))] = True
                self.targets[agent] = self.targets.get(agent, 0) + 1
            self.subtasks += len(jobs)
            return None

    @contextmanager
    def human_wait(self):
        # Team serializes the human handler, so intervals cannot nest or overlap.
        with self.lock:
            self.paused_at = self.clock()
        try:
            yield
        finally:
            with self.lock:
                self.paused += self.clock() - self.paused_at
                self.paused_at = None

    def snapshot(self):
        with self.lock:
            return {'model_calls_used': self.calls, 'model_calls_left': self.remaining(),
                    'active_seconds_left': round(self.seconds_left(), 2),
                    'subtasks_used': self.subtasks, 'web_calls_used': self.web_calls,
                    'human_wait_seconds': round(self.paused, 2),
                    'phase': self.phase, 'base_model_calls': self.base_calls,
                    'recovery_rounds_used': self.recoveries,
                    'recovery_rounds_left': self.policy.recovery_rounds - self.recoveries,
                    'recovery_calls_this_round': self.recovery_used,
                    'continuation_wait_seconds': round(self.idle, 2),
                    'model_call_cap': self.policy.max_model_calls + self.policy.recovery_rounds * self.policy.recovery_calls}
