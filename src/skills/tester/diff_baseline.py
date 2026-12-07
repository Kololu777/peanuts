"""Git diff coverage calculation (`--diff`) and persistent coverage baseline comparison (`±X.XX%`)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import BASELINE_SCHEMA_VERSION
from .config import get_state_dir, validate_identifier
from .models import (
    BaselineComparison,
    BaselineSnapshot,
    ConfigError,
    CoverageReport,
    DiffCoverageSummary,
    FileCoverageEntry,
    FileRegression,
    FormatError,
    format_line_ranges,
)

_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@~^][A-Za-z0-9._/@~^-]{0,255}$")
_DIFF_PLUS_FILE_RE = re.compile(r"^\+\+\+\s+(?:b/)?(?P<path>.+)$")
_DIFF_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(?P<start>\d+)(?:,(?P<count>\d+))?\s+@@")


def validate_git_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or "\x00" in cleaned or not _SAFE_GIT_REF_RE.match(cleaned):
        raise ConfigError(f"Invalid git base reference: {ref!r}")
    return cleaned


def resolve_git_head_sha(root: Path) -> str | None:
    """Best-effort short/full git HEAD commit SHA for `root` (returns None outside git repos)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if sha else None


def parse_unified_zero_diff(diff_text: str) -> dict[str, set[int]]:
    """Extract 1-based added/modified line numbers per root-relative POSIX path from `git diff --unified=0`."""
    changed: dict[str, set[int]] = {}
    current_path: str | None = None

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            if raw_line.strip() == "+++ /dev/null":
                current_path = None
                continue
            m_file = _DIFF_PLUS_FILE_RE.match(raw_line)
            if m_file:
                p = m_file.group("path").strip().strip('"').replace("\\", "/")
                while p.startswith("./"):
                    p = p[2:]
                current_path = p
                if current_path:
                    changed.setdefault(current_path, set())
            else:
                current_path = None
            continue

        if current_path is not None and raw_line.startswith("@@ "):
            m_hunk = _DIFF_HUNK_RE.match(raw_line)
            if not m_hunk:
                continue
            start = int(m_hunk.group("start"))
            count_raw = m_hunk.group("count")
            count = 1 if count_raw is None else int(count_raw)
            if count <= 0:
                continue
            line_set = changed.setdefault(current_path, set())
            for ln in range(start, start + count):
                if ln > 0:
                    line_set.add(ln)

    return changed


def collect_git_diff_added_lines(root: Path, base_ref: str) -> dict[str, set[int]]:
    """Run `git diff --unified=0` against `merge-base(base_ref, HEAD)` (or an explicit `base...head` range)."""
    clean_ref = validate_git_ref(base_ref)

    diff_target = clean_ref
    if ".." not in clean_ref:
        try:
            mb_proc = subprocess.run(
                ["git", "merge-base", clean_ref, "HEAD"],
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if mb_proc.returncode == 0 and mb_proc.stdout.strip():
                diff_target = mb_proc.stdout.strip().splitlines()[0].strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ConfigError(f"Failed to invoke git for --diff {clean_ref!r}: {exc}") from exc

    try:
        diff_proc = subprocess.run(
            ["git", "diff", "--unified=0", "--no-color", "--no-ext-diff", diff_target, "--"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"Failed to compute git diff against {clean_ref!r}: {exc}") from exc

    if diff_proc.returncode != 0:
        err = diff_proc.stderr.strip() or f"git diff exited with {diff_proc.returncode}"
        raise ConfigError(f"git diff failed for base {clean_ref!r}: {err}")

    return parse_unified_zero_diff(diff_proc.stdout)


def apply_diff_coverage(
    coverage: CoverageReport,
    *,
    base_ref: str,
    diff_lines_by_file: dict[str, set[int]],
) -> CoverageReport:
    """Annotate `CoverageReport` with per-file and aggregate diff coverage against `base_ref`."""
    updated_files: list[FileCoverageEntry] = []
    measured_files = 0
    total_diff_cov = 0
    total_diff_val = 0
    files_with_missing = 0

    for fc in coverage.files:
        added_set = diff_lines_by_file.get(fc.path)
        if added_set is None:
            updated_files.append(
                replace(
                    fc,
                    diff_added_lines=None,
                    diff_covered_lines=None,
                    diff_missing_lines=(),
                    diff_missing_ranges=None,
                    diff_line_rate=None,
                )
            )
            continue

        measured_files += 1
        cov_set = set(fc.covered_lines)
        miss_set = set(fc.missing_lines)
        exec_changed = sorted(added_set & (cov_set | miss_set))
        d_cov = [ln for ln in exec_changed if ln in cov_set]
        d_miss = tuple(ln for ln in exec_changed if ln in miss_set)
        d_val = len(exec_changed)
        d_rate = round((len(d_cov) / d_val) * 100.0, 2) if d_val > 0 else 100.0

        total_diff_cov += len(d_cov)
        total_diff_val += d_val
        if d_miss:
            files_with_missing += 1

        updated_files.append(
            replace(
                fc,
                diff_added_lines=d_val,
                diff_covered_lines=len(d_cov),
                diff_missing_lines=d_miss,
                diff_missing_ranges=format_line_ranges(d_miss),
                diff_line_rate=d_rate,
            )
        )

    overall_diff_rate = round((total_diff_cov / total_diff_val) * 100.0, 2) if total_diff_val > 0 else 100.0
    diff_summary = DiffCoverageSummary(
        base_ref=base_ref,
        changed_files_total=len(diff_lines_by_file),
        measured_files=measured_files,
        lines_covered=total_diff_cov,
        lines_valid=total_diff_val,
        line_rate=overall_diff_rate,
        files_with_missing=files_with_missing,
    )
    return replace(coverage, files=tuple(updated_files), diff=diff_summary)


def evaluate_coverage_thresholds(
    coverage: CoverageReport,
    *,
    fail_under: float | None,
    diff_fail_under: float | None,
) -> CoverageReport:
    """Apply `fail_under` and `diff_fail_under` gates to `CoverageReport`."""
    failed = False
    if fail_under is not None and coverage.line_rate + 1e-9 < fail_under:
        failed = True
    if diff_fail_under is not None and coverage.diff is not None and coverage.diff.line_rate + 1e-9 < diff_fail_under:
        failed = True
    return replace(
        coverage,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        threshold_failed=failed,
    )


# ---------------------------------------------------------------------------
# Repo-scoped Baseline Store & Comparison
# ---------------------------------------------------------------------------


def _repo_hash(root: Path) -> str:
    return hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]


def _baseline_dir(root: Path, *, state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else get_state_dir()
    return base / "baselines" / _repo_hash(root)


def _baseline_path(root: Path, name: str, *, state_dir: Path | None = None) -> Path:
    validate_identifier(name, "baseline name", "CLI")
    return _baseline_dir(root, state_dir=state_dir) / f"{name}.json"


def save_baseline(
    coverage: CoverageReport,
    *,
    root: Path,
    name: str = "main",
    commit_sha: str | None = None,
    state_dir: Path | None = None,
) -> tuple[Path, BaselineSnapshot]:
    """Atomically save a repo-scoped coverage baseline (e.g. `main`)."""
    target = _baseline_path(root, name, state_dir=state_dir)
    snapshot = BaselineSnapshot(
        schema_version=BASELINE_SCHEMA_VERSION,
        name=name,
        root=str(root.resolve()),
        commit_sha=commit_sha if commit_sha is not None else resolve_git_head_sha(root),
        created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        lines_covered=coverage.lines_covered,
        lines_valid=coverage.lines_valid,
        line_rate=coverage.line_rate,
        branches_covered=coverage.branches_covered,
        branches_valid=coverage.branches_valid,
        branch_rate=coverage.branch_rate,
        files={fc.path: fc.line_rate for fc in coverage.files},
    )
    payload = json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2) + "\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-base-", suffix=".json", dir=str(target.parent))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise FormatError(f"Failed to save baseline {name!r} to {target}: {exc}") from exc
    return target, snapshot


