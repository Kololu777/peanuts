"""Data models for GitHub PR CI inspection (stdlib only)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ST_SEQ_RE = re.compile(r"\x1b[PX^_][^\x1b]*\x1b\\")
_ANSI_TWO_BYTE_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC/DCS escape sequences, C0/C1 control chars, and Unicode bidi overrides."""
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_ST_SEQ_RE.sub("", cleaned)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_TWO_BYTE_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_AND_BIDI_RE.sub("", cleaned)


OverallCIStatus = Literal["passing", "failing", "pending", "none"]
CheckBucket = Literal["pass", "fail", "pending", "skipping", "cancel"]
CheckKind = Literal["check_run", "status_context"]
CIProvider = Literal["github_actions", "buildkite", "external"]


@dataclass(frozen=True)
class StepStatus:
    """Single step (GitHub Actions) or job (Buildkite) inside a CI check."""

    name: str
    status: str
    conclusion: str | None = None
    number: int | None = None
    started_at: str | None = None
    completed_at: str | None = None
    duration_seconds: float | None = None
    url: str | None = None

    @property
    def bucket(self) -> CheckBucket:
        return classify_check_bucket(self.status, self.conclusion)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "number": self.number,
            "status": self.status,
            "conclusion": self.conclusion,
            "bucket": self.bucket,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_seconds": self.duration_seconds,
            "url": self.url,
        }


@dataclass(frozen=True)
class Annotation:
    """Single Check Run annotation (file, line range, severity, message)."""

    path: str
    start_line: int | None
    end_line: int | None
    annotation_level: str
    message: str
    title: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "annotation_level": self.annotation_level,
            "title": self.title,
            "message": self.message,
        }


@dataclass(frozen=True)
class CheckItem:
    """Normalized CI check item (GitHub Actions CheckRun, Buildkite, or external StatusContext)."""

    name: str
    kind: CheckKind
    provider: CIProvider
    status: str
    conclusion: str | None = None
    bucket: CheckBucket = "pending"
    workflow_name: str | None = None
    workflow_path: str | None = None
    url: str | None = None
    run_id: int | None = None
    job_id: int | None = None
    started_at: str | None = None
    completed_at: str | None = None
    duration_seconds: float | None = None
    description: str | None = None
    steps: tuple[StepStatus, ...] = ()
    annotations: tuple[Annotation, ...] = ()
    log_excerpt: str | None = None
    external_hint: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "provider": self.provider,
            "workflow_name": self.workflow_name,
            "workflow_path": self.workflow_path,
            "status": self.status,
            "conclusion": self.conclusion,
            "bucket": self.bucket,
            "url": self.url,
            "run_id": self.run_id,
            "job_id": self.job_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_seconds": self.duration_seconds,
            "description": self.description,
            "steps": [s.to_dict() for s in self.steps],
            "annotations": [a.to_dict() for a in self.annotations],
            "log_excerpt": self.log_excerpt,
            "external_hint": self.external_hint,
        }


@dataclass(frozen=True)
class PRSummary:
    """Minimal Pull Request metadata associated with a CI report."""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool
    base_ref: str
    head_ref: str
    head_sha: str
    author: str
    repository: str

    def to_dict(self) -> dict[str, object]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "state": self.state,
            "is_draft": self.is_draft,
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "author": self.author,
            "repository": self.repository,
        }


@dataclass(frozen=True)
class CIReport:
    """Complete CI status report for a single Pull Request."""

    pr: PRSummary
    overall: OverallCIStatus
    counts: dict[str, int]
    checks: tuple[CheckItem, ...]
    collected_at: str
    warnings: tuple[str, ...] = ()

    @property
    def workflow_paths(self) -> tuple[str, ...]:
        seen: list[str] = []
        for chk in self.checks:
            if chk.workflow_path and chk.workflow_path not in seen:
                seen.append(chk.workflow_path)
        return tuple(seen)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "collected_at": self.collected_at,
            "pr": self.pr.to_dict(),
            "overall": self.overall,
            "counts": dict(self.counts),
            "workflow_paths": list(self.workflow_paths),
            "checks": [c.to_dict() for c in self.checks],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class PRListEntry:
    """Compact CI summary for one PR in `list` output."""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool
    head_ref: str
    head_sha: str
    author: str
    overall: OverallCIStatus
    counts: dict[str, int] = field(default_factory=dict)
    failing_checks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "state": self.state,
            "is_draft": self.is_draft,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "author": self.author,
            "overall": self.overall,
            "counts": dict(self.counts),
            "failing_checks": list(self.failing_checks),
        }


def classify_check_bucket(status: str | None, conclusion: str | None) -> CheckBucket:
    """Normalize GitHub / Buildkite status & conclusion into a 5-state bucket."""
    st = (status or "").strip().lower()
    conc = (conclusion or "").strip().lower()

    if conc in ("success", "passed"):
        return "pass"
    if conc in ("failure", "failed", "error", "timed_out", "action_required", "startup_failure", "stale", "broken"):
        return "fail"
    if conc in ("cancelled", "canceled"):
        return "cancel"
    if conc in ("skipped", "neutral", "soft_failed", "not_run"):
        return "skipping"

    if st in ("success", "passed"):
        return "pass"
    if st in ("failure", "failed", "error", "timed_out", "action_required", "broken"):
        return "fail"
    if st in ("cancelled", "canceled"):
        return "cancel"
    if st in ("skipped", "neutral"):
        return "skipping"
    if st == "completed":
        # A completed check with missing/unknown conclusion must not stay stuck in pending forever.
        return "fail"

    # queued / in_progress / waiting / pending / requested / running / scheduled / assigned / expected
    return "pending"


def compute_counts(checks: tuple[CheckItem, ...]) -> dict[str, int]:
    """Count checks per bucket."""
    counts: dict[str, int] = {
        "pass": 0,
        "fail": 0,
        "pending": 0,
        "skipping": 0,
        "cancel": 0,
        "total": len(checks),
    }
    for chk in checks:
        counts[chk.bucket] = counts.get(chk.bucket, 0) + 1
    return counts


def compute_overall_status(checks: tuple[CheckItem, ...]) -> OverallCIStatus:
    """Compute overall PR CI status with priority: failing > pending > passing > none."""
    if not checks:
        return "none"
    buckets = {c.bucket for c in checks}
    if "fail" in buckets or "cancel" in buckets:
        return "failing"
    if "pending" in buckets:
        return "pending"
    return "passing"
