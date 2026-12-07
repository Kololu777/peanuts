"""DAG job executor, log capture, container cleanup, and Markdown formatter for `skills.local_ci` (stdlib only)."""

from __future__ import annotations

import concurrent.futures
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from skills.local_ci.config import JobSpec, LocalCIConfig, is_path_inside
from skills.local_ci.coverage_parser import MAX_COVERAGE_XML_BYTES, CoverageParseError, parse_cobertura_coverage_xml
from skills.local_ci.github_reporter import (
    CommitState,
    GHStatusRunner,
    format_pr_comment_markdown,
    post_commit_status,
    upsert_pr_comment,
    verify_github_pr_trigger,
)
from skills.local_ci.models import (
    VALID_FULL_SHA_RE,
    CheckoutMode,
    CoverageSummary,
    GitHubTriggerContext,
    JobResult,
    OverallRunStatus,
    RunSummary,
    evaluate_trigger_security,
    is_valid_repo_slug,
)
from skills.local_ci.sandbox import (
    PreparedCommand,
    _git_env,
    build_docker_command,
    build_vm_command,
    cleanup_source_directory,
    prepare_source_directory,
)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ST_SEQ_RE = re.compile(r"\x1b[PX^_][^\x1b]*\x1b\\")
_ANSI_TWO_BYTE_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
MAX_JOB_OUTPUT_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap on captured output in memory


class LocalCIRunError(RuntimeError):
    """Raised when a CI run cannot start (e.g., security rejection or unknown job filter)."""


@dataclass(frozen=True)
class ExecOutcome:
    """Raw outcome of executing a `PreparedCommand`."""

    returncode: int | None
    output: str
    timed_out: bool = False
    error: str | None = None


CommandExecutor = Callable[[PreparedCommand, float], ExecOutcome]


def _force_remove_docker_container(container_name: str, env: Mapping[str, str]) -> None:
    """Best-effort `docker rm -f` so timed-out or interrupted containers never remain orphaned."""
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


class _BoundedByteBuffer:
    """Memory-bounded head+tail output buffer so noisy sandboxes cannot OOM the host."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max(2, max_bytes)
        self._half = self._max_bytes // 2
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = 0
        self._lock = threading.Lock()

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            if len(self._head) < self._half:
                need = self._half - len(self._head)
                self._head.extend(chunk[:need])
                chunk = chunk[need:]
            if chunk:
                if len(chunk) >= self._half:
                    self._dropped += len(self._tail) + (len(chunk) - self._half)
                    self._tail = bytearray(chunk[-self._half :])
                else:
                    self._tail.extend(chunk)
                    overflow = len(self._tail) - self._half
                    if overflow > 0:
                        self._dropped += overflow
                        del self._tail[:overflow]

    def to_text(self) -> str:
        with self._lock:
            if self._dropped > 0:
                return (
                    bytes(self._head).decode("utf-8", errors="replace")
                    + f"\n... ({self._dropped} bytes truncated) ...\n"
                    + bytes(self._tail).decode("utf-8", errors="replace")
                )
            return (bytes(self._head) + bytes(self._tail)).decode("utf-8", errors="replace")


def _cleanup_prepared_files(prepared: PreparedCommand) -> None:
    for p in prepared.cleanup_paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _defer_termination_signals(*, enabled: bool) -> Generator[None]:
    """Block (defer, NEVER discard) SIGTERM and SIGINT during critical status reporting (F-05).

    Using `pthread_sigmask(SIG_BLOCK, {SIGTERM, SIGINT})` holds any arriving signal pending in
    the kernel until the `finally` block restores the mask — so terminal status updates cannot
    be interrupted or overwritten (`success -> error`), yet a single SIGTERM/SIGINT still
    terminates the runner immediately afterwards without starting subsequent jobs.
    """
    if not enabled or not hasattr(signal, "pthread_sigmask"):
        yield
        return
    sigs = {signal.SIGTERM, signal.SIGINT}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)


def default_command_executor(prepared: PreparedCommand, timeout: float) -> ExecOutcome:
    """Execute a prepared sandbox command with bounded streaming capture and container/PGID cleanup."""
    try:
        try:
            proc = subprocess.Popen(
                list(prepared.argv),
                cwd=prepared.cwd,
                env=prepared.env,
                stdin=subprocess.PIPE if prepared.stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return ExecOutcome(
                returncode=None,
                output="",
                error=f"Executable not found: {prepared.argv[0]!r} ({exc})",
            )
        except OSError as exc:
            return ExecOutcome(returncode=None, output="", error=f"OS error running {prepared.argv[0]!r}: {exc}")

        buf = _BoundedByteBuffer(MAX_JOB_OUTPUT_BYTES)

        def _drain_stdout() -> None:
            stream = proc.stdout
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(16_384)
                    if not chunk:
                        break
                    buf.feed(chunk)
            except OSError:
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        def _feed_stdin() -> None:
            stream = proc.stdin
            if stream is None:
                return
            try:
                if prepared.stdin_bytes:
                    stream.write(prepared.stdin_bytes)
                    stream.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        reader_thread = threading.Thread(target=_drain_stdout, daemon=True)
        reader_thread.start()
        writer_thread: threading.Thread | None = None
        if prepared.stdin_bytes is not None:
            writer_thread = threading.Thread(target=_feed_stdin, daemon=True)
            writer_thread.start()

        try:
            proc.wait(timeout=timeout)
            reader_thread.join(timeout=5.0)
            if writer_thread is not None:
                writer_thread.join(timeout=2.0)
            return ExecOutcome(returncode=proc.returncode, output=buf.to_text(), timed_out=False)
        except subprocess.TimeoutExpired:
            # Kill local CLI process group FIRST, then force-remove container to avoid docker rm race.
            _kill_process_group(proc)
            if prepared.container_name:
                _force_remove_docker_container(prepared.container_name, prepared.env)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            reader_thread.join(timeout=2.0)
            return ExecOutcome(
                returncode=None,
                output=buf.to_text(),
                timed_out=True,
                error=f"Job timed out after {timeout:.0f}s",
            )
        except BaseException:
            _kill_process_group(proc)
            if prepared.container_name:
                _force_remove_docker_container(prepared.container_name, prepared.env)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
            reader_thread.join(timeout=1.0)
            raise
    finally:
        _cleanup_prepared_files(prepared)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC/DCS escape sequences and C0/C1 control chars (preserving \\n and \\t)."""
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_ST_SEQ_RE.sub("", cleaned)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_TWO_BYTE_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS_RE.sub("", cleaned)


