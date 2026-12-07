"""Hardened sandbox command builders (Docker + VM only) and clean source snapshot helpers (stdlib only)."""

from __future__ import annotations

import inspect
import io
import os
import posixpath
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from skills.local_ci.config import (
    FORBIDDEN_PASS_ENV_NAMES,
    JobSpec,
    RunnerDefaults,
    VMBackendConfig,
    has_ssh_agent_forwarding,
)
from skills.local_ci.models import CheckoutMode

_EXCLUDED_COPY_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".peanuts",
    }
)
_GIT_SUBPROCESS_TIMEOUT = 60.0
MAX_SNAPSHOT_FILES = 100_000
MAX_SNAPSHOT_BYTES = 1024 * 1024 * 1024  # 1 GiB upper bound on git snapshot extraction
_SSH_COMMAND_BINARIES: frozenset[str] = frozenset({"ssh", "gcloud", "mosh"})


class SandboxError(RuntimeError):
    """Raised when source snapshotting or sandbox command construction fails."""


@dataclass(frozen=True)
class PreparedCommand:
    """Concrete command and execution parameters ready for subprocess invocation."""

    argv: tuple[str, ...]
    cwd: Path | None
    env: dict[str, str]
    stdin_bytes: bytes | None = None
    display_argv: tuple[str, ...] = ()
    container_name: str | None = None
    env_file_path: Path | None = None
    cleanup_paths: tuple[Path, ...] = ()

    @property
    def preview(self) -> tuple[str, ...]:
        return self.display_argv or self.argv


def _sanitize_host_path(raw_path: str | None) -> str | None:
    """Keep only absolute directory segments in host `PATH` so relative entries (`.` / `.ci/bin`) never execute."""
    if not raw_path:
        return None
    sep = os.pathsep
    clean = [seg for seg in raw_path.split(sep) if seg and os.path.isabs(seg)]
    return sep.join(clean) if clean else "/usr/local/bin:/usr/bin:/bin"


