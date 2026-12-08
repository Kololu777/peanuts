"""Shared BYOT runner helpers: safe globs, scope matching, process group execution, and version probing."""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path

_GLOB_CHARS = frozenset({"*", "?", "["})

_ALWAYS_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        ".next",
        ".nuxt",
        ".turbo",
        ".tox",
    }
)
_ROOT_ONLY_IGNORE_DIRS: frozenset[str] = frozenset({"dist", "build", "target", "coverage"})


@lru_cache(maxsize=256)
def compile_glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob into an anchored regex where `*` does not cross `/`."""
    pat = pattern.replace("\\", "/")
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                if body.startswith("^"):
                    # Negated character class must not match path separator '/'.
                    out.append(f"[{body}/]")
                else:
                    out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def is_safe_regular_file(path: Path, root_resolved: Path) -> bool:
    """Return True iff `path` is a regular file (or symlink to a regular file inside `root_resolved`)."""
    try:
        lst = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode):
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                return False
            st = resolved.stat()
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode)
    return stat.S_ISREG(lst.st_mode)


def iter_glob_files(scoped_cwd: Path, pattern: str, *, root: Path | None = None) -> list[str]:
    """Return sorted relative POSIX paths matching `pattern`, skipping unsafe symlinks/special files."""
    if not scoped_cwd.is_dir():
        return []
    root_resolved = (root if root is not None else scoped_cwd).resolve()
    matched: list[str] = []
    for dirpath, dirnames, filenames in os.walk(scoped_cwd, followlinks=False):
        rel_dir = Path(dirpath).relative_to(scoped_cwd)
        is_root_dir = rel_dir == Path(".")
        dirnames[:] = sorted(
            d for d in dirnames if d not in _ALWAYS_IGNORE_DIRS and (not is_root_dir or d not in _ROOT_ONLY_IGNORE_DIRS)
        )
        for fname in sorted(filenames):
            rel_posix = fname if is_root_dir else f"{rel_dir.as_posix()}/{fname}"
            if compile_glob_regex(pattern).match(rel_posix) is not None:
                if is_safe_regular_file(Path(dirpath) / fname, root_resolved):
                    matched.append(rel_posix)
    return matched


def matches_when_exists(patterns: Sequence[str], scoped_cwd: Path, *, root: Path | None = None) -> bool:
    """Evaluate any-of `when_exists` patterns relative to `scoped_cwd` (pruning ignored dirs)."""
    if not patterns:
        return True
    if not scoped_cwd.is_dir():
        return False
    root_resolved = (root if root is not None else scoped_cwd).resolve()
    for pat in patterns:
        if any(ch in pat for ch in _GLOB_CHARS):
            if iter_glob_files(scoped_cwd, pat, root=root_resolved):
                return True
        else:
            candidate = scoped_cwd / pat
            if candidate.exists():
                try:
                    if candidate.resolve().is_relative_to(root_resolved):
                        return True
                except OSError:
                    continue
    return False


def strip_dot_slash(path_str: str) -> str:
    """Normalize separators and strip leading `./` and trailing `/` without stripping leading `.` of dotfiles."""
    s = path_str.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def matches_scope(path_str: str, scopes: Sequence[str], *, allow_empty: bool = False) -> bool:
    """Return True if `path_str` matches at least one normalized root-relative scope prefix."""
    if not scopes:
        return True
    if not path_str:
        return allow_empty
    norm = strip_dot_slash(path_str)
    for scope in scopes:
        clean = strip_dot_slash(scope)
        if not clean or clean == ".":
            return True
        if norm == clean or norm.startswith(clean + "/"):
            return True
    return False


def build_subprocess_env(extra_env: Mapping[str, str], *, drop_vars: Sequence[str] = ()) -> dict[str, str]:
    """Build deterministic subprocess environment with ANSI color disabled and optional dropped vars."""
    env = dict(os.environ)
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
    for var in drop_vars:
        env.pop(var, None)
    env.update(extra_env)
    env["NO_COLOR"] = "1"
    return env


def terminate_process_group(proc: subprocess.Popen[str]) -> tuple[str, str]:
    """Terminate the entire process group (POSIX) cleanly on timeout/interrupt and reap output."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    out = ""
    err = ""
    timed_out_grace = False
    try:
        out, err = proc.communicate(timeout=2.0)
    except subprocess.TimeoutExpired:
        timed_out_grace = True

    # Always SIGKILL the process group so detached grandchildren cannot survive even if leader exited.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass

    if timed_out_grace:
        try:
            out, err = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            out, err = "", ""

    return out or "", err or ""


def execute_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: int,
) -> tuple[int | None, str, str, bool, str | None]:
    """Run subprocess safely in a new session with SIGKILL group cleanup on timeout/interrupt."""
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            env=dict(env),
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        return None, "", "", False, str(exc)

    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        stdout, stderr = terminate_process_group(proc)
        return None, stdout, stderr, True, None
    except BaseException:
        terminate_process_group(proc)
        raise

    rc = proc.returncode
    assert isinstance(rc, int)
    return rc, stdout, stderr, False, None


def probe_version(
    bin_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    temp_prefix: str = "peanuts-probe-",
) -> str | None:
    """Safe version probe in an isolated empty temp directory (never passes `version` arg)."""
    probe_env = dict(os.environ) if env is None else dict(env)
    with tempfile.TemporaryDirectory(prefix=temp_prefix) as tmpdir:
        for flag in ("--version", "-V"):
            rc, out, err, timed_out, launch_err = execute_process(
                [str(bin_path), flag],
                cwd=Path(tmpdir),
                env=probe_env,
                timeout_s=5,
            )
            if launch_err is not None or timed_out:
                continue
            if rc == 0:
                text = (out or err or "").strip()
                if text:
                    return text.splitlines()[0].strip()[:120]
    return None


def report_exit_code_for_status(status: str) -> int:
    """Map unified report status (`error`, `failed`, `passed`, `skipped`) to CLI exit code."""
    if status == "error":
        return 2
    if status == "failed":
        return 1
    return 0
