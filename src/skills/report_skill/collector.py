"""Zero-dependency git workspace fact collector for `report-skill` (stdlib only)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DepthTier = Literal["compact", "standard", "deep"]

_MAX_UNTRACKED_BYTES = 1024 * 1024  # 1 MiB cap per untracked file when counting lines


@dataclass(frozen=True)
class ChangedFileStat:
    """Per-file change summary."""

    path: str
    status: str  # "modified", "added", "deleted", "renamed", "untracked"
    added_lines: int
    deleted_lines: int
    area: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "status": self.status,
            "added_lines": self.added_lines,
            "deleted_lines": self.deleted_lines,
            "area": self.area,
        }


@dataclass(frozen=True)
class WorkspaceFacts:
    """Observed workspace & git facts used to ground a work report."""

    cwd: str
    project: str
    is_git_repo: bool
    branch: str
    head_sha: str
    base_ref: str
    changed_files: int
    added_lines: int
    deleted_lines: int
    total_lines: int
    depth_tier: DepthTier
    areas: dict[str, list[str]]
    files: tuple[ChangedFileStat, ...]
    recent_commits: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "cwd": self.cwd,
            "project": self.project,
            "is_git_repo": self.is_git_repo,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "base_ref": self.base_ref,
            "changed_files": self.changed_files,
            "added_lines": self.added_lines,
            "deleted_lines": self.deleted_lines,
            "total_lines": self.total_lines,
            "depth_tier": self.depth_tier,
            "areas": self.areas,
            "files": [f.to_dict() for f in self.files],
            "recent_commits": list(self.recent_commits),
        }


def _run_git(args: list[str], cwd: Path) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout


def _classify_area(rel_path: str) -> str:
    parts = [p for p in Path(rel_path).parts if p not in (".", "")]
    if len(parts) <= 1:
        return "(root)"
    if len(parts) == 2:
        return parts[0]
    if parts[0] in ("src", "tests", "docs", "packages", "apps") and len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    return f"{parts[0]}/{parts[1]}"


def _count_text_lines(path: Path) -> int:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_UNTRACKED_BYTES:
            return 0
        raw = path.read_bytes()
    except OSError:
        return 0
    if b"\x00" in raw[:4096]:
        return 0
    if not raw:
        return 0
    return raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1)


def choose_depth_tier(*, changed_files: int, total_lines: int) -> DepthTier:
    """Choose adaptive report depth (`compact`, `standard`, or `deep`) from diff scale."""
    if changed_files <= 3 and total_lines <= 120:
        return "compact"
    if changed_files > 12 or total_lines > 800:
        return "deep"
    return "standard"


def _parse_numstat(stdout: str) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        raw_add, raw_del, raw_path = parts[0], parts[1], parts[-1]
        added = int(raw_add) if raw_add.isdigit() else 0
        deleted = int(raw_del) if raw_del.isdigit() else 0
        # Handle git rename syntax like "old => new" or "prefix/{old => new}/suffix"
        path = raw_path.strip()
        prev_add, prev_del = stats.get(path, (0, 0))
        stats[path] = (prev_add + added, prev_del + deleted)
    return stats


def _parse_name_status(stdout: str) -> dict[str, str]:
    statuses: dict[str, str] = {}
    code_map = {
        "A": "added",
        "M": "modified",
        "D": "deleted",
        "R": "renamed",
        "C": "added",
        "T": "modified",
    }
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0][:1].upper()
        path = parts[-1].strip()
        statuses[path] = code_map.get(code, "modified")
    return statuses


def collect_workspace_facts(
    cwd: Path | None = None,
    *,
    base_ref: str | None = None,
    include_untracked: bool = True,
) -> WorkspaceFacts:
    """Inspect the git workspace and return structured facts for `report-skill`."""
    resolved_cwd = (cwd or Path.cwd()).expanduser().resolve()
    project_name = resolved_cwd.name

    rc, top_out = _run_git(["rev-parse", "--show-toplevel"], resolved_cwd)
    if rc != 0 or not top_out.strip():
        return WorkspaceFacts(
            cwd=str(resolved_cwd),
            project=project_name,
            is_git_repo=False,
            branch="",
            head_sha="",
            base_ref=base_ref or "",
            changed_files=0,
            added_lines=0,
            deleted_lines=0,
            total_lines=0,
            depth_tier="compact",
            areas={},
            files=(),
            recent_commits=(),
        )

    repo_root = Path(top_out.strip()).resolve()
    project_name = repo_root.name

    _, branch_out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    branch = branch_out.strip()
    head_rc, head_out = _run_git(["rev-parse", "--short", "HEAD"], repo_root)
    has_head = head_rc == 0 and bool(head_out.strip())
    head_sha = head_out.strip() if has_head else ""

    effective_base = base_ref.strip() if base_ref and base_ref.strip() else ("HEAD" if has_head else "")

    diff_args = ["diff", "--numstat"]
    name_status_args = ["diff", "--name-status"]
    if effective_base:
        diff_args.append(effective_base)
        name_status_args.append(effective_base)
    else:
        diff_args.append("--cached")
        name_status_args.append("--cached")

    _, numstat_out = _run_git(diff_args, repo_root)
    _, status_out = _run_git(name_status_args, repo_root)

    numstats = _parse_numstat(numstat_out)
    statuses = _parse_name_status(status_out)

    file_records: dict[str, ChangedFileStat] = {}
    all_paths = sorted(set(numstats.keys()) | set(statuses.keys()))
    for rel_path in all_paths:
        added, deleted = numstats.get(rel_path, (0, 0))
        status = statuses.get(rel_path, "modified")
        file_records[rel_path] = ChangedFileStat(
            path=rel_path,
            status=status,
            added_lines=added,
            deleted_lines=deleted,
            area=_classify_area(rel_path),
        )

    if include_untracked:
        u_rc, untracked_out = _run_git(["ls-files", "--others", "--exclude-standard"], repo_root)
        if u_rc == 0:
            for line in untracked_out.splitlines():
                rel_path = line.strip()
                if not rel_path or rel_path in file_records:
                    continue
                added = _count_text_lines(repo_root / rel_path)
                file_records[rel_path] = ChangedFileStat(
                    path=rel_path,
                    status="untracked",
                    added_lines=added,
                    deleted_lines=0,
                    area=_classify_area(rel_path),
                )

    ordered_files = tuple(file_records[p] for p in sorted(file_records.keys()))
    total_added = sum(f.added_lines for f in ordered_files)
    total_deleted = sum(f.deleted_lines for f in ordered_files)
    total_lines = total_added + total_deleted

    areas: dict[str, list[str]] = {}
    for f in ordered_files:
        areas.setdefault(f.area, []).append(f.path)

    commits: tuple[str, ...] = ()
    if has_head:
        log_rc, log_out = _run_git(["log", "-n", "5", "--oneline"], repo_root)
        if log_rc == 0:
            commits = tuple(line.strip() for line in log_out.splitlines() if line.strip())

    depth = choose_depth_tier(changed_files=len(ordered_files), total_lines=total_lines)

    return WorkspaceFacts(
        cwd=str(resolved_cwd),
        project=project_name,
        is_git_repo=True,
        branch=branch,
        head_sha=head_sha,
        base_ref=effective_base,
        changed_files=len(ordered_files),
        added_lines=total_added,
        deleted_lines=total_deleted,
        total_lines=total_lines,
        depth_tier=depth,
        areas=areas,
        files=ordered_files,
        recent_commits=commits,
    )


def format_facts_markdown(facts: WorkspaceFacts) -> str:
    """Render collected WorkspaceFacts as a concise Markdown summary."""
    lines = [
        f"# Workspace Facts (`{facts.project}`)",
        "",
        f"- **Git repo**: `{facts.is_git_repo}` (branch: `{facts.branch or '-'}`, HEAD: `{facts.head_sha or '-'}`, base: `{facts.base_ref or '-'}`)",
        f"- **Changed files**: `{facts.changed_files}` (`+{facts.added_lines}` / `-{facts.deleted_lines}`, total `{facts.total_lines}` lines)",
        f"- **Recommended depth**: `{facts.depth_tier}`",
    ]
    if facts.areas:
        lines.extend(["", "## Areas", ""])
        for area, paths in sorted(facts.areas.items()):
            lines.append(f"- **{area}** ({len(paths)} files): " + ", ".join(f"`{p}`" for p in paths[:8]))
    if facts.recent_commits:
        lines.extend(["", "## Recent Commits", ""])
        for c in facts.recent_commits:
            lines.append(f"- `{c}`")
    return "\n".join(lines)