def load_baseline(
    *,
    root: Path,
    name: str = "main",
    state_dir: Path | None = None,
) -> BaselineSnapshot:
    """Load a named repo-scoped coverage baseline."""
    target = _baseline_path(root, name, state_dir=state_dir)
    if not target.is_file():
        raise FormatError(
            f"Baseline {name!r} not found for {root} (expected {target}). "
            f"Save one first via `pter coverage --save-baseline {name}` or `pter baseline save {name}`."
        )
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise FormatError(f"Failed to read baseline {target}: {exc}") from exc
    snap = BaselineSnapshot.from_dict(data)
    if Path(snap.root).resolve() != root.resolve():
        raise FormatError(f"Baseline {target} belongs to a different root ({snap.root})")
    return snap


def list_baselines(*, root: Path, state_dir: Path | None = None) -> list[BaselineSnapshot]:
    bdir = _baseline_dir(root, state_dir=state_dir)
    if not bdir.is_dir():
        return []
    items: list[BaselineSnapshot] = []
    for p in sorted(bdir.glob("*.json")):
        if p.name.startswith("."):
            continue
        try:
            snap = BaselineSnapshot.from_dict(json.loads(p.read_text(encoding="utf-8")))
            if Path(snap.root).resolve() == root.resolve():
                items.append(snap)
        except Exception:
            continue
    return items


def delete_baseline(*, root: Path, name: str, state_dir: Path | None = None) -> tuple[Path, bool]:
    target = _baseline_path(root, name, state_dir=state_dir)
    if not target.is_file():
        return target, False
    try:
        target.unlink()
    except OSError as exc:
        raise FormatError(f"Failed to delete baseline {target}: {exc}") from exc
    return target, True


def compare_with_baseline(
    coverage: CoverageReport,
    baseline: BaselineSnapshot,
    *,
    max_regressions: int = 15,
) -> CoverageReport:
    """Attach `BaselineComparison` (`±X.XX%` line & branch delta + regressed files) to `coverage`."""
    line_delta = round(coverage.line_rate - baseline.line_rate, 2)
    branch_delta: float | None = None
    if coverage.branch_rate is not None and baseline.branch_rate is not None:
        branch_delta = round(coverage.branch_rate - baseline.branch_rate, 2)

    regressions: list[FileRegression] = []
    for fc in coverage.files:
        base_f = baseline.files.get(fc.path)
        if base_f is None:
            continue
        delta = round(fc.line_rate - base_f, 2)
        if delta < 0.0:
            regressions.append(
                FileRegression(
                    path=fc.path,
                    base_line_rate=base_f,
                    current_line_rate=fc.line_rate,
                    delta=delta,
                )
            )
    regressions.sort(key=lambda r: (r.delta, r.path))
    cmp_obj = BaselineComparison(
        name=baseline.name,
        base_commit=baseline.commit_sha,
        base_created_at=baseline.created_at,
        base_line_rate=baseline.line_rate,
        line_rate_delta=line_delta,
        base_branch_rate=baseline.branch_rate,
        branch_rate_delta=branch_delta,
        regressed_files=tuple(regressions[:max_regressions]),
    )
    return replace(coverage, baseline=cmp_obj)
