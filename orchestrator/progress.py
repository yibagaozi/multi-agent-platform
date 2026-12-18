"""Observed task facts, independent of model claims and acceptance decisions."""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .agent import ToolOutcome


def _short(text: str, limit: int) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


@dataclass
class Check:
    count: int = 0
    last_ok: bool | None = None
    last_failure: str | None = None


@dataclass
class TaskProgress:
    # None means unknown. Only two complete scans can establish [].
    changed_paths: list[str] | None = None
    deleted_paths: list[str] | None = None
    successful_writes: list[str] = field(default_factory=list)
    failed_edits: int = 0
    last_edit_error: str | None = None
    checks: dict[str, Check] = field(default_factory=dict)
    last_check: str | None = None
    branch_saved: bool | None = None
    branch_error: str | None = None
    web_ok: int = 0
    web_failed: int = 0
    web_budget_rejected: int = 0
    edits_since_check: bool = False
    had_delegate_or_merge: bool = False
    merged_branches: list[str] = field(default_factory=list)
    verification_note: str | None = None

    @classmethod
    def from_outcomes(cls, outcomes: Iterable[ToolOutcome]) -> TaskProgress:
        facts = cls()
        for item in outcomes:
            facts.observe(item)
        return facts

    def observe(self, item: ToolOutcome):
        if item.name in ('write_file', 'update_file'):
            if not item.ok:
                self.failed_edits += 1
                self.last_edit_error = item.output_excerpt[:1000] or item.error_type
            elif isinstance(item.args.get('path'), str):
                self.edits_since_check = True
                path = posixpath.normpath(item.args['path'].replace('\\', '/'))
                if path not in self.successful_writes:
                    self.successful_writes.append(path)
        elif item.name == 'delete_file' and item.ok:
            self.edits_since_check = True
        elif item.name == 'git_merge' and item.ok:
            self.edits_since_check = True
            self.had_delegate_or_merge = True
            branch = item.args.get('branch') if isinstance(item.args, dict) else None
            if isinstance(branch, str) and branch.strip() and branch.strip() not in self.merged_branches:
                self.merged_branches.append(branch.strip())
        elif item.name == 'delegate' and item.ok:
            self.had_delegate_or_merge = True
        elif item.name in ('run_python', 'run_tests'):
            self.edits_since_check = False
            self.last_check = item.name
            check = self.checks.setdefault(item.name, Check())
            check.count += 1
            check.last_ok = item.ok
            if not item.ok:
                check.last_failure = item.output_excerpt[:1000] or item.error_type
        elif item.name in ('web_search', 'web_fetch'):
            if item.error_type == 'research_budget':
                self.web_budget_rejected += 1
            elif item.ok:
                self.web_ok += 1
            else:
                self.web_failed += 1

    @classmethod
    def combine(cls, attempts: Iterable[TaskProgress | None]) -> TaskProgress:
        """Combine just this actor's attempt facts, before the final branch handoff."""
        total = cls()
        for facts in attempts:
            if facts is None:
                continue
            for path in facts.successful_writes:
                if path not in total.successful_writes:
                    total.successful_writes.append(path)
            total.failed_edits += facts.failed_edits
            if facts.failed_edits:
                total.last_edit_error = facts.last_edit_error
            total.last_check = facts.last_check or total.last_check
            for name, check in facts.checks.items():
                aggregate = total.checks.setdefault(name, Check())
                aggregate.count += check.count
                aggregate.last_ok = check.last_ok
                aggregate.last_failure = check.last_failure or aggregate.last_failure
            total.web_ok += facts.web_ok
            total.web_failed += facts.web_failed
            total.web_budget_rejected += facts.web_budget_rejected
            if facts.edits_since_check:
                total.edits_since_check = True
            elif facts.last_check:
                total.edits_since_check = False
            if facts.had_delegate_or_merge:
                total.had_delegate_or_merge = True
            for branch in facts.merged_branches:
                if branch not in total.merged_branches:
                    total.merged_branches.append(branch)
            if facts.verification_note:
                total.verification_note = facts.verification_note
        return total

    def compare_workspace(self, before, after):
        self.changed_paths = self.deleted_paths = None
        if before is not None and after is not None:
            self.changed_paths = sorted(path for path in after if before.get(path) != after[path])
            self.deleted_paths = sorted(before.keys() - after.keys())

    def header(self, agent: str) -> str:
        """A single bounded line. A successful script is not a passing test suite."""
        paths = 'unknown' if self.changed_paths is None else ', '.join(self.changed_paths) or 'none'
        deleted = f' | deleted: {_short(", ".join(self.deleted_paths), 24)}' if self.deleted_paths else ''
        error = f' (last: {_short(self.last_edit_error, 34)})' if self.last_edit_error else ''
        check = 'none'
        if self.last_check:
            status = 'ok' if self.checks[self.last_check].last_ok else 'failed'
            check = f'{self.last_check} {status}'
        saved = {None: 'unknown', True: 'yes', False: 'no'}[self.branch_saved]
        ver = f' | {_short(self.verification_note, 64)}' if self.verification_note else ''
        return (f'[facts] {_short(agent, 22)} | changed: {_short(paths, 36)}{deleted} | '
                f'failed edits: {self.failed_edits}{error} | last check: {check} | saved to branch: {saved}{ver}')