def summarize_log_excerpt(raw: str, *, max_lines: int = 50) -> str:
    """Keep the most relevant failure summary or tail lines of a job log."""
    cleaned = strip_ansi(raw).strip("\n")
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    # Prefer pytest's `short test summary info` section when present near the end of the log.
    for idx in range(len(lines) - 1, max(-1, len(lines) - 160), -1):
        if "short test summary info" in lines[idx].lower():
            tail = lines[idx:]
            if len(tail) <= 90:
                return (f"... ({idx} earlier line(s) omitted) ...\n" if idx > 0 else "") + "\n".join(tail)
            break
    if len(lines) <= max_lines:
        return "\n".join(lines)
    omitted = len(lines) - max_lines
    return f"... ({omitted} earlier line(s) omitted) ...\n" + "\n".join(lines[-max_lines:])


def _safe_markdown_fence(content: str) -> str:
    """Choose a backtick fence longer than any backtick run inside `content`."""
    longest = 0
    for match in re.finditer(r"`+", content):
        longest = max(longest, len(match.group(0)))
    return "`" * max(3, longest + 1)


def _ensure_nonroot_workspace_access(temp_parent: Path, workspace_dir: Path) -> None:
    """When host runs as root (uid=0) and containers drop to 65534:65534, grant workspace access."""
    if not hasattr(os, "getuid") or os.getuid() != 0 or not hasattr(os, "chown"):
        return
    try:
        os.chmod(temp_parent, 0o755)
        for cur_root, dirnames, filenames in os.walk(workspace_dir):
            os.chown(cur_root, 65534, 65534)
            for name in dirnames:
                p = Path(cur_root) / name
                if not p.is_symlink():
                    os.chown(p, 65534, 65534)
            for name in filenames:
                p = Path(cur_root) / name
                if not p.is_symlink():
                    os.chown(p, 65534, 65534)
    except OSError:
        pass


def resolve_job_order(
    jobs: Sequence[JobSpec],
    *,
    selected_names: Sequence[str] = (),
    include_dependencies: bool = True,
) -> list[JobSpec]:
    """Resolve enabled jobs (optionally filtered by `selected_names`) in DAG topological order."""
    by_name = {j.name: j for j in jobs}
    if selected_names:
        for name in selected_names:
            if name not in by_name:
                raise LocalCIRunError(f"Unknown job {name!r}; available: {', '.join(by_name)}")
            if not by_name[name].enabled:
                raise LocalCIRunError(f"Job {name!r} is disabled (enabled = false).")
        needed: set[str] = set()

        def _add(name: str) -> None:
            if name in needed:
                return
            if not by_name[name].enabled:
                raise LocalCIRunError(f"Dependency job {name!r} is disabled (enabled = false).")
            needed.add(name)
            if include_dependencies:
                for dep in by_name[name].depends_on:
                    _add(dep)

        for name in selected_names:
            _add(name)
    else:
        needed = {j.name for j in jobs if j.enabled}

    ordered: list[JobSpec] = []
    visited: set[str] = set()

    def _visit(name: str) -> None:
        if name in visited or name not in needed:
            return
        for dep in by_name[name].depends_on:
            if dep in needed:
                _visit(dep)
        visited.add(name)
        ordered.append(by_name[name])

    for job in jobs:
        if job.name in needed:
            _visit(job.name)
    return ordered


def _prepare_job_command(
    job: JobSpec,
    *,
    cfg: LocalCIConfig,
    source_dir: Path,
    env_file_dir: Path,
    run_id: str,
    host_env: Mapping[str, str],
    dry_run: bool,
) -> PreparedCommand:
    if job.backend == "docker":
        safe_job = re.sub(r"[^A-Za-z0-9_.-]+", "-", job.name)
        container_name = f"peanuts-ci-{run_id}-{safe_job}"
        return build_docker_command(
            job,
            runner=cfg.runner,
            source_dir=source_dir,
            host_env=host_env,
            container_name=container_name,
            run_id=run_id,
            env_file_dir=env_file_dir,
            write_env_file=not dry_run,
        )
    return build_vm_command(
        job,
        vm_cfg=cfg.vm,
        source_dir=source_dir,
        run_id=run_id,
        host_env=host_env,
        pack_stdin=not dry_run,
    )


def _copy_safe_workspace_artifact(
    workspace_dir: Path,
    relative_path: str,
    dest_path: Path,
) -> Path | None:
    """Safely copy an XML artifact out of an isolated job workspace (O_NOFOLLOW, no symlink escape, 32MiB cap)."""
    rel = Path(relative_path)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    ws_resolved = workspace_dir.expanduser().resolve()
    cur = ws_resolved
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not is_path_inside(cur, ws_resolved) or not cur.is_file():
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(cur, flags)
    except OSError:
        return None
    fd_owned = True
    try:
        st = os.fstat(fd)
        if st.st_size > MAX_COVERAGE_XML_BYTES:
            return None
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(MAX_COVERAGE_XML_BYTES + 1)
    finally:
        if fd_owned:
            os.close(fd)
    if len(data) > MAX_COVERAGE_XML_BYTES:
        return None

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    out_fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(out_fd, "wb") as out_fh:
        out_fh.write(data)
    return dest_path