def _verify_all_symlinks_confined(dest_resolved: Path) -> None:
    """Second-pass symlink chain verification after full tree extraction (blocks 2-hop/multi-hop escapes)."""
    for dirpath, dirnames, filenames in os.walk(dest_resolved, topdown=True, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            candidate = base / name
            if candidate.is_symlink():
                try:
                    resolved_target = candidate.resolve(strict=False)
                    resolved_target.relative_to(dest_resolved)
                except (OSError, RuntimeError, ValueError) as exc:
                    raw_link = ""
                    try:
                        raw_link = os.readlink(candidate)
                    except OSError:
                        pass
                    raise SandboxError(
                        f"Symlink chain escape blocked: {candidate.relative_to(dest_resolved).as_posix()!r} -> {raw_link!r}"
                    ) from exc


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    clean_path = _sanitize_host_path(env.get("PATH"))
    if clean_path is not None:
        env["PATH"] = clean_path
    env["LC_ALL"] = "C"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    return env


def _safe_extract_tar_bytes(tar_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a tar archive into `dest_dir`, rejecting path traversal, hardlinks, and symlink chains."""
    dest_resolved = dest_dir.resolve()
    supports_filter = "filter" in inspect.signature(tarfile.TarFile.extractall).parameters
    symlink_paths: set[Path] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
            members = tf.getmembers()
            for member in members:
                if member.isdev() or member.isfifo():
                    raise SandboxError(f"Refusing to extract special device/FIFO from archive: {member.name!r}")
                target = (dest_resolved / member.name).resolve()
                try:
                    target.relative_to(dest_resolved)
                except ValueError as exc:
                    raise SandboxError(f"Archive path traversal blocked: {member.name!r}") from exc
                # Defense-in-depth for Python 3.11.0-3.11.3 (before PEP 706 filter='data'):
                # reject members traversing through any symlink directory defined in the archive.
                for parent in target.parents:
                    if parent == dest_resolved:
                        break
                    if parent in symlink_paths:
                        raise SandboxError(f"Archive member traverses symlink parent: {member.name!r}")
                if member.issym():
                    if not supports_filter and (
                        member.linkname.startswith("/") or ".." in posixpath.normpath(member.linkname).split("/")
                    ):
                        raise SandboxError(f"Archive symlink escape blocked: {member.name!r} -> {member.linkname!r}")
                    link_target = (target.parent / member.linkname).resolve()
                    try:
                        link_target.relative_to(dest_resolved)
                    except ValueError as exc:
                        raise SandboxError(
                            f"Archive symlink escape blocked: {member.name!r} -> {member.linkname!r}"
                        ) from exc
                    symlink_paths.add(target)
                elif member.islnk():
                    # Hardlink targets in tar archives are relative to archive root (`dest_resolved`).
                    link_target = (dest_resolved / member.linkname).resolve()
                    try:
                        link_target.relative_to(dest_resolved)
                    except ValueError as exc:
                        raise SandboxError(
                            f"Archive hardlink escape blocked: {member.name!r} -> {member.linkname!r}"
                        ) from exc
            if supports_filter:
                tf.extractall(dest_resolved, filter="data")
            else:
                tf.extractall(dest_resolved)
            _verify_all_symlinks_confined(dest_resolved)
    except SandboxError:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise
    except (tarfile.TarError, OSError) as exc:
        raise SandboxError(f"Failed to safely extract archive: {exc}") from exc


def _is_sensitive_filename(name: str) -> bool:
    lowered = name.lower()
    if lowered == ".env" or lowered.startswith(".env.") or lowered == ".envrc":
        return lowered not in (".env.example", ".env.sample", ".env.template")
    return lowered.endswith((".pem", ".key", ".p12", ".pfx")) or lowered in (
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        ".npmrc",
        ".netrc",
    )


def copy_clean_working_tree(src_root: Path, dest_dir: Path) -> None:
    """Copy a working tree into `dest_dir` excluding `.git`, caches, host secrets, and unsafe symlinks.

    Never dereferences symlinks (`symlinks=True`); any symlink pointing outside `src_root` or to
    a sensitive file is rejected with `SandboxError`.
    """
    src_resolved = src_root.resolve()
    dest_resolved = dest_dir.resolve()

    def _ignore(directory: str, entries: list[str]) -> set[str]:
        ignored: set[str] = set()
        dir_path = Path(directory)
        for entry in entries:
            if entry in _EXCLUDED_COPY_NAMES or _is_sensitive_filename(entry):
                ignored.add(entry)
                continue
            full = dir_path / entry
            if full.is_symlink():
                try:
                    link_dest = full.resolve(strict=False)
                    link_dest.relative_to(src_resolved)
                except ValueError as exc:
                    raise SandboxError(
                        f"Refusing to copy working_tree symlink escaping repository root: {full} -> {os.readlink(full)!r}"
                    ) from exc
                if _is_sensitive_filename(link_dest.name) or any(
                    part in _EXCLUDED_COPY_NAMES for part in link_dest.relative_to(src_resolved).parts
                ):
                    raise SandboxError(
                        f"Refusing to copy working_tree symlink pointing to sensitive/excluded path: {full}"
                    )
        return ignored

    try:
        shutil.copytree(src_resolved, dest_resolved, ignore=_ignore, symlinks=True, dirs_exist_ok=True)
        _verify_all_symlinks_confined(dest_resolved)
    except SandboxError:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise
    except (shutil.Error, OSError) as exc:
        raise SandboxError(f"Failed to copy clean working tree: {exc}") from exc


def create_git_archive_snapshot(repo_root: Path, ref: str, dest_dir: Path) -> str:
    """Create a `.git`-free clean snapshot directly from git tree objects (immune to `.gitattributes` / filters).

    Uses `git ls-tree -r -z` + `git cat-file --batch` instead of `git archive` so an untrusted PR
    cannot use `.gitattributes` (`export-ignore`, `export-subst`, or LFS smudge filters) to omit
    tests or execute host-side filters during snapshot extraction.
    """
    if not ref or ref.startswith("-"):
        raise SandboxError(f"Invalid git ref: {ref!r}")
    git_env = _git_env()
    try:
        rev = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GIT_SUBPROCESS_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SandboxError(f"Failed to resolve git commit {ref!r}: {exc}") from exc
    if rev.returncode != 0:
        raise SandboxError(f"Could not resolve git commit {ref!r} in {repo_root}: {rev.stderr.strip()}")
    resolved_sha = rev.stdout.strip()

    try:
        ls_res = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "ls-tree", "-r", "-z", resolved_sha],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_SUBPROCESS_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SandboxError(f"`git ls-tree {resolved_sha}` failed: {exc}") from exc
    if ls_res.returncode != 0:
        err = ls_res.stderr.decode("utf-8", errors="replace").strip()
        raise SandboxError(f"`git ls-tree {resolved_sha}` failed: {err}")

    entries: list[tuple[str, str, str]] = []  # (mode, oid, rel_path)
    for raw_entry in ls_res.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        meta_bytes, sep, path_bytes = raw_entry.partition(b"\t")
        if not sep:
            continue
        meta_parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(meta_parts) < 3:
            continue
        mode, obj_type, oid = meta_parts[0], meta_parts[1], meta_parts[2]
        if obj_type != "blob":
            continue
        rel_path = path_bytes.decode("utf-8", errors="surrogateescape")
        entries.append((mode, oid, rel_path))

    if len(entries) > MAX_SNAPSHOT_FILES:
        raise SandboxError(f"Git tree exceeds maximum file count ({len(entries)} > {MAX_SNAPSHOT_FILES})")

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    if not entries:
        return resolved_sha

    # Stream blobs sequentially via `git cat-file --batch` so we never buffer the entire tree in RAM.
    # Drain stderr concurrently so >64 KiB git diagnostics can never deadlock stdout reads.
    batch_proc = subprocess.Popen(
        ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "--batch"],
        cwd=repo_root,
        env=git_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert batch_proc.stdin is not None and batch_proc.stdout is not None and batch_proc.stderr is not None
    stderr_chunks: list[bytes] = []

    def _drain_batch_stderr() -> None:
        assert batch_proc.stderr is not None
        try:
            while True:
                chunk = batch_proc.stderr.read(8192)
                if not chunk:
                    break
                if sum(len(c) for c in stderr_chunks) < 65_536:
                    stderr_chunks.append(chunk)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_batch_stderr, daemon=True)
    stderr_thread.start()
    deadline = time.monotonic() + _GIT_SUBPROCESS_TIMEOUT
    total_bytes = 0
    try:
        for mode, oid, rel_path in entries:
            if time.monotonic() > deadline:
                raise SandboxError(
                    f"`git cat-file --batch` timed out after {_GIT_SUBPROCESS_TIMEOUT:.0f}s for {resolved_sha}"
                )
            parts = Path(rel_path).parts
            if Path(rel_path).is_absolute() or ".." in parts or ".git" in parts:
                raise SandboxError(f"Unsafe path in git tree: {rel_path!r}")
            target = (dest_resolved / rel_path).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise SandboxError(f"Git tree path traversal blocked: {rel_path!r}") from exc

            batch_proc.stdin.write(f"{oid}\n".encode("ascii"))
            batch_proc.stdin.flush()
            header_line = batch_proc.stdout.readline()
            if not header_line:
                raise SandboxError(f"Unexpected EOF from `git cat-file --batch` for {oid}")
            hdr_parts = header_line.decode("ascii", errors="replace").strip().split()
            if len(hdr_parts) < 3 or hdr_parts[1] == "missing":
                raise SandboxError(f"Missing git blob {oid} for {rel_path!r}")
            size = int(hdr_parts[2])
            total_bytes += size
            if total_bytes > MAX_SNAPSHOT_BYTES:
                raise SandboxError(f"Git snapshot exceeds maximum size ({total_bytes} > {MAX_SNAPSHOT_BYTES} bytes)")
            blob_data = batch_proc.stdout.read(size)
            if len(blob_data) != size:
                raise SandboxError(f"Truncated git blob {oid} for {rel_path!r}")
            # Consume trailing newline delimiter emitted by `cat-file --batch`
            batch_proc.stdout.read(1)

            target.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                link_dest = blob_data.decode("utf-8", errors="strict")
                resolved_link = (target.parent / link_dest).resolve()
                try:
                    resolved_link.relative_to(dest_resolved)
                except ValueError as exc:
                    raise SandboxError(f"Git tree symlink escape blocked: {rel_path!r} -> {link_dest!r}") from exc
                os.symlink(link_dest, target)
            else:
                target.write_bytes(blob_data)
                if mode == "100755":
                    os.chmod(target, 0o755)
        batch_proc.stdin.close()
        remaining = max(1.0, deadline - time.monotonic())
        batch_proc.wait(timeout=remaining)
        stderr_thread.join(timeout=2.0)
        # F-04: Second-pass verification after ALL files & symlinks exist blocks multi-hop symlink chains!
        _verify_all_symlinks_confined(dest_resolved)
    except SandboxError:
        batch_proc.kill()
        batch_proc.wait(timeout=5.0)
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError, ValueError) as exc:
        batch_proc.kill()
        batch_proc.wait(timeout=5.0)
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise SandboxError(f"Failed to materialize git snapshot for {resolved_sha}: {exc}") from exc
    if batch_proc.returncode != 0:
        err = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise SandboxError(f"`git cat-file --batch` failed: {err}")
    return resolved_sha


def prepare_source_directory(
    *,
    repo_root: Path,
    checkout_mode: CheckoutMode,
    commit_ref: str | None,
    staging_dir: Path,
) -> tuple[Path, str | None, bool]:
    """Prepare the isolated source directory according to `checkout_mode`.

    Returns `(source_dir, resolved_sha, is_git_worktree)`.
    """
    staging_dir.mkdir(parents=True, exist_ok=True)
    if checkout_mode == "working_tree":
        copy_clean_working_tree(repo_root, staging_dir)
        try:
            rev = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_root,
                env=_git_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_GIT_SUBPROCESS_TIMEOUT,
                check=False,
            )
            sha = rev.stdout.strip() if rev.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError):
            sha = None
        return staging_dir, sha, False

    target_ref = commit_ref or "HEAD"
    if target_ref.startswith("-"):
        raise SandboxError(f"Invalid git ref: {target_ref!r}")
    if checkout_mode == "snapshot":
        sha = create_git_archive_snapshot(repo_root, target_ref, staging_dir)
        return staging_dir, sha, False

    # checkout_mode == "worktree"
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{target_ref}^{{commit}}"],
            cwd=repo_root,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GIT_SUBPROCESS_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SandboxError(f"Could not resolve git commit {target_ref!r}: {exc}") from exc
    if rev.returncode != 0:
        raise SandboxError(f"Could not resolve git commit {target_ref!r}: {rev.stderr.strip()}")
    sha = rev.stdout.strip()
    wt_dir = staging_dir / "worktree"
    try:
        add_res = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(wt_dir), sha],
            cwd=repo_root,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GIT_SUBPROCESS_TIMEOUT,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SandboxError(f"`git worktree add` failed: {exc}") from exc
    if add_res.returncode != 0:
        raise SandboxError(f"`git worktree add` failed: {add_res.stderr.strip()}")
    return wt_dir, sha, True


def _make_tree_removable(root: Path) -> None:
    """Restore owner rwx on directories (`chmod 000` defense) so `shutil.rmtree` never leaks `/tmp` entries."""
    if not root.exists() or root.is_symlink():
        return
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        for dname in dirnames:
            dp = base / dname
            if not dp.is_symlink():
                try:
                    os.chmod(dp, 0o700)
                except OSError:
                    pass
        for fname in filenames:
            fp = base / fname
            if not fp.is_symlink():
                try:
                    os.chmod(fp, 0o600)
                except OSError:
                    pass


def cleanup_source_directory(repo_root: Path, source_dir: Path, *, is_git_worktree: bool) -> None:
    """Clean up temporary git worktree or snapshot directory."""
    if is_git_worktree:
        try:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(source_dir)],
                cwd=repo_root,
                env=_git_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_SUBPROCESS_TIMEOUT,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
    _make_tree_removable(source_dir)
    shutil.rmtree(source_dir, ignore_errors=True)


def collect_safe_job_env(job: JobSpec, host_env: Mapping[str, str]) -> dict[str, str]:
    """Build the strictly whitelisted environment dictionary injected into the job."""
    result: dict[str, str] = {
        "CI": "true",
        "PEANUTS_LOCAL_CI": "1",
    }
    for k, v in job.env:
        if "\x00" in k or "\r" in k or "\n" in k or "\x00" in v or "\r" in v or "\n" in v:
            raise SandboxError(f"Job env variable {k!r} contains NUL or newline characters")
        result[k] = v
    for var in job.pass_env:
        if var.upper() in FORBIDDEN_PASS_ENV_NAMES:
            continue
        if var in host_env:
            val = host_env[var]
            if "\x00" in val or "\r" in val or "\n" in val:
                raise SandboxError(
                    f"Host pass_env variable {var!r} contains NUL or newline characters (unsafe for --env-file)"
                )
            result[var] = val
    return result


def build_docker_command(
    job: JobSpec,
    *,
    runner: RunnerDefaults,
    source_dir: Path,
    host_env: Mapping[str, str],
    container_name: str | None = None,
    run_id: str | None = None,
    env_file_dir: Path | None = None,
    write_env_file: bool = True,
) -> PreparedCommand:
    """Build a hardened `docker run` command without host credentials or root capabilities.

    F-01 / F-02 defense: container environment variables are written to an ephemeral `0600`
    `--env-file` and NEVER merged into the host `docker` CLI subprocess environment (`proc_env`),
    preventing `jobs.env` (`PATH`, `LD_PRELOAD`, `DOCKER_HOST`, `HOME`, etc.) from hijacking
    or breaking the host `docker` client while keeping secret values out of `/proc/<pid>/cmdline`.
    """
    if not job.image:
        raise SandboxError(f"Job {job.name!r} has backend='docker' but no image configured")

    container_workdir = "/workspace"
    if job.workdir:
        container_workdir = posixpath.normpath(posixpath.join("/workspace", job.workdir))

    argv: list[str] = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        f"--pids-limit={job.pids_limit}",
        f"--memory={job.memory}",
        f"--memory-swap={job.memory}",
        f"--cpus={job.cpus}",
        f"--network={job.network}",
        "--label",
        "peanuts.local_ci=true",
    ]
    if run_id:
        argv.extend(["--label", f"peanuts.run_id={run_id}"])
    if container_name:
        argv.extend(["--name", container_name])

    if job.read_only_root:
        argv.append("--read-only")
        argv.extend(["--tmpfs", f"/tmp:rw,noexec,nosuid,size={runner.tmpfs_size}"])

    if runner.run_as_non_root:
        uid = os.getuid() if hasattr(os, "getuid") else 65534
        gid = os.getgid() if hasattr(os, "getgid") else 65534
        if uid == 0:
            uid, gid = 65534, 65534
        argv.extend(["--user", f"{uid}:{gid}"])

    if job.gpus:
        argv.extend(["--gpus", job.gpus])

    argv.extend(["-v", f"{source_dir.resolve()}:/workspace:rw"])
    argv.extend(["-w", container_workdir])

    job_env = collect_safe_job_env(job, host_env)
    job_env.setdefault("HOME", "/tmp")
    job_env.setdefault("XDG_CACHE_HOME", "/tmp/.cache")

    # Host `docker` CLI environment is strictly isolated from `job_env` (F-01 / F-02):
    # `HOME` stays the host user's real home (~/.docker/config.json), and `PATH` only keeps
    # absolute host directories so relative repo paths (`.ci/bin`) can never hijack `docker`.
    proc_env: dict[str, str] = {}
    safe_host_path = _sanitize_host_path(host_env.get("PATH"))
    if safe_host_path is not None:
        proc_env["PATH"] = safe_host_path
    for k in ("HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        if k in host_env:
            proc_env[k] = host_env[k]

    pass_env_set = set(job.pass_env)
    display_argv = list(argv)
    safe_preview_keys = frozenset({"CI", "PEANUTS_LOCAL_CI", "HOME", "XDG_CACHE_HOME"})

    env_file_path: Path | None = None
    cleanup_paths: tuple[Path, ...] = ()
    if write_env_file:
        if env_file_dir is not None:
            env_file_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(env_file_dir, 0o700)
            except OSError:
                pass
        safe_job = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in job.name)
        fd, raw_env_path = tempfile.mkstemp(
            prefix=f"peanuts-ci-env-{safe_job}-",
            suffix=".env",
            dir=str(env_file_dir) if env_file_dir is not None else None,
        )
        env_file_path = Path(raw_env_path)
        cleanup_paths = (env_file_path,)
        try:
            os.chmod(env_file_path, 0o600)
            env_lines = "".join(f"{k}={v}\n" for k, v in sorted(job_env.items()))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(env_lines)
        except BaseException:
            try:
                env_file_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        argv.extend(["--env-file", str(env_file_path)])
    else:
        argv.extend(["--env-file", "<ephemeral-0600-env-file>"])

    display_argv.extend(["--env-file", "<ephemeral-0600-env-file>"])
    for k, v in sorted(job_env.items()):
        if k in pass_env_set or k not in safe_preview_keys:
            display_argv.extend(["-e", f"{k}=***"])
        else:
            display_argv.extend(["-e", f"{k}={v}"])

    argv.append(job.image)
    argv.extend(job.command)
    display_argv.append(job.image)
    display_argv.extend(job.command)

    return PreparedCommand(
        argv=tuple(argv),
        cwd=None,
        env=proc_env,
        display_argv=tuple(display_argv),
        container_name=container_name,
        env_file_path=env_file_path,
        cleanup_paths=cleanup_paths,
    )


def _prefix_uses_ssh_shell_concat(prefix: tuple[str, ...]) -> bool:
    if not prefix:
        return False
    # Inspect tokens (including wrapper prefixes like `env ... ssh ...` or `tailscale ssh ...`).
    for idx, tok in enumerate(prefix[:6]):
        name = Path(tok).name.lower()
        if name in _SSH_COMMAND_BINARIES:
            return True
        if name == "tailscale" and idx + 1 < len(prefix) and prefix[idx + 1].lower() == "ssh":
            return True
    return False


def _harden_vm_prefix(prefix: tuple[str, ...]) -> tuple[str, ...]:
    """Ensure SSH agent & port forwarding are explicitly disabled across SSH / gcloud / wrapper prefixes."""
    if not prefix:
        return prefix
    if has_ssh_agent_forwarding(prefix):
        raise SandboxError("Refusing VM command_prefix with SSH agent forwarding enabled (-A / -At / ForwardAgent=yes)")

    # Locate actual transport binary even if preceded by `env KEY=VAL ...`
    ssh_idx: int | None = None
    gcloud_ssh = False
    for idx, tok in enumerate(prefix[:6]):
        if tok == "--":
            break
        name = Path(tok).name.lower()
        if name == "ssh":
            ssh_idx = idx
            break
        if name == "gcloud" and "ssh" in [p.lower() for p in prefix[idx : idx + 5]]:
            gcloud_ssh = True
            break

    joined_compact = "".join(prefix).lower().replace(" ", "")
    has_no_fwd = "forwardagent=no" in joined_compact
    has_clear = "clearallforwardings=yes" in joined_compact

    if ssh_idx is not None:
        extra: list[str] = []
        if not has_no_fwd:
            extra.extend(["-o", "ForwardAgent=no"])
        if not has_clear:
            extra.extend(["-o", "ClearAllForwardings=yes"])
        if extra:
            return (*prefix[: ssh_idx + 1], *extra, *prefix[ssh_idx + 1 :])
        return prefix

    if gcloud_ssh:
        extra_g: list[str] = []
        if not has_no_fwd:
            extra_g.append("--ssh-flag=-oForwardAgent=no")
        if not has_clear:
            extra_g.append("--ssh-flag=-oClearAllForwardings=yes")
        if not extra_g:
            return prefix
        if "--" in prefix:
            sep_idx = prefix.index("--")
            return (*prefix[:sep_idx], *extra_g, *prefix[sep_idx:])
        return (*prefix, *extra_g)
    return prefix


def _pack_vm_payload_tar(source_dir: Path, exec_script_bytes: bytes) -> bytes:
    """Pack `source_dir` under `src/` plus an ephemeral `0700` `.peanuts-ci-exec.sh` launcher."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        exec_info = tarfile.TarInfo(name=".peanuts-ci-exec.sh")
        exec_info.size = len(exec_script_bytes)
        exec_info.mode = 0o700
        tf.addfile(exec_info, io.BytesIO(exec_script_bytes))

        # F-07: Always emit an explicit `src/` directory entry so empty repositories still have `$JOB_DIR/src`.
        src_dir_info = tarfile.TarInfo(name="src")
        src_dir_info.type = tarfile.DIRTYPE
        src_dir_info.mode = 0o700
        tf.addfile(src_dir_info)

        for entry in sorted(source_dir.iterdir()):
            tf.add(entry, arcname=posixpath.join("src", entry.name), recursive=True)
    return buf.getvalue()


def build_vm_command(
    job: JobSpec,
    *,
    vm_cfg: VMBackendConfig,
    source_dir: Path,
    run_id: str,
    host_env: Mapping[str, str],
    pack_stdin: bool = True,
) -> PreparedCommand:
    """Build a VM/SSH isolated runner command (e.g., Lima, Multipass, or dedicated GCP VM).

    Streams the clean source snapshot (`src/`) AND a `0700` self-deleting launcher script
    containing whitelisted `env -i --` assignments via stdin tar so `pass_env` secret
    values NEVER appear in host `/proc/<pid>/cmdline`. Uses `umask 077` + `mktemp -d`,
    `trap` cleanup on EXIT/INT/TERM/HUP, and remote `timeout -k 10` to prevent runaway jobs.
    """
    if not vm_cfg.command_prefix:
        raise SandboxError(f"Job {job.name!r} uses backend='vm' but [vm].command_prefix is empty")

    hardened_prefix = _harden_vm_prefix(vm_cfg.command_prefix)
    base_dir = vm_cfg.remote_workdir.rstrip("/") or "/tmp/peanuts-ci"
    safe_job = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in job.name)
    job_template = posixpath.join(base_dir, f"{run_id}-{safe_job}-XXXXXX")
    rel_exec_dir = posixpath.join("src", job.workdir) if job.workdir else "src"

    job_env = collect_safe_job_env(job, host_env)
    job_env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env_assigns = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(job_env.items()))
    cmd_str = " ".join(shlex.quote(arg) for arg in job.command)
    exec_script = (f'#!/bin/sh\nset -eu\nrm -f -- "$0"\nexec env -i -- {env_assigns} {cmd_str}\n').encode()

    cleanup_clause = "" if vm_cfg.keep_remote_workdir else "trap 'rm -rf -- \"$JOB_DIR\"' EXIT INT TERM HUP; "
    timeout_sec = max(1, int(job.timeout_seconds))
    remote_script = (
        f"set -eu; "
        f"umask 077; "
        f"mkdir -p -- {shlex.quote(base_dir)}; "
        f"JOB_DIR=$(mktemp -d {shlex.quote(job_template)}); "
        f"{cleanup_clause}"
        f'tar -xf - -C "$JOB_DIR"; '
        f'cd -- "$JOB_DIR/"{shlex.quote(rel_exec_dir)}; '
        f"if command -v timeout >/dev/null 2>&1; then "
        f'timeout -k 10 {timeout_sec} "$JOB_DIR/.peanuts-ci-exec.sh"; '
        f'else "$JOB_DIR/.peanuts-ci-exec.sh"; fi'
    )

    if _prefix_uses_ssh_shell_concat(hardened_prefix):
        # SSH / gcloud compute ssh / tailscale ssh concatenate remote args for the remote login shell;
        # quote `remote_script` once more so the outer shell passes it verbatim to `sh -c`.
        argv = (*hardened_prefix, f"sh -c {shlex.quote(remote_script)}")
    else:
        argv = (*hardened_prefix, "sh", "-c", remote_script)

    stdin_bytes = _pack_vm_payload_tar(source_dir, exec_script) if pack_stdin else None
    display_argv = (*hardened_prefix, "sh", "-c", f"<tar-stream(src + 0700 env-launcher) -> {base_dir}> && {cmd_str}")
    proc_env: dict[str, str] = {}
    safe_host_path = _sanitize_host_path(host_env.get("PATH"))
    if safe_host_path is not None:
        proc_env["PATH"] = safe_host_path
    for k in ("HOME", "CLOUDSDK_CONFIG"):
        if k in host_env:
            proc_env[k] = host_env[k]
    if vm_cfg.use_ssh_agent and "SSH_AUTH_SOCK" in host_env:
        proc_env["SSH_AUTH_SOCK"] = host_env["SSH_AUTH_SOCK"]
    return PreparedCommand(
        argv=argv,
        cwd=None,
        env=proc_env,
        stdin_bytes=stdin_bytes,
        display_argv=display_argv,
    )
