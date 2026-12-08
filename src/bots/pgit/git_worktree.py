"""Git passthrough, commit/diff snapshot inspection, and isolated temporary Worktree helpers (stdlib only)."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import urllib.parse
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_SCP_REMOTE_RE = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
_SLUG_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class GitWorktreeError(RuntimeError):
    """Raised when a required Git or isolated Worktree operation fails."""


@dataclass(frozen=True)
class GitPushContext:
    """Resolved local repository, remote, branch, and commit SHA for a `pgit push`."""

    repo_root: Path
    remote: str
    branch: str
    head_sha: str
    github_repo: str


@dataclass(frozen=True)
class DiffContext:
    """Immutable commit & diff snapshot between `base_ref` and `head_sha`."""

    base_ref: str
    head_sha: str
    commit_log: str
    changed_files: tuple[str, ...]
    diff_stat: str
    diff_patch: str
    truncated: bool


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: float = 60.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        env=dict(env) if env is not None else None,
        check=False,
    )


def passthrough_git(git_args: Sequence[str], *, cwd: Path | None = None) -> int:
    """Execute real `git` inheriting standard streams for transparent CLI passthrough."""
    completed = subprocess.run(
        ["git", *git_args],
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    return int(completed.returncode)


def parse_github_repo_from_remote_url(remote_url: str, *, allowed_host: str | None = None) -> str:
    """Extract `owner/repo` from GitHub SSH or HTTPS remote URLs (returns `''` for non-GitHub hosts)."""
    cleaned = remote_url.strip()
    if not cleaned:
        return ""

    expected_host = (allowed_host or os.environ.get("GH_HOST") or "github.com").strip().lower()
    host = ""
    owner = ""
    repo = ""
    scp_match = _SCP_REMOTE_RE.match(cleaned)
    if scp_match and "://" not in cleaned:
        host = scp_match.group(1).strip().lower()
        parts = scp_match.group(2).strip("/").split("/")
        if len(parts) == 2:
            owner, repo = parts[0], parts[1]
    elif "://" in cleaned:
        try:
            parsed = urllib.parse.urlsplit(cleaned)
            host = (parsed.hostname or "").strip().lower()
            segs = [p for p in parsed.path.strip("/").split("/") if p]
            if len(segs) >= 2:
                owner, repo = segs[-2], segs[-1]
        except ValueError:
            return ""

    if host != expected_host:
        return ""

    repo = repo.removesuffix(".git")
    if (
        owner
        and repo
        and owner not in (".", "..")
        and repo not in (".", "..")
        and _SLUG_PART_RE.match(owner)
        and _SLUG_PART_RE.match(repo)
    ):
        return f"{owner}/{repo}"
    return ""


def _infer_remote_src_and_branch_from_push_args(
    push_args: Sequence[str],
    current_branch: str,
) -> tuple[str | None, str, str]:
    positional: list[str] = []
    skip_next = False
    flags_with_value = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
    for tok in push_args:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            continue
        if tok in flags_with_value:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        positional.append(tok)

    remote = positional[0] if positional else None
    src_ref = "HEAD"
    target_branch = current_branch
    if len(positional) >= 2:
        refspec = positional[1].lstrip("+")
        if ":" in refspec:
            src_part, dst = refspec.split(":", 1)
            if src_part.strip():
                src_ref = src_part.strip()
            dst_clean = dst.removeprefix("refs/heads/").strip()
            if dst_clean:
                target_branch = dst_clean
        else:
            src_clean = refspec.strip()
            if src_clean:
                src_ref = src_clean
            branch_clean = src_clean.removeprefix("refs/heads/")
            if branch_clean and branch_clean != "HEAD":
                target_branch = branch_clean
    return remote, src_ref, target_branch


def inspect_repo_context(cwd: Path, push_args: Sequence[str] = ()) -> GitPushContext:
    """Resolve `repo_root`, push `remote`, target `branch`, pushed `head_sha`, and `github_repo`."""
    top = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    if top.returncode != 0 or not top.stdout.strip():
        raise GitWorktreeError(f"Not inside a git working tree: {cwd}")
    repo_root = Path(top.stdout.strip()).resolve()

    br = _run_git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_root)
    current_branch = br.stdout.strip() if br.returncode == 0 else ""

    arg_remote, src_ref, target_branch = _infer_remote_src_and_branch_from_push_args(push_args, current_branch)
    sha_res = _run_git(["rev-parse", "--verify", f"{src_ref}^{{commit}}"], cwd=repo_root)
    if sha_res.returncode != 0 or not sha_res.stdout.strip():
        raise GitWorktreeError(f"Could not resolve pushed commit SHA for {src_ref!r}")
    head_sha = sha_res.stdout.strip()

    remote = arg_remote or ""
    if not remote and current_branch:
        for cfg_key in (
            f"branch.{current_branch}.pushRemote",
            "remote.pushDefault",
            f"branch.{current_branch}.remote",
        ):
            cfg_rem = _run_git(["config", "--get", cfg_key], cwd=repo_root)
            if cfg_rem.returncode == 0 and cfg_rem.stdout.strip():
                remote = cfg_rem.stdout.strip()
                break
    if not remote:
        cfg_def = _run_git(["config", "--get", "remote.pushDefault"], cwd=repo_root)
        remote = cfg_def.stdout.strip() if cfg_def.returncode == 0 and cfg_def.stdout.strip() else "origin"

    url_res = _run_git(["remote", "get-url", "--push", remote], cwd=repo_root)
    if url_res.returncode != 0:
        url_res = _run_git(["remote", "get-url", remote], cwd=repo_root)
    remote_url = url_res.stdout.strip() if url_res.returncode == 0 else ""
    if "://" in remote_url or "@" in remote_url or ":" in remote_url:
        github_repo = parse_github_repo_from_remote_url(remote_url)
    else:
        github_repo = parse_github_repo_from_remote_url(remote)

    return GitPushContext(
        repo_root=repo_root,
        remote=remote,
        branch=target_branch,
        head_sha=head_sha,
        github_repo=github_repo,
    )


def resolve_base_ref(repo_root: Path, remote: str, default_branch: str = "main") -> str:
    """Find the best available Git ref for diffing against `default_branch`."""
    candidates = [
        f"refs/remotes/{remote}/{default_branch}",
        f"{remote}/{default_branch}",
        default_branch,
        f"refs/remotes/{remote}/main",
        f"refs/remotes/{remote}/master",
        "main",
        "master",
    ]
    for ref in candidates:
        chk = _run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo_root)
        if chk.returncode == 0 and chk.stdout.strip():
            return ref
    return "HEAD~1"


def detect_pr_triggered_workflows(repo_root: Path, sha: str) -> bool:
    """Return True if `.github/workflows` at `sha` defines `pull_request` triggers."""
    ls = _run_git(["ls-tree", "-r", "--name-only", sha, "--", ".github/workflows"], cwd=repo_root)
    if ls.returncode != 0 or not ls.stdout.strip():
        return False
    for rel_path in ls.stdout.splitlines():
        rel = rel_path.strip()
        if not rel.endswith((".yml", ".yaml")):
            continue
        blob = _run_git(["show", f"{sha}:{rel}"], cwd=repo_root)
        if blob.returncode == 0 and "pull_request" in blob.stdout:
            return True
    return False


def collect_diff_context(
    repo_root: Path,
    base_ref: str,
    head_sha: str,
    *,
    max_diff_chars: int = 48_000,
) -> DiffContext:
    """Collect commit history and diff purely from Git object store (`base_ref...head_sha`)."""
    log_res = _run_git(["log", "--no-decorate", "--oneline", f"{base_ref}..{head_sha}"], cwd=repo_root)
    commit_log = log_res.stdout.strip() if log_res.returncode == 0 else ""
    if not commit_log:
        one = _run_git(["log", "-n", "1", "--no-decorate", "--oneline", head_sha], cwd=repo_root)
        commit_log = one.stdout.strip()

    names_res = _run_git(["diff", "--name-only", f"{base_ref}...{head_sha}"], cwd=repo_root)
    if names_res.returncode != 0:
        names_res = _run_git(["show", "--pretty=format:", "--name-only", head_sha], cwd=repo_root)
    changed_files = tuple(line.strip() for line in names_res.stdout.splitlines() if line.strip())

    stat_res = _run_git(["diff", "--stat", f"{base_ref}...{head_sha}"], cwd=repo_root)
    diff_stat = stat_res.stdout.strip() if stat_res.returncode == 0 else ""

    patch_res = _run_git(["diff", f"{base_ref}...{head_sha}"], cwd=repo_root)
    if patch_res.returncode != 0:
        patch_res = _run_git(["show", "--format=", head_sha], cwd=repo_root)
    raw_patch = patch_res.stdout
    truncated = len(raw_patch) > max_diff_chars
    diff_patch = (
        raw_patch[:max_diff_chars] + f"\n\n... [diff truncated at {max_diff_chars} chars] ...\n"
        if truncated
        else raw_patch
    )

    return DiffContext(
        base_ref=base_ref,
        head_sha=head_sha,
        commit_log=commit_log,
        changed_files=changed_files,
        diff_stat=diff_stat,
        diff_patch=diff_patch,
        truncated=truncated,
    )


@contextmanager
def isolated_worktree(repo_root: Path, sha: str, worktrees_root: Path, run_id: str) -> Generator[Path, None, None]:
    """Create a detached temporary worktree at `sha` and guarantee cleanup on exit."""
    worktrees_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(worktrees_root, 0o700)
    except OSError:
        pass
    safe_tag = re.sub(r"[^A-Za-z0-9._-]", "-", run_id)[:48]
    wt_path = (worktrees_root / f"{safe_tag}-{secrets.token_hex(3)}").resolve()

    add_res = _run_git(["worktree", "add", "--detach", "--quiet", str(wt_path), sha], cwd=repo_root)
    if add_res.returncode != 0:
        raise GitWorktreeError(f"Failed to create isolated worktree at {sha[:7]}: {add_res.stderr.strip()}")

    try:
        yield wt_path
    finally:
        _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
        _run_git(["worktree", "prune"], cwd=repo_root)


def extract_worktree_patch_bytes(wt_path: Path) -> bytes:
    """Capture byte-exact edits (including untracked files, CRLF, and binary diffs) inside `wt_path`."""
    _run_git(["add", "-N", "."], cwd=wt_path)
    diff_res = subprocess.run(
        ["git", "diff", "--binary", "HEAD"],
        cwd=str(wt_path),
        capture_output=True,
        timeout=60.0,
        check=False,
    )
    if diff_res.returncode != 0:
        err_txt = diff_res.stderr.decode("utf-8", errors="replace").strip()
        raise GitWorktreeError(f"Failed to extract diff from isolated worktree: {err_txt}")
    return diff_res.stdout


def extract_worktree_patch(wt_path: Path) -> str:
    """Capture all edits inside `wt_path` decoded as UTF-8 text."""
    return extract_worktree_patch_bytes(wt_path).decode("utf-8", errors="replace")


def commit_and_push_from_worktree(
    wt_path: Path,
    *,
    remote: str,
    branch: str,
    commit_message: str,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Commit isolated worktree edits and fast-forward push (`PEANUTS_PGIT_INTERNAL=1`) without force-pushing.

    Returns the newly pushed commit SHA, or `None` if the worktree had no modifications.
    """
    _run_git(["add", "-A"], cwd=wt_path)
    status = _run_git(["status", "--porcelain"], cwd=wt_path)
    if not status.stdout.strip():
        return None

    commit_res = _run_git(["commit", "-m", commit_message], cwd=wt_path)
    if commit_res.returncode != 0:
        raise GitWorktreeError(f"git commit failed in isolated worktree: {commit_res.stderr.strip()}")

    sha_res = _run_git(["rev-parse", "HEAD"], cwd=wt_path)
    if sha_res.returncode != 0 or not sha_res.stdout.strip():
        raise GitWorktreeError("Failed to read new commit SHA after autofix commit")
    new_sha = sha_res.stdout.strip()

    child_env = dict(os.environ if environ is None else environ)
    child_env["PEANUTS_PGIT_INTERNAL"] = "1"
    push_res = _run_git(
        ["push", remote, f"HEAD:refs/heads/{branch}"],
        cwd=wt_path,
        timeout=120.0,
        env=child_env,
    )
    if push_res.returncode != 0:
        raise GitWorktreeError(f"Fast-forward push to {remote}/{branch} rejected or failed: {push_res.stderr.strip()}")
    return new_sha


def apply_patch_to_repo(
    repo_root: Path,
    patch_path: Path,
    *,
    three_way: bool = False,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Validate and apply a saved `fix.patch` onto `repo_root`."""
    resolved_patch = patch_path.expanduser().resolve()
    if not resolved_patch.is_file():
        return False, f"Patch file not found: {resolved_patch}"
    if resolved_patch.stat().st_size == 0:
        return False, f"Patch file is empty: {resolved_patch}"

    extra = ["--3way"] if three_way else []
    chk = _run_git(["apply", "--check", *extra, str(resolved_patch)], cwd=repo_root)
    if chk.returncode != 0:
        return False, chk.stderr.strip() or "git apply --check failed"
    if dry_run:
        return True, f"Dry-run check passed for {resolved_patch}"

    app = _run_git(["apply", *extra, str(resolved_patch)], cwd=repo_root)
    if app.returncode != 0:
        return False, app.stderr.strip() or "git apply failed"
    return True, f"Applied patch {resolved_patch}"
