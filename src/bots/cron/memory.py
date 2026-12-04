"""Per-job persistent memory and run-log storage for the cron bot (stdlib only)."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol


class _RunSummary(Protocol):
    @property
    def job_name(self) -> str: ...

    @property
    def scheduled_for(self) -> datetime: ...

    @property
    def started_at(self) -> datetime: ...

    @property
    def finished_at(self) -> datetime: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdout(self) -> str: ...

    @property
    def stderr(self) -> str: ...

    @property
    def timed_out(self) -> bool: ...

    @property
    def error(self) -> str | None: ...

    @property
    def succeeded(self) -> bool: ...


@dataclass(frozen=True)
class JobMemoryPaths:
    """Resolved filesystem paths for a single job's memory and run logs."""

    root: Path
    memory_file: Path
    latest_file: Path
    runs_dir: Path


def _format_run_markdown(result: _RunSummary) -> str:
    if result.succeeded:
        status = "ok"
    elif result.timed_out:
        status = "timeout"
    elif result.error is not None:
        status = "error"
    else:
        status = "failed"

    duration = (result.finished_at - result.started_at).total_seconds()
    lines = [
        f"# Run: {result.job_name}",
        "",
        f"- **Status**: {status}",
        f"- **Return code**: {result.returncode if result.returncode is not None else 'N/A'}",
        f"- **Scheduled for**: {result.scheduled_for.isoformat()}",
        f"- **Started at**: {result.started_at.isoformat()}",
        f"- **Finished at**: {result.finished_at.isoformat()}",
        f"- **Duration**: {duration:.3f}s",
    ]
    if result.error is not None:
        lines.append(f"- **Error**: {result.error}")

    stdout_body = result.stdout.rstrip("\n")
    stderr_body = result.stderr.rstrip("\n")

    lines.extend(["", "## stdout", ""])
    if stdout_body:
        fence = "````" if "```" in stdout_body else "```"
        lines.extend([f"{fence}text", stdout_body, fence])
    else:
        lines.append("_(empty)_")

    lines.extend(["", "## stderr", ""])
    if stderr_body:
        fence = "````" if "```" in stderr_body else "```"
        lines.extend([f"{fence}text", stderr_body, fence])
    else:
        lines.append("_(empty)_")

    lines.append("")
    return "\n".join(lines)


class JobMemoryStore:
    """Manages `memory/<job-name>/{MEMORY.md,latest.md,runs/*.md}` on disk.

    Missing memory directories or manually deleted `MEMORY.md` files are treated as
    normal (fresh-start) state and recreated cleanly when the job next runs.
    """

    def __init__(self, base_dir: Path, *, max_run_logs: int = 30) -> None:
        self.base_dir = base_dir
        self.max_run_logs = max_run_logs

    def paths_for(self, job_name: str) -> JobMemoryPaths:
        root = self.base_dir / job_name
        return JobMemoryPaths(
            root=root,
            memory_file=root / "MEMORY.md",
            latest_file=root / "latest.md",
            runs_dir=root / "runs",
        )

    def prepare_job(self, job_name: str) -> JobMemoryPaths:
        """Ensure job memory directory and `MEMORY.md` exist before a run.

        If the user deleted `memory/<job-name>` or `MEMORY.md` to reset memory,
        a fresh empty `MEMORY.md` is created cleanly without error.
        """
        paths = self.paths_for(job_name)
        paths.runs_dir.mkdir(parents=True, exist_ok=True)
        if not paths.memory_file.exists():
            paths.memory_file.write_text(f"# Memory: {job_name}\n\n", encoding="utf-8")
        return paths

    def record_run(self, job_name: str, result: _RunSummary) -> Path:
        """Write a timestamped run log under `runs/`, update `latest.md`, and rotate old logs."""
        paths = self.paths_for(job_name)
        paths.runs_dir.mkdir(parents=True, exist_ok=True)

        stamp = result.started_at.strftime("%Y-%m-%dT%H-%M-%S")
        run_path = paths.runs_dir / f"{stamp}.md"
        suffix = 2
        while run_path.exists():
            run_path = paths.runs_dir / f"{stamp}-{suffix}.md"
            suffix += 1

        content = _format_run_markdown(result)
        run_path.write_text(content, encoding="utf-8")
        paths.latest_file.write_text(content, encoding="utf-8")

        if self.max_run_logs > 0:
            self._rotate_runs(paths.runs_dir)

        return run_path

    def _rotate_runs(self, runs_dir: Path) -> None:
        log_files = sorted(p for p in runs_dir.iterdir() if p.is_file() and p.suffix == ".md")
        excess = len(log_files) - self.max_run_logs
        if excess > 0:
            for old_file in log_files[:excess]:
                old_file.unlink(missing_ok=True)

    def find_orphan_dirs(self, active_job_names: set[str]) -> list[Path]:
        """Return job memory directories not matching any currently configured job."""
        if not self.base_dir.is_dir():
            return []
        orphans: list[Path] = []
        for entry in sorted(self.base_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if entry.name not in active_job_names:
                orphans.append(entry)
        return orphans

    def clean_orphans(self, active_job_names: set[str], *, dry_run: bool = False) -> list[Path]:
        """Delete memory directories belonging to removed jobs."""
        orphans = self.find_orphan_dirs(active_job_names)
        if not dry_run:
            for orphan in orphans:
                shutil.rmtree(orphan, ignore_errors=True)
        return orphans

    def clean_job(self, job_name: str, *, dry_run: bool = False) -> bool:
        """Delete a single job's memory directory (returns False if already absent)."""
        target = self.paths_for(job_name).root
        if not target.exists():
            return False
        if not dry_run:
            shutil.rmtree(target, ignore_errors=True)
        return True