def _resolve_diff_base_ref(repo_root: Path, base_ref: str | None) -> str | None:
    if not base_ref:
        return None
    base_clean = base_ref.strip()
    if not base_clean or base_clean.startswith("-"):
        return None
    git_env = _git_env()
    candidates = [f"origin/{base_clean}", base_clean] if not base_clean.startswith("origin/") else [base_clean]
    for cand in candidates:
        try:
            proc = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode == 0:
            return cand
    return None


_JUNIT_FORBIDDEN_XML_RE = re.compile(r"<!\s*(?:ENTITY\b|DOCTYPE\b[^>]*\[)", re.IGNORECASE)


def _junit_has_failures(junit_path: Path) -> bool:
    """Return True only when `junit_path` safely parses and contains at least one `<failure>` or `<error>` testcase."""
    try:
        raw = junit_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not raw.strip() or _JUNIT_FORBIDDEN_XML_RE.search(raw):
        return False
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return False
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""
        if tag == "testcase":
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1] if isinstance(child.tag, str) else ""
                if ctag in ("failure", "error"):
                    return True
    return False


def _build_tester_pr_markdown(
    *,
    repo_root: Path,
    junit_artifacts: Sequence[tuple[str, Path]],
    coverage_artifacts: Sequence[tuple[str, Path]],
    base_ref: str | None,
    head_sha: str | None = None,
) -> tuple[str | None, tuple[str, ...]]:
    """Build a structured PR Markdown section via the standalone `pter` CLI (zero cross-package Python imports)."""
    if not junit_artifacts and not coverage_artifacts:
        return None, ()

    pter_bin = shutil.which("pter") or shutil.which("peanuts-tester")
    base_cmd: list[str] = [pter_bin] if pter_bin else [sys.executable, "-m", "skills.tester"]

    resolved_base = _resolve_diff_base_ref(repo_root, base_ref)
    diff_spec = (
        f"{resolved_base}...{head_sha.strip()}"
        if resolved_base and head_sha and head_sha.strip() and ".." not in resolved_base
        else resolved_base
    )

    baseline_candidate: str | None = None
    if coverage_artifacts and base_ref:
        raw_b = base_ref.strip()
        if raw_b.startswith("origin/"):
            raw_b = raw_b[len("origin/") :]
        if raw_b and not raw_b.startswith("-") and all(c.isalnum() or c in "._-" for c in raw_b) and len(raw_b) <= 64:
            baseline_candidate = raw_b

    def _run_pter(diff_arg: str | None, baseline_arg: str | None) -> subprocess.CompletedProcess[str] | None:
        if coverage_artifacts:
            cmd = [*base_cmd, "coverage", "--root", str(repo_root), "--no-repo-config", "--allow-no-tests"]
            for _name, cpath in coverage_artifacts:
                cmd.extend(["--from", str(cpath)])
            for _name, jpath in junit_artifacts:
                cmd.extend(["--junit", str(jpath)])
            if diff_arg:
                cmd.extend(["--diff", diff_arg, "--changed-only"])
            if baseline_arg:
                cmd.extend(["--compare-baseline", baseline_arg])
            cmd.extend(["--max-failures", "25", "--max-files", "25", "--format", "md"])
        else:
            cmd = [*base_cmd, "pytest", "--root", str(repo_root), "--allow-no-tests"]
            for _name, jpath in junit_artifacts:
                cmd.extend(["--from", str(jpath)])
            cmd.extend(["--max-failures", "25", "--format", "md"])
        try:
            return subprocess.run(
                cmd,
                cwd=repo_root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None

    attempts: list[tuple[str | None, str | None]] = []
    for pair in (
        (diff_spec, baseline_candidate),
        (diff_spec, None),
        (None, baseline_candidate),
        (None, None),
    ):
        if pair not in attempts:
            attempts.append(pair)

    proc: subprocess.CompletedProcess[str] | None = None
    for d_arg, b_arg in attempts:
        proc = _run_pter(d_arg, b_arg)
        if proc is not None and proc.returncode in (0, 1) and proc.stdout.strip():
            break
    if proc is None or proc.returncode not in (0, 1) or not proc.stdout.strip():
        return None, ()

    covered_jobs = tuple(name for name, jpath in junit_artifacts if _junit_has_failures(jpath))
    return proc.stdout.strip(), covered_jobs


def _sanitize_baseline_name(raw_name: str) -> str | None:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_name.strip()).strip(".-")[:64]
    if not cleaned:
        return None
    return cleaned


def _save_tester_baseline(
    *,
    repo_root: Path,
    coverage_artifacts: Sequence[tuple[str, Path]],
    baseline_name: str,
    commit_sha: str | None = None,
) -> tuple[bool, str]:
    """Save a repo-scoped coverage baseline via the standalone `pter` CLI (zero cross-package Python imports)."""
    safe_name = _sanitize_baseline_name(baseline_name)
    if not safe_name or not coverage_artifacts:
        return False, "invalid baseline name or no coverage artifacts"

    pter_bin = shutil.which("pter") or shutil.which("peanuts-tester")
    base_cmd: list[str] = [pter_bin] if pter_bin else [sys.executable, "-m", "skills.tester"]
    cmd = [*base_cmd, "coverage", "--root", str(repo_root), "--no-repo-config", "--allow-no-tests"]
    for _name, cpath in coverage_artifacts:
        cmd.extend(["--from", str(cpath)])
    if commit_sha and commit_sha.strip():
        cmd.extend(["--commit-sha", commit_sha.strip()])
    cmd.extend(["--save-baseline", safe_name, "--format", "compact"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, str(exc)
    if proc.returncode not in (0, 1):
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        return False, detail
    return True, safe_name


def _collect_changed_files(
    repo_root: Path,
    *,
    base_ref: str | None,
    head_sha: str | None,
) -> tuple[str, ...]:
    """Best-effort list of files changed between `base_ref` and `head_sha` (read-only git diff)."""
    if not base_ref or not head_sha:
        return ()
    base_clean = base_ref.strip()
    head_clean = head_sha.strip()
    if not base_clean or base_clean.startswith("-") or not head_clean or head_clean.startswith("-"):
        return ()
    git_env = _git_env()
    candidates = [f"origin/{base_clean}", base_clean] if not base_clean.startswith("origin/") else [base_clean]
    for cand in candidates:
        try:
            proc = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "diff", "--name-only", f"{cand}...{head_clean}"],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return ()
        if proc.returncode == 0:
            files = tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())
            return files
    return ()


