"""Explicit verified completion (`finish` tool) checked against observed TaskProgress and workspace."""
from __future__ import annotations

import ast
import json
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .delivery import workspace_digest
from .progress import TaskProgress, _short

FINISH = "finish"

FINISH_SCHEMA = {
    "type": "function",
    "function": {
        "name": FINISH,
        "description": (
            "Complete the task and deliver your final response. Call `finish` ALONE as the only "
            "tool call in its turn, after all edits and checks are done. Only list artifact paths "
            "that exist in the workspace and checks you actually ran."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Concise user-facing delivery summary.",
                },
                "artifacts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative paths of delivered/changed files, or [] for pure Q&A/text answers.",
                },
                "checks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Checks actually executed during this task.",
                },
                "open_issues": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": ("Gaps, failed checks or limitations of your own work, one per entry. "
                                    "Problems in work you reviewed go in review_findings. [] if none."),
                },
                "review_findings": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": ("Material problems in work you were asked to check, review or test, one per "
                                    "entry, most serious first. Give the location, problem and proposed fix. "
                                    "Include problems you also wrote in a file or the summary: only entries here "
                                    "are tracked. Skip cosmetic nits and checks that passed. "
                                    "[] if there are none or you reviewed nothing."),
                },
                "resolved_issues": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Teammate-reported issues (IDs R1, R2, ...) you fixed, each with what you "
                        "changed, e.g. 'R1: removed the unsourced claim'. Every reported ID must "
                        "start an entry here or in open_issues (e.g. 'R2: still unverified, because ...')."
                    ),
                },
            },
            "required": ["summary", "artifacts", "checks", "open_issues", "review_findings"],
        },
    },
}

_PLACEHOLDER_RE = re.compile(
    r"\bTODO\b|\bFIXME\b|GOES\s+HERE|lorem\s+ipsum|\[insert\b",
    re.I,
)
_MAX_INSPECT_BYTES = 2 * 1024 * 1024
# An issue entry names the reported IDs it answers at its start: "R1: ...", "R1, R2 - ...",
# "[R3] ...", "R1已修复". IDs later in the text ("R2: kept R1's wording", "Cloudflare R2") do not count.
_LEADING_ISSUE_IDS_RE = re.compile(
    r"^[\s\[(*•-]*(R\d+(?!\d)(?:(?:\s*(?:,|/|&|\+|、|和|and)\s*|\s+)R\d+(?!\d))*)", re.I)
_ISSUE_ID_RE = re.compile(r"R\d+(?!\d)", re.I)


def named_issue_ids(entries) -> set[str]:
    """The reported-issue IDs (R1, R2, ...) that entries name at their start."""
    named: set[str] = set()
    for entry in entries:
        match = _LEADING_ISSUE_IDS_RE.match(str(entry))
        if match:
            named.update(item.upper() for item in _ISSUE_ID_RE.findall(match.group(1)))
    return named


def outstanding_issues(reported, verification: dict | None) -> list[dict]:
    """Reported issues a run ends without naming in its finish, so whoever reads the result still sees them."""
    ver = verification or {}
    named = named_issue_ids([*(ver.get("resolved_issues") or ()), *(ver.get("open_issues") or ())])
    return [dict(item) for item in reported or () if item["id"] not in named]


def issue_reminder(reported, limit: int = 12) -> str:
    """Closing-phase reminder listing every pending reported-issue ID."""
    shown = "; ".join(f"{item['id']} ({item['from']}): {_short(item['text'], 80)}" for item in reported[:limit])
    rest = [item["id"] for item in reported[limit:]]
    return ("Teammate-reported issues to account for in finish: put each ID in resolved_issues if fixed, "
            "otherwise in open_issues: " + shown + (f"; also {', '.join(rest)}" if rest else ""))


@dataclass
class VerificationReport:
    status: Literal["verified", "unverified"]
    hard_fails: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    declared_artifacts: list[str] = field(default_factory=list)
    declared_checks: list[str] = field(default_factory=list)
    open_issues: list[str] = field(default_factory=list)
    source: Literal["finish_tool", "text_fallback"] = "finish_tool"
    resolved_issues: list[str] = field(default_factory=list)
    review_findings: list[str] = field(default_factory=list)
    # Teammate-reported issues the finish neither resolved nor left open, and their hard fails.
    unaccounted_issues: list[dict] = field(default_factory=list)
    issue_fails: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "hard_fails": list(self.hard_fails),
            "warnings": list(self.warnings),
            "unknowns": list(self.unknowns),
            "declared_artifacts": list(self.declared_artifacts),
            "declared_checks": list(self.declared_checks),
            "open_issues": list(self.open_issues),
            "review_findings": list(self.review_findings),
            "source": self.source,
            "resolved_issues": list(self.resolved_issues),
            "unaccounted_issues": [item["id"] for item in self.unaccounted_issues],
        }

    def fact_summary(self) -> str:
        parts = [f"finish: {self.status}"]
        if self.hard_fails:
            parts.append("fails: " + _short("; ".join(self.hard_fails), 48))
        elif self.warnings:
            parts.append("warnings: " + _short("; ".join(self.warnings), 48))
        elif self.unknowns:
            parts.append("unknown: " + _short("; ".join(self.unknowns), 40))
        return " | ".join(parts)


