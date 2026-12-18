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
            "that exist in the workspace and checks you actually ran. List any failing checks, "
            "limitations, or unverified requirements in `open_issues`."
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
                    "description": "Known gaps, failing checks, or limitations; [] if none.",
                },
            },
            "required": ["summary", "artifacts", "checks", "open_issues"],
        },
    },
}

_PLACEHOLDER_RE = re.compile(
    r"\bTODO\b|\bFIXME\b|GOES\s+HERE|lorem\s+ipsum|\[insert\b",
    re.I,
)
_MAX_INSPECT_BYTES = 2 * 1024 * 1024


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

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "hard_fails": list(self.hard_fails),
            "warnings": list(self.warnings),
            "unknowns": list(self.unknowns),
            "declared_artifacts": list(self.declared_artifacts),
            "declared_checks": list(self.declared_checks),
            "open_issues": list(self.open_issues),
            "source": self.source,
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
    for key in ("artifacts", "checks", "open_issues"):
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

    if artifacts:
        root = _workspace_root(runtime, agent_id)
        for bad in invalid_paths:
            hard_fails.append(f"artifact path is invalid or outside workspace: {bad}")

        existing: list[tuple[str, Path]] = []
        if root is None:
            unknowns.append("workspace directory unavailable")
        else:
            for rel in norm_artifacts:
                target = (root / rel).resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    hard_fails.append(f"declared artifact does not exist: {rel}")
                else:
                    existing.append((rel, target))

            # Rule (b): declared artifact unchanged AND zero recorded work in this task.
            after_digest = workspace_digest(runtime, agent_id)
            if before_digest is None or after_digest is None:
                unknowns.append("workspace diff unavailable")
            else:
                changed = {p for p in after_digest if before_digest.get(p) != after_digest[p]}
                unchanged_declared = [p for p in norm_artifacts if p not in changed]
                if (unchanged_declared and not changed
                        and not progress.successful_writes
                        and not progress.had_delegate_or_merge):
                    hard_fails.append(
                        "declared artifact(s) unchanged with zero recorded writes, merges, or "
                        f"delegations: {', '.join(unchanged_declared)}"
                    )

            # Rule (c) syntax/truncation & placeholder warnings on existing declared artifacts.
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
                suffix = target.suffix.lower()
                if suffix == ".py":
                    try:
                        ast.parse(text, filename=rel)
                    except SyntaxError as exc:
                        hard_fails.append(f"syntax error in {rel}: {exc.msg} (line {exc.lineno})")
                elif suffix == ".json":
                    try:
                        json.loads(text)
                    except json.JSONDecodeError as exc:
                        hard_fails.append(f"invalid JSON in {rel}: {exc.msg} (line {exc.lineno})")
                elif suffix in (".html", ".htm"):
                    if "</html>" not in text.casefold():
                        hard_fails.append(f"truncated HTML in {rel}: missing closing </html>")
                match = _PLACEHOLDER_RE.search(text)
                if match:
                    warnings.append(f"placeholder in {rel}")

    # Rule (d): last check after last edit failed and open_issues is empty.
    if progress.last_check:
        last_check_obj = progress.checks.get(progress.last_check)
        if progress.edits_since_check:
            warnings.append(f"check results ({progress.last_check}) older than last edit")
        elif last_check_obj is not None and last_check_obj.last_ok is False and not open_issues:
            hard_fails.append(
                f"last check ({progress.last_check}) failed after the latest edit and open_issues is empty"
            )

    if unmerged_branches:
        warnings.append(f"unmerged teammate branch(es): {', '.join(sorted(set(unmerged_branches)))}")

    return VerificationReport(
        status="unverified" if hard_fails else "verified",
        hard_fails=hard_fails,
        warnings=warnings,
        unknowns=unknowns,
        declared_artifacts=norm_artifacts + invalid_paths,
        declared_checks=list(checks),
        open_issues=list(open_issues),
        source=source,
    )


def format_rejection(report: VerificationReport) -> str:
    lines = ["Finish rejected — resolve these issues before calling `finish` again:"]
    lines.extend(f"- {item}" for item in report.hard_fails)
    if report.warnings:
        lines.append("Warnings:")
        lines.extend(f"- {item}" for item in report.warnings)
    return "\n".join(lines)