def run_ci(
    cfg: LocalCIConfig,
    *,
    repo_root: Path,
    selected_jobs: Sequence[str] = (),
    include_dependencies: bool = True,
    checkout_mode_override: CheckoutMode | None = None,
    commit_ref: str | None = None,
    trigger: GitHubTriggerContext | None = None,
    verify_github_trigger: bool = False,
    report_github: bool = False,
    comment_pr: bool = False,
    github_repo: str | None = None,
    github_sha: str | None = None,
    github_pr_number: int | None = None,
    base_ref: str | None = None,
    save_baseline_name: str | None = None,
    dry_run: bool = False,
    host_env: Mapping[str, str] | None = None,
    executor: CommandExecutor = default_command_executor,
    gh_status_runner: GHStatusRunner | None = None,
) -> RunSummary:
    """Execute selected CI jobs inside isolated Docker/VM sandboxes and optionally report GitHub Commit Status."""
    effective_trigger = trigger
    if effective_trigger is not None:
        if verify_github_trigger and not dry_run:
            ver = (
                verify_github_pr_trigger(effective_trigger, runner=gh_status_runner)
                if gh_status_runner is not None
                else verify_github_pr_trigger(effective_trigger)
            )
            if not ver.ok or ver.verified_context is None:
                raise LocalCIRunError(f"GitHub PR verification failed: {ver.reason}")
            effective_trigger = ver.verified_context

        decision = evaluate_trigger_security(cfg.security, effective_trigger)
        if not decision.allowed:
            raise LocalCIRunError(decision.reason)

    jobs_to_run = resolve_job_order(
        cfg.jobs,
        selected_names=selected_jobs,
        include_dependencies=include_dependencies,
    )
    if not jobs_to_run:
        raise LocalCIRunError("No enabled jobs selected to run.")

    env_map = host_env if host_env is not None else os.environ
    checkout_mode: CheckoutMode = checkout_mode_override or cfg.security.checkout_mode
    if effective_trigger is not None and checkout_mode != "snapshot":
        raise LocalCIRunError(
            f"checkout_mode={checkout_mode!r} is prohibited for GitHub-triggered CI runs; only 'snapshot' is permitted."
        )
    if report_github and checkout_mode == "working_tree" and not dry_run:
        raise LocalCIRunError(
            "--report-github cannot be used with checkout_mode='working_tree' because uncommitted edits do not match a commit SHA."
        )

    resolved_repo_root = repo_root.expanduser().resolve()
    target_ref = commit_ref or (effective_trigger.head_sha if effective_trigger else None)

    started_dt = datetime.now(UTC)
    started_mono = time.monotonic()
    run_id = f"{started_dt.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    warnings: list[str] = []

    effective_gh_repo = github_repo or (effective_trigger.repository if effective_trigger else None)
    effective_gh_sha = github_sha or (effective_trigger.head_sha if effective_trigger else None)
    effective_pr_number = github_pr_number or (effective_trigger.pr_number if effective_trigger else None)
    effective_base_ref = base_ref or (
        effective_trigger.base_branch if effective_trigger and effective_trigger.base_branch else None
    )
    if report_github and not dry_run:
        if not effective_gh_repo or not is_valid_repo_slug(effective_gh_repo):
            raise LocalCIRunError("--report-github requires a valid --repo owner/repo (or --from-github-event).")
    if comment_pr and not dry_run:
        if not effective_gh_repo or not is_valid_repo_slug(effective_gh_repo):
            raise LocalCIRunError("--comment-pr requires a valid --repo owner/repo (or --from-github-event).")
        if effective_pr_number is None or effective_pr_number <= 0:
            raise LocalCIRunError(
                "--comment-pr requires a positive --pr number (or --from-github-event with pr_number)."
            )
    if comment_pr and checkout_mode == "working_tree" and not dry_run:
        raise LocalCIRunError(
            "--comment-pr cannot be used with checkout_mode='working_tree' because uncommitted edits do not match a PR commit."
        )

    temp_parent = Path(tempfile.mkdtemp(prefix=f"peanuts-local-ci-{run_id}-"))
    source_dir: Path = temp_parent
    is_worktree = False
    resolved_sha: str | None = effective_gh_sha
    active_job_name: str | None = None
    active_container_name: str | None = None
    active_container_env: dict[str, str] = {}
    terminal_reported: bool = False
    prev_sigterm = None
    in_main_thread = True

    def _report(job_name: str, state: CommitState, desc: str) -> str | None:
        if not report_github or dry_run:
            return None
        if not effective_gh_repo or not effective_gh_sha:
            warnings.append(f"Skipped GitHub status for {job_name}: missing repo or commit SHA.")
            return None
        context = f"{cfg.github.status_context_prefix}/{job_name}"
        target_url = (
            cfg.github.target_url_template.replace("{run_id}", run_id).replace("{job}", job_name)
            if cfg.github.target_url_template
            else None
        )
        if gh_status_runner is not None:
            outcome = post_commit_status(
                repository=effective_gh_repo,
                sha=effective_gh_sha,
                context=context,
                state=state,
                description=desc,
                target_url=target_url,
                runner=gh_status_runner,
            )
        else:
            outcome = post_commit_status(
                repository=effective_gh_repo,
                sha=effective_gh_sha,
                context=context,
                state=state,
                description=desc,
                target_url=target_url,
            )
        if not outcome.ok:
            warnings.append(outcome.detail)
            return f"error: {outcome.detail}"
        return f"{context}={state}"

    def _handle_sigterm(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt(f"Received signal {signum}")

    try:
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
    except ValueError:
        in_main_thread = False

    state_lock = threading.Lock()
    parallel_active: dict[str, tuple[str | None, dict[str, str]]] = {}
    parallel_reported_terminal: set[str] = set()
    abort_event = threading.Event()

    try:
        if dry_run:
            # Show an isolated staging path in dry-run preview (never implying real repo_root is mounted :rw).
            source_dir = temp_parent / "snapshot"
        else:
            source_dir, snap_sha, is_worktree = prepare_source_directory(
                repo_root=resolved_repo_root,
                checkout_mode=checkout_mode,
                commit_ref=target_ref,
                staging_dir=temp_parent / "src",
            )
            if snap_sha:
                if effective_gh_sha and not (
                    snap_sha.lower().startswith(effective_gh_sha.lower())
                    or effective_gh_sha.lower().startswith(snap_sha.lower())
                ):
                    raise LocalCIRunError(
                        f"Snapshot SHA ({snap_sha[:12]}) does not match target GitHub SHA ({effective_gh_sha[:12]})."
                    )
                resolved_sha = snap_sha
                # F-06: Always promote to full 40/64-char snapshot OID so short `--sha` prefixes work with GitHub API.
                effective_gh_sha = snap_sha
            if report_github and (not effective_gh_sha or not VALID_FULL_SHA_RE.match(effective_gh_sha)):
                raise LocalCIRunError(
                    f"--report-github requires a full 40/64-character commit SHA (got {effective_gh_sha!r})."
                )

        if any(j.backend == "vm" for j in jobs_to_run):
            warnings.append(
                "VM backend note: container cgroup/namespace limits (network/memory/cpus/pids_limit/read_only_root) "
                "are enforced at the VM hypervisor/firewall layer rather than `docker run`."
            )

        run_log_dir = cfg.runner.log_dir.expanduser() / run_id
        if not dry_run:
            run_log_dir.mkdir(parents=True, exist_ok=True)

        results: list[JobResult] = []
        failed_jobs: set[str] = set()
        collected_coverage: CoverageSummary | None = None
        collected_junits: list[tuple[str, Path]] = []
        collected_cov_files: list[tuple[str, Path]] = []

        def _maybe_collect_coverage(job: JobSpec, job_ws: Path) -> None:
            nonlocal collected_coverage
            if not job_ws.exists():
                return
            if job.junit_xml:
                saved_junit = _copy_safe_workspace_artifact(
                    job_ws,
                    job.junit_xml,
                    run_log_dir / f"{job.name}.junit.xml",
                )
                if saved_junit is not None:
                    with state_lock:
                        collected_junits.append((job.name, saved_junit))
            if not job.coverage_xml:
                return
            saved_cov = _copy_safe_workspace_artifact(
                job_ws,
                job.coverage_xml,
                run_log_dir / f"{job.name}.coverage.xml",
            )
            if saved_cov is not None:
                with state_lock:
                    collected_cov_files.append((job.name, saved_cov))
            try:
                cov = parse_cobertura_coverage_xml(job_ws, job.coverage_xml, job_name=job.name)
            except CoverageParseError as exc:
                with state_lock:
                    warnings.append(f"Coverage collection skipped for {job.name}: {exc}")
                return
            with state_lock:
                if collected_coverage is None:
                    collected_coverage = cov

        def _execute_single_job_parallel(idx: int, job: JobSpec) -> JobResult:
            job_source_dir = temp_parent / f"job-{idx}-{job.name}"
            shutil.copytree(source_dir, job_source_dir, symlinks=True)
            if job.backend == "docker" and cfg.runner.run_as_non_root:
                _ensure_nonroot_workspace_access(temp_parent, job_source_dir)

            prepared = _prepare_job_command(
                job,
                cfg=cfg,
                source_dir=job_source_dir,
                env_file_dir=temp_parent / "env",
                run_id=run_id,
                host_env=env_map,
                dry_run=False,
            )

            with state_lock:
                if abort_event.is_set():
                    _cleanup_prepared_files(prepared)
                    if job_source_dir != source_dir and job_source_dir.exists():
                        cleanup_source_directory(resolved_repo_root, job_source_dir, is_git_worktree=False)
                    return JobResult(
                        name=job.name,
                        backend=job.backend,
                        status="error",
                        returncode=None,
                        duration_seconds=0.0,
                        command_preview=prepared.preview,
                        error="Aborted before container start",
                    )
                parallel_active[job.name] = (prepared.container_name, prepared.env)

            if cfg.github.report_on_start and not abort_event.is_set():
                _report(job.name, "pending", f"Running on peanuts local-ci ({job.backend})")

            t0 = time.monotonic()
            try:
                outcome = executor(prepared, float(job.timeout_seconds))
                if not abort_event.is_set():
                    _maybe_collect_coverage(job, job_source_dir)
            finally:
                _cleanup_prepared_files(prepared)
                if job_source_dir != source_dir and job_source_dir.exists():
                    cleanup_source_directory(resolved_repo_root, job_source_dir, is_git_worktree=False)
            dur = round(time.monotonic() - t0, 2)

            log_file = run_log_dir / f"{job.name}.log"
            fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(strip_ansi(outcome.output))
            excerpt = summarize_log_excerpt(outcome.output)

            if outcome.timed_out:
                status_val = "timed_out"
                final_state: CommitState = "failure"
                final_desc = f"Timed out after {job.timeout_seconds}s ({job.backend})"
            elif outcome.error is not None:
                status_val = "error"
                final_state = "error"
                final_desc = f"Runner error ({job.backend}): {outcome.error}"
            elif outcome.returncode == 0:
                status_val = "passed"
                final_state = "success"
                final_desc = f"Passed in {dur:.1f}s ({job.backend})"
            else:
                status_val = "failed"
                final_state = "failure"
                final_desc = f"Failed (exit {outcome.returncode}) in {dur:.1f}s ({job.backend})"

            reported: str | None = None
            with state_lock:
                already_done = job.name in parallel_reported_terminal
                if not already_done:
                    parallel_reported_terminal.add(job.name)
                parallel_active.pop(job.name, None)
            if not already_done:
                reported = _report(job.name, final_state, final_desc)

            return JobResult(
                name=job.name,
                backend=job.backend,
                status=status_val,
                returncode=outcome.returncode,
                duration_seconds=dur,
                command_preview=prepared.preview,
                log_path=str(log_file),
                log_excerpt=excerpt if status_val != "passed" else "",
                error=outcome.error,
                github_status_reported=reported,
            )

        if not dry_run and cfg.runner.max_parallel_jobs > 1 and len(jobs_to_run) > 1:
            idx_by_name = {j.name: i for i, j in enumerate(jobs_to_run)}
            pending_jobs: list[JobSpec] = list(jobs_to_run)
            completed_jobs: set[str] = set()
            results_by_name: dict[str, JobResult] = {}
            in_flight: dict[concurrent.futures.Future[JobResult], JobSpec] = {}
            max_workers = min(cfg.runner.max_parallel_jobs, len(jobs_to_run))

            def _gpu_device_set(spec: str | None) -> frozenset[str] | None:
                if spec is None:
                    return None
                raw = spec.strip()
                if not raw or raw.lower() == "all":
                    return frozenset({"*"})
                low = raw.lower()
                if low.startswith("device="):
                    ids = [p.strip() for p in raw.split("=", 1)[1].split(",") if p.strip()]
                    return frozenset(ids) if ids else frozenset({"*"})
                if "=" in raw:
                    # Conservative wildcard for compound docker --gpus specs like `count=2` or `capabilities=...`
                    return frozenset({"*"})
                ids = [p.strip() for p in raw.split(",") if p.strip()]
                return frozenset(ids) if ids else frozenset({"*"})

            def _gpu_conflicts(candidate_gpu: str | None) -> bool:
                cand_set = _gpu_device_set(candidate_gpu)
                if cand_set is None:
                    return False
                for running_job in in_flight.values():
                    run_set = _gpu_device_set(running_job.gpus)
                    if run_set is None:
                        continue
                    if "*" in cand_set or "*" in run_set or bool(cand_set & run_set):
                        return True
                return False

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
            try:
                while pending_jobs or in_flight:
                    # 1. Skip jobs whose dependencies failed; submit ready jobs up to `max_workers`
                    #    while serializing jobs that target the same GPU device (preventing VRAM OOM).
                    still_waiting: list[JobSpec] = []
                    for job in pending_jobs:
                        blocking_deps = [d for d in job.depends_on if d in failed_jobs]
                        if blocking_deps:
                            msg = f"Skipped because dependency failed: {', '.join(blocking_deps)}"
                            failed_jobs.add(job.name)
                            completed_jobs.add(job.name)
                            reported = _report(job.name, "failure", msg)
                            results_by_name[job.name] = JobResult(
                                name=job.name,
                                backend=job.backend,
                                status="skipped",
                                returncode=None,
                                duration_seconds=0.0,
                                command_preview=(),
                                error=msg,
                                github_status_reported=reported,
                            )
                            continue
                        if (
                            all(d in completed_jobs for d in job.depends_on if d in idx_by_name)
                            and len(in_flight) < max_workers
                            and not _gpu_conflicts(job.gpus)
                        ):
                            fut = pool.submit(_execute_single_job_parallel, idx_by_name[job.name], job)
                            in_flight[fut] = job
                        else:
                            still_waiting.append(job)
                    pending_jobs = still_waiting

                    if not in_flight:
                        break
                    done_futs, _ = concurrent.futures.wait(
                        in_flight.keys(),
                        timeout=0.2,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for fut in done_futs:
                        finished_job = in_flight.pop(fut)
                        res = fut.result()
                        results_by_name[finished_job.name] = res
                        completed_jobs.add(finished_job.name)
                        if res.status != "passed":
                            failed_jobs.add(finished_job.name)
                results = [results_by_name[j.name] for j in jobs_to_run]
            finally:
                abort_event.set()
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            for idx, job in enumerate(jobs_to_run):
                blocking_deps = [d for d in job.depends_on if d in failed_jobs]
                if blocking_deps:
                    msg = f"Skipped because dependency failed: {', '.join(blocking_deps)}"
                    failed_jobs.add(job.name)
                    reported = _report(job.name, "failure", msg)
                    results.append(
                        JobResult(
                            name=job.name,
                            backend=job.backend,
                            status="skipped",
                            returncode=None,
                            duration_seconds=0.0,
                            command_preview=(),
                            error=msg,
                            github_status_reported=reported,
                        )
                    )
                    continue

                # Isolate each job's writable workspace whenever multiple jobs run (including `worktree` mode)
                # so mutations in Job N cannot contaminate Job N+1.
                job_source_dir = source_dir
                if not dry_run and len(jobs_to_run) > 1:
                    job_source_dir = temp_parent / f"job-{idx}-{job.name}"
                    shutil.copytree(source_dir, job_source_dir, symlinks=True)

                if not dry_run and job.backend == "docker" and cfg.runner.run_as_non_root:
                    _ensure_nonroot_workspace_access(temp_parent, job_source_dir)

                prepared = _prepare_job_command(
                    job,
                    cfg=cfg,
                    source_dir=job_source_dir,
                    env_file_dir=temp_parent / "env",
                    run_id=run_id,
                    host_env=env_map,
                    dry_run=dry_run,
                )

                if dry_run:
                    results.append(
                        JobResult(
                            name=job.name,
                            backend=job.backend,
                            status="dry_run",
                            returncode=None,
                            duration_seconds=0.0,
                            command_preview=prepared.preview,
                        )
                    )
                    continue

                # Arm active_job_name BEFORE posting `pending` and keep it armed until the terminal
                # status report starts, closing any SIGTERM/OSError window that could leave `pending`
                # while never overwriting an already-posted terminal status.
                active_job_name = job.name
                active_container_name = prepared.container_name
                active_container_env = prepared.env
                terminal_reported = False

                if cfg.github.report_on_start:
                    _report(job.name, "pending", f"Running on peanuts local-ci ({job.backend})")

                t0 = time.monotonic()
                try:
                    outcome = executor(prepared, float(job.timeout_seconds))
                    _maybe_collect_coverage(job, job_source_dir)
                finally:
                    _cleanup_prepared_files(prepared)
                    # MED-09: Reclaim per-job workspace copies immediately after each job finishes.
                    if job_source_dir != source_dir and job_source_dir.exists():
                        cleanup_source_directory(resolved_repo_root, job_source_dir, is_git_worktree=False)
                dur = round(time.monotonic() - t0, 2)

                active_container_name = None
                active_container_env = {}

                log_file = run_log_dir / f"{job.name}.log"
                fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(strip_ansi(outcome.output))
                except BaseException:
                    raise
                excerpt = summarize_log_excerpt(outcome.output)

                if outcome.timed_out:
                    status_val = "timed_out"
                    failed_jobs.add(job.name)
                    final_state: CommitState = "failure"
                    final_desc = f"Timed out after {job.timeout_seconds}s ({job.backend})"
                elif outcome.error is not None:
                    status_val = "error"
                    failed_jobs.add(job.name)
                    final_state = "error"
                    final_desc = f"Runner error ({job.backend}): {outcome.error}"
                elif outcome.returncode == 0:
                    status_val = "passed"
                    final_state = "success"
                    final_desc = f"Passed in {dur:.1f}s ({job.backend})"
                else:
                    status_val = "failed"
                    failed_jobs.add(job.name)
                    # Keep GitHub status descriptions fixed-schema to avoid leaking raw log secrets.
                    final_state = "failure"
                    final_desc = f"Failed (exit {outcome.returncode}) in {dur:.1f}s ({job.backend})"

                # F-05: Defer (never discard) SIGTERM & SIGINT while posting terminal status so neither signal
                # can overwrite `success` with `error ("Aborted")` OR get dropped before stopping the DAG.
                with _defer_termination_signals(enabled=in_main_thread):
                    reported = _report(job.name, final_state, final_desc)
                    terminal_reported = True
                    active_job_name = None

                results.append(
                    JobResult(
                        name=job.name,
                        backend=job.backend,
                        status=status_val,
                        returncode=outcome.returncode,
                        duration_seconds=dur,
                        command_preview=prepared.preview,
                        log_path=str(log_file),
                        log_excerpt=excerpt if status_val != "passed" else "",
                        error=outcome.error,
                        github_status_reported=reported,
                    )
                )
    except BaseException:
        abort_event.set()
        with _defer_termination_signals(enabled=in_main_thread):
            if active_job_name and not terminal_reported and report_github and not dry_run:
                _report(active_job_name, "error", "Aborted: runner interrupted or crashed")
            if active_container_name:
                _force_remove_docker_container(active_container_name, active_container_env)
            with state_lock:
                lingering = list(parallel_active.items())
                to_abort_report = [name for name, _ in lingering if name not in parallel_reported_terminal]
                parallel_reported_terminal.update(to_abort_report)
                parallel_active.clear()
            for _jname, (cname, cenv) in lingering:
                if cname:
                    _force_remove_docker_container(cname, cenv)
            if report_github and not dry_run:
                for jname in to_abort_report:
                    _report(jname, "error", "Aborted: runner interrupted or crashed")
        raise
    finally:
        if in_main_thread and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if not dry_run and source_dir != resolved_repo_root:
            cleanup_source_directory(resolved_repo_root, source_dir, is_git_worktree=is_worktree)
        if temp_parent.exists():
            cleanup_source_directory(resolved_repo_root, temp_parent, is_git_worktree=False)

    finished_dt = datetime.now(UTC)
    total_dur = round(time.monotonic() - started_mono, 2)
    overall: OverallRunStatus
    if dry_run:
        overall = "dry_run"
    elif any(r.status != "passed" for r in results):
        overall = "failed"
    else:
        overall = "passed"

    prelim_summary = RunSummary(
        run_id=run_id,
        overall=overall,
        repo_root=str(resolved_repo_root),
        commit_sha=resolved_sha,
        checkout_mode=checkout_mode,
        started_at=started_dt.isoformat(),
        finished_at=finished_dt.isoformat(),
        duration_seconds=total_dur,
        jobs=tuple(results),
        trigger=effective_trigger,
        warnings=tuple(warnings),
        coverage=collected_coverage,
    )

    pr_comment_reported: str | None = None
    should_post_pr_comment = (
        not dry_run
        and checkout_mode != "working_tree"
        and (comment_pr or cfg.github.post_pr_comment)
        and effective_gh_repo is not None
        and is_valid_repo_slug(effective_gh_repo)
        and effective_pr_number is not None
        and effective_pr_number > 0
    )
    if should_post_pr_comment and effective_gh_repo is not None and effective_pr_number is not None:
        changed_files = _collect_changed_files(
            resolved_repo_root,
            base_ref=effective_base_ref,
            head_sha=resolved_sha,
        )
        tester_md: str | None = None
        junit_covered: tuple[str, ...] = ()
        if cfg.github.pr_comment_use_tester:
            # Preserve job declaration order for deterministic PR report tables.
            job_order = {j.name: i for i, j in enumerate(jobs_to_run)}
            ordered_junits = sorted(collected_junits, key=lambda pair: job_order.get(pair[0], 999))
            ordered_covs = sorted(collected_cov_files, key=lambda pair: job_order.get(pair[0], 999))
            tester_md, junit_covered = _build_tester_pr_markdown(
                repo_root=resolved_repo_root,
                junit_artifacts=ordered_junits,
                coverage_artifacts=ordered_covs,
                base_ref=effective_base_ref,
                head_sha=resolved_sha,
            )
        comment_body = format_pr_comment_markdown(
            prelim_summary,
            marker=cfg.github.pr_comment_marker,
            changed_files=changed_files,
            include_failure_logs=cfg.github.pr_comment_include_failure_logs,
            max_log_chars=cfg.github.pr_comment_max_log_chars,
            tester_markdown=tester_md,
            junit_covered_jobs=junit_covered,
        )
        comment_outcome = (
            upsert_pr_comment(
                repository=effective_gh_repo,
                pr_number=effective_pr_number,
                body=comment_body,
                marker=cfg.github.pr_comment_marker,
                runner=gh_status_runner,
            )
            if gh_status_runner is not None
            else upsert_pr_comment(
                repository=effective_gh_repo,
                pr_number=effective_pr_number,
                body=comment_body,
                marker=cfg.github.pr_comment_marker,
            )
        )
        if comment_outcome.ok:
            pr_comment_reported = f"pr#{effective_pr_number}:{comment_outcome.action}"
        else:
            warnings.append(comment_outcome.detail)
            pr_comment_reported = f"error: {comment_outcome.detail}"

    if (
        not dry_run
        and checkout_mode != "working_tree"
        and overall == "passed"
        and cfg.github.pr_comment_use_tester
        and save_baseline_name
        and collected_cov_files
    ):
        job_order = {j.name: i for i, j in enumerate(jobs_to_run)}
        ordered_covs = sorted(collected_cov_files, key=lambda pair: job_order.get(pair[0], 999))
        saved_ok, saved_detail = _save_tester_baseline(
            repo_root=resolved_repo_root,
            coverage_artifacts=ordered_covs,
            baseline_name=save_baseline_name,
            commit_sha=resolved_sha,
        )
        if not saved_ok:
            warnings.append(f"Skipped saving tester baseline {save_baseline_name!r}: {saved_detail}")

    return RunSummary(
        run_id=run_id,
        overall=overall,
        repo_root=str(resolved_repo_root),
        commit_sha=resolved_sha,
        checkout_mode=checkout_mode,
        started_at=started_dt.isoformat(),
        finished_at=finished_dt.isoformat(),
        duration_seconds=total_dur,
        jobs=tuple(results),
        trigger=effective_trigger,
        warnings=tuple(warnings),
        coverage=collected_coverage,
        pr_comment_reported=pr_comment_reported,
    )


def format_run_summary_markdown(summary: RunSummary) -> str:
    """Render a `RunSummary` as readable Markdown."""
    badge = summary.overall.upper()
    short_sha = summary.commit_sha[:7] if summary.commit_sha else "-"
    lines: list[str] = [
        f"# [{badge}] Local CI Run `{summary.run_id}`",
        "",
        f"- **Repo**: `{summary.repo_root}` | **Commit**: `{short_sha}` | **Checkout**: `{summary.checkout_mode}` | **Duration**: `{summary.duration_seconds:.1f}s`",
    ]
    if summary.trigger:
        pr_part = f"PR #{summary.trigger.pr_number}" if summary.trigger.pr_number is not None else "event"
        lines.append(
            f"- **GitHub Trigger**: `{summary.trigger.repository}` ({pr_part}, author=`{summary.trigger.pr_author}`, sender=`{summary.trigger.sender}`)"
        )
    if summary.coverage:
        cov = summary.coverage
        cov_line = (
            f"- **Coverage** (`{cov.job_name}`): Line `{cov.line_rate:.2f}%` ({cov.lines_covered}/{cov.lines_valid})"
        )
        if cov.branch_rate is not None:
            cov_line += f" | Branch `{cov.branch_rate:.2f}%` ({cov.branches_covered}/{cov.branches_valid})"
        lines.append(cov_line)
    if summary.pr_comment_reported:
        lines.append(f"- **PR Comment**: `{summary.pr_comment_reported}`")
    lines.extend(
        [
            "",
            "## Jobs",
            "",
            "| Job | Backend | Status | Exit | Duration | GitHub Status |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for j in summary.jobs:
        rc = str(j.returncode) if j.returncode is not None else "-"
        gh_st = f"`{j.github_status_reported}`" if j.github_status_reported else "-"
        lines.append(
            f"| `{j.name}` | `{j.backend}` | `{j.status.upper()}` | `{rc}` | `{j.duration_seconds:.1f}s` | {gh_st} |"
        )
    lines.append("")

    for j in summary.jobs:
        if j.status == "dry_run":
            preview_text = strip_ansi(" ".join(j.command_preview))
            fence = _safe_markdown_fence(preview_text)
            lines.append(f"### [DRY RUN] `{j.name}` ({j.backend})")
            lines.append(f"{fence}text")
            lines.append(preview_text)
            lines.append(fence)
            lines.append("")
        elif j.status != "passed":
            lines.append(f"### [{j.status.upper()}] `{j.name}` ({j.backend})")
            if j.error:
                lines.append(f"- Error: {strip_ansi(j.error)}")
            if j.log_path:
                lines.append(f"- Log: `{j.log_path}`")
            if j.log_excerpt:
                excerpt_clean = strip_ansi(j.log_excerpt)
                fence = _safe_markdown_fence(excerpt_clean)
                lines.append(f"{fence}text")
                lines.append(excerpt_clean)
                lines.append(fence)
            lines.append("")

    if summary.warnings:
        lines.append("## Warnings")
        lines.append("")
        for warn in summary.warnings:
            lines.append(f"- {strip_ansi(warn)}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