def parse_finish_args(args: dict) -> tuple[dict | None, str | None]:
    """Validate finish tool arguments. Returns (parsed, error_message)."""
    summary = args.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None, "`finish` requires a non-empty `summary` string."
    parsed: dict = {"summary": summary.strip()}
    for key in ("artifacts", "checks", "open_issues", "resolved_issues", "review_findings"):
        raw = args.get(key)
        if raw is None:
            parsed[key] = []
            continue
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            return None, f"`finish` `{key}` must be a list of strings."
        parsed[key] = [x.strip() for x in raw if x.strip()]
    return parsed, None


def _norm_artifact_path(raw: str) -> str | None:
    path = raw.replace("\\", "/").strip()
    if path == "/workspace":
        return None
    if path.startswith("/workspace/"):
        path = path[len("/workspace/"):]
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/"):
        return None
    norm = posixpath.normpath(path)
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        return None
    return norm


def _workspace_root(runtime, agent_id: str) -> Path | None:
    if not hasattr(runtime, "create_sandbox"):
        return None
    try:
        return Path(runtime.create_sandbox(agent_id).workspace_dir).resolve()
    except Exception:
        return None


def verify_finish(
    *,
    runtime,
    agent_id: str,
    progress: TaskProgress,
    summary: str,
    artifacts: list[str],
    checks: list[str],
    open_issues: list[str],
    before_digest: dict | None = None,
    unmerged_branches: list[str] | None = None,
    source: Literal["finish_tool", "text_fallback"] = "finish_tool",
    reported_issues: list[dict] | None = None,
    resolved_issues: list[str] | None = None,
    review_findings: list[str] | None = None,
) -> VerificationReport:
    """Verify declared finish claims against observed TaskProgress and workspace state."""
    hard_fails: list[str] = []
    warnings: list[str] = []
    unknowns: list[str] = []

    norm_artifacts: list[str] = []
    seen_paths: set[str] = set()
    invalid_paths: list[str] = []
    for raw in artifacts:
        norm = _norm_artifact_path(raw)
        if norm is None:
            invalid_paths.append(raw)
        elif norm not in seen_paths:
            seen_paths.add(norm)
            norm_artifacts.append(norm)

    changed: set[str] | None = None
    deleted: set[str] = set()
    root = _workspace_root(runtime, agent_id)
    if root is not None:
        after_digest = workspace_digest(runtime, agent_id)
        if before_digest is not None and after_digest is not None:
            changed = {p for p in after_digest if before_digest.get(p) != after_digest[p]}
            deleted = set(before_digest.keys() - after_digest.keys())

    has_unresolved_failed_edit = bool(
        progress.unresolved_failed_edit_paths
        or (progress.failed_edits > 0 and not progress.successful_writes)
    )
    unresolved_paths = set(progress.unresolved_failed_edit_paths)

    if artifacts:
        for bad in invalid_paths:
            hard_fails.append(f"artifact path is invalid or outside workspace: {bad}")

        existing: list[tuple[str, Path]] = []
        if root is None:
            unknowns.append("workspace directory unavailable")
        else:
            for rel in norm_artifacts:
                target = (root / rel).resolve()
                if not target.is_relative_to(root) or not target.exists():
                    hard_fails.append(f"declared artifact does not exist: {rel}")
                elif target.is_dir():
                    warnings.append(f"declared artifact is a directory (list files): {rel}")
                elif target.is_file():
                    existing.append((rel, target))
                else:
                    hard_fails.append(f"declared artifact is not a regular file: {rel}")

            if changed is None:
                unknowns.append("workspace diff unavailable")
            else:
                no_recorded_work = (
                    not changed
                    and not deleted
                    and not progress.successful_writes
                    and not progress.had_delegate_or_merge
                )
                for rel, _ in existing:
                    if rel not in changed:
                        if rel in unresolved_paths:
                            hard_fails.append(
                                f"declared artifact unchanged after unresolved failed edit(s): {rel}"
                            )
                        elif no_recorded_work:
                            hard_fails.append(
                                "declared artifact unchanged with zero recorded writes, merges, or "
                                f"delegations: {rel}"
                            )

            # Syntax/truncation checks: hard fail only for files changed in this task; untouched -> warning.
            for rel, target in existing:
                try:
                    size = target.stat().st_size
                except OSError:
                    unknowns.append(f"could not stat {rel}")
                    continue
                if size > _MAX_INSPECT_BYTES:
                    unknowns.append(f"artifact too large to inspect: {rel}")
                    continue
                try:
                    text = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    unknowns.append(f"could not read {rel}")
                    continue
                changed_here = (rel in changed) if changed is not None else (rel in progress.successful_writes)
                bucket = hard_fails if changed_here else warnings
                suffix = target.suffix.lower()
                if suffix == ".py":
                    try:
                        ast.parse(text, filename=rel)
                    except SyntaxError as exc:
                        bucket.append(f"syntax error in {rel}: {exc.msg} (line {exc.lineno})")
                elif suffix == ".json":
                    try:
                        json.loads(text)
                    except json.JSONDecodeError as exc:
                        bucket.append(f"invalid JSON in {rel}: {exc.msg} (line {exc.lineno})")
                elif suffix in (".html", ".htm"):
                    lower = text.casefold()
                    if ("<html" in lower or "<!doctype" in lower) and "</html>" not in lower:
                        bucket.append(f"truncated HTML in {rel}: missing closing </html>")
                match = _PLACEHOLDER_RE.search(text)
                if match:
                    warnings.append(f"placeholder in {rel}")
    else:
        # B1: catch fabricated delivery via text_fallback or empty artifacts after unresolved failed edits.
        if source == "text_fallback" and has_unresolved_failed_edit:
            hard_fails.append(
                "unresolved failed edit(s) remain; fix them or call finish(...) with open_issues"
            )
        elif (has_unresolved_failed_edit
              and not progress.successful_writes
              and not progress.had_delegate_or_merge
              and not changed
              and not deleted):
            if not open_issues:
                hard_fails.append(
                    "unresolved failed edit(s) with no recorded writes, merges, or delegations and empty open_issues"
                )
            else:
                warnings.append("unresolved failed edit(s) with no recorded file changes")

    if checks and not progress.checks:
        warnings.append("declared checks listed but no run_tests/run_python calls were recorded")

    # Rule (d) & N1: run_tests after last edit governs hard fail; run_python failure is a warning.
    tests_check = progress.checks.get("run_tests")
    py_check = progress.checks.get("run_python")
    if tests_check is not None and not progress.edits_since_tests:
        # A tester whose run exposes a defect reports it in review_findings.
        if tests_check.last_ok is False and not open_issues and not review_findings:
            hard_fails.append(
                "last check (run_tests) failed after the latest edit and open_issues is empty"
            )
    if py_check is not None and not progress.edits_since_python and py_check.last_ok is False and not open_issues:
        warnings.append("last run_python failed after the latest edit")
    if progress.last_check and progress.edits_since_check:
        warnings.append(f"check results ({progress.last_check}) older than last edit")

    all_unmerged = sorted(set(unmerged_branches or ()) | set(progress.pending_merges))
    if all_unmerged:
        warnings.append(f"unmerged teammate branch(es): {', '.join(all_unmerged)}")

    # A teammate's check is only useful if its findings reach the delivery: each reported issue
    # must be named as fixed (resolved_issues) or as still open (open_issues).
    resolved_issues = list(resolved_issues or [])
    named = named_issue_ids([*resolved_issues, *open_issues])
    unaccounted = [item for item in reported_issues or () if item["id"] not in named]
    issue_fails = [
        f"teammate-reported issue {item['id']} ({item['from']}) not accounted for: {_short(item['text'], 160)}; "
        f"fix it and list it in resolved_issues, or list it in open_issues"
        for item in unaccounted
    ]
    hard_fails.extend(issue_fails)

    return VerificationReport(
        status="unverified" if hard_fails else "verified",
        hard_fails=hard_fails,
        warnings=warnings,
        unknowns=unknowns,
        declared_artifacts=norm_artifacts + invalid_paths,
        declared_checks=list(checks),
        open_issues=list(open_issues),
        review_findings=list(review_findings or ()),
        source=source,
        resolved_issues=resolved_issues,
        unaccounted_issues=unaccounted,
        issue_fails=issue_fails,
    )


def carry_unaccounted_issues(report: VerificationReport) -> list[str]:
    """When no further finish attempt is possible, keep unaccounted reported issues as open issues.

    Returns the added open-issue lines; the issue hard fails become a warning so they alone do not
    turn an otherwise verified delivery into a failed one.
    """
    if not report.unaccounted_issues:
        return []
    added = [f"{item['id']} (reported by {item['from']}, not addressed before delivery): {item['text']}"
             for item in report.unaccounted_issues]
    report.open_issues.extend(added)
    report.hard_fails = [fail for fail in report.hard_fails if fail not in report.issue_fails]
    report.warnings.append("teammate-reported issues carried into open_issues: "
                           + ", ".join(item["id"] for item in report.unaccounted_issues))
    report.status = "unverified" if report.hard_fails else "verified"
    report.unaccounted_issues, report.issue_fails = [], []
    return added


def format_rejection(report: VerificationReport) -> str:
    lines = ["Finish rejected — resolve these issues before calling `finish` again:"]
    lines.extend(f"- {item}" for item in report.hard_fails)
    if report.warnings:
        lines.append("Warnings:")
        lines.extend(f"- {item}" for item in report.warnings)
    return "\n".join(lines)
