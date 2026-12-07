"""Outbound-only GitHub PR poller for `skills.local_ci` (no inbound webhook/tunnel required, stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import os
import signal
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from skills.local_ci.config import LocalCIConfig, resolve_repo_jobs
from skills.local_ci.github_reporter import GHStatusRunner, _default_gh_runner
from skills.local_ci.models import (
    VALID_FULL_SHA_RE,
    GitHubTriggerContext,
    RunSummary,
    evaluate_trigger_security,
    is_valid_repo_slug,
)
from skills.local_ci.runner import CommandExecutor, LocalCIRunError, default_command_executor, run_ci
from skills.local_ci.sandbox import _git_env

MAX_POLL_STATE_ENTRIES = 1000


@dataclass(frozen=True)
class PollDecision:
    """Per-PR or watched-branch evaluation outcome during a single poll cycle."""

    pr_number: int
    head_sha: str
    pr_author: str
    action: str  # "ran" | "dry_run" | "skipped_seen" | "skipped_unauthorized" | "error"
    reason: str
    run_id: str | None = None
    overall: str | None = None
    branch: str | None = None


@dataclass(frozen=True)
class PollCycleResult:
    """Aggregate result of a single poll cycle."""

    repository: str
    checked_prs: int
    decisions: tuple[PollDecision, ...]
    error: str | None = None


class PollStateStore:
    """Atomic 0600 JSON store recording `(repo, pr_number, head_sha)` commits already processed."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        self._entries: dict[str, dict[str, str]] = {}
        self._load()

    @staticmethod
    def key_for(repository: str, pr_number: int, head_sha: str) -> str:
        return f"{repository.lower()}#{pr_number}:{head_sha.lower()}"

    @staticmethod
    def key_for_branch(repository: str, branch: str, head_sha: str) -> str:
        return f"{repository.lower()}@branch:{branch}:{head_sha.lower()}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict):
            entries = raw.get("processed")
            if isinstance(entries, dict):
                self._entries = {
                    str(k): {str(ek): str(ev) for ek, ev in v.items()}
                    for k, v in entries.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }

    def has_processed(self, repository: str, pr_number: int, head_sha: str) -> bool:
        return self.key_for(repository, pr_number, head_sha) in self._entries

    def has_processed_branch(self, repository: str, branch: str, head_sha: str) -> bool:
        return self.key_for_branch(repository, branch, head_sha) in self._entries

    def _record_key(self, key: str, *, run_id: str, overall: str) -> None:
        self._entries[key] = {
            "run_id": run_id,
            "overall": overall,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        if len(self._entries) > MAX_POLL_STATE_ENTRIES:
            # Drop oldest insertion-order keys first.
            excess = len(self._entries) - MAX_POLL_STATE_ENTRIES
            for old_key in list(self._entries.keys())[:excess]:
                self._entries.pop(old_key, None)
        self._save()

    def mark_processed(
        self,
        repository: str,
        pr_number: int,
        head_sha: str,
        *,
        run_id: str,
        overall: str,
    ) -> None:
        self._record_key(self.key_for(repository, pr_number, head_sha), run_id=run_id, overall=overall)

    def mark_processed_branch(
        self,
        repository: str,
        branch: str,
        head_sha: str,
        *,
        run_id: str,
        overall: str,
    ) -> None:
        self._record_key(self.key_for_branch(repository, branch, head_sha), run_id=run_id, overall=overall)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.tmp.{os.getpid()}")
        payload = json.dumps({"schema_version": 1, "processed": self._entries}, indent=2, ensure_ascii=False) + "\n"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _decode_paginated_json_lists(stdout: str) -> list[object]:
    """Decode one or more concatenated JSON arrays emitted by `gh api --paginate`."""
    if not stdout.strip():
        return []
    items: list[object] = []
    decoder = json.JSONDecoder()
    idx = 0
    length = len(stdout)
    while idx < length:
        while idx < length and stdout[idx].isspace():
            idx += 1
        if idx >= length:
            break
        chunk, idx = decoder.raw_decode(stdout, idx)
        if not isinstance(chunk, list):
            raise TypeError("Expected JSON list page from GitHub API.")
        items.extend(chunk)
    return items


def _resolve_label_approval_from_timeline(
    repository: str,
    pr_number: int,
    *,
    approval_labels: tuple[str, ...],
    allowed_senders: tuple[str, ...],
    runner: GHStatusRunner,
    timeout: float = 20.0,
) -> tuple[str, str] | None:
    """Verify via PR timeline that an allowed maintainer applied an approval label AFTER the latest commit.

    Returns `(actor_login, label_name)` if valid, or `None` if no post-commit maintainer approval exists.
    Any `committed` or `head_ref_force_pushed` event after the label revokes approval (fail-closed).
    """
    if not approval_labels or not allowed_senders:
        return None
    approval_lower = {lbl.lower() for lbl in approval_labels}
    sender_lower = {u.lower() for u in allowed_senders}

    cmd = [
        "gh",
        "api",
        "--paginate",
        "-H",
        "Accept: application/vnd.github+json",
        f"repos/{repository}/issues/{pr_number}/timeline?per_page=100",
    ]
    rc, stdout, _stderr = runner(cmd, timeout)
    if rc != 0 or not stdout.strip():
        return None
    try:
        events = _decode_paginated_json_lists(stdout)
    except (json.JSONDecodeError, TypeError):
        return None

    approved: tuple[str, str] | None = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("event") or "").strip().lower()
        if ev_type in ("committed", "head_ref_force_pushed"):
            # Any new commit or force-push revokes prior label approval!
            approved = None
            continue
        if ev_type == "labeled":
            lbl_obj = ev.get("label")
            actor_obj = ev.get("actor")
            lbl_name = str(lbl_obj.get("name") or "").strip() if isinstance(lbl_obj, dict) else ""
            actor_login = str(actor_obj.get("login") or "").strip() if isinstance(actor_obj, dict) else ""
            if lbl_name.lower() in approval_lower and actor_login.lower() in sender_lower:
                approved = (actor_login, lbl_name)
        elif ev_type == "unlabeled":
            lbl_obj = ev.get("label")
            lbl_name = str(lbl_obj.get("name") or "").strip() if isinstance(lbl_obj, dict) else ""
            if approved is not None and lbl_name.lower() == approved[1].lower():
                approved = None

    return approved


def _parse_open_pr(raw: dict[str, object], fallback_repo: str) -> GitHubTriggerContext | None:
    pr_num = raw.get("number")
    if not isinstance(pr_num, int) or isinstance(pr_num, bool) or pr_num <= 0:
        return None
    if str(raw.get("state") or "").strip().lower() != "open":
        return None
    head_raw = raw.get("head")
    base_raw = raw.get("base")
    user_raw = raw.get("user")
    head: dict[str, object] = head_raw if isinstance(head_raw, dict) else {}
    base: dict[str, object] = base_raw if isinstance(base_raw, dict) else {}
    user: dict[str, object] = user_raw if isinstance(user_raw, dict) else {}

    sha = str(head.get("sha") or "").strip()
    if not VALID_FULL_SHA_RE.match(sha):
        return None

    base_repo = base.get("repo")
    head_repo = head.get("repo")
    base_full = str(base_repo.get("full_name") or "").strip() if isinstance(base_repo, dict) else fallback_repo
    head_full = str(head_repo.get("full_name") or "").strip() if isinstance(head_repo, dict) else ""

    is_fork: bool | None = None
    if base_full and head_full:
        is_fork = head_full.lower() != base_full.lower()
    elif "repo" in head and head_repo is None:
        is_fork = True

    author = str(user.get("login") or "").strip()
    raw_assoc = raw.get("author_association")
    assoc = str(raw_assoc).strip().upper() if isinstance(raw_assoc, str) and raw_assoc.strip() else None

    labels_list: list[str] = []
    raw_labels = raw.get("labels")
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, dict):
                nm = str(item.get("name") or "").strip()
                if nm:
                    labels_list.append(nm)

    return GitHubTriggerContext(
        repository=base_full or fallback_repo,
        head_sha=sha,
        pr_number=pr_num,
        pr_author=author,
        sender=author,
        author_association=assoc,
        pr_is_fork=is_fork,
        head_branch=str(head.get("ref") or "").strip(),
        base_branch=str(base.get("ref") or "").strip(),
        pr_url=str(raw.get("html_url") or "").strip(),
        github_event="pull_request",
        action="synchronize",
        labels=tuple(labels_list),
        added_label=None,
    )


def poll_once(
    cfg: LocalCIConfig,
    *,
    repository: str,
    repo_root: Path,
    state_store: PollStateStore,
    fetch_fn: Callable[[Path, str, int | None], str] | None = None,
    report_github: bool = True,
    comment_pr: bool = False,
    dry_run: bool = False,
    executor: CommandExecutor = default_command_executor,
    gh_runner: GHStatusRunner = _default_gh_runner,
    on_summary: Callable[[RunSummary], None] | None = None,
) -> PollCycleResult:
    """Poll open PRs on `repository` once and run CI on any newly authorized `(pr_number, head_sha)`."""
    if not is_valid_repo_slug(repository):
        raise LocalCIRunError(f"Invalid repository slug for polling: {repository!r}")

    list_cmd = ["gh", "api", "--paginate", f"repos/{repository}/pulls?state=open&per_page=100"]
    rc, stdout, stderr = gh_runner(list_cmd, 20.0)
    if rc != 0:
        return PollCycleResult(
            repository=repository,
            checked_prs=0,
            decisions=(),
            error=f"Failed to list open PRs (`gh api` exit {rc}): {stderr.strip()}",
        )

    try:
        raw_prs = _decode_paginated_json_lists(stdout)
    except json.JSONDecodeError as exc:
        return PollCycleResult(
            repository=repository,
            checked_prs=0,
            decisions=(),
            error=f"Invalid JSON from GitHub pulls API: {exc}",
        )
    except TypeError:
        return PollCycleResult(
            repository=repository,
            checked_prs=0,
            decisions=(),
            error="Unexpected payload type from GitHub pulls API (expected JSON list).",
        )

    decisions: list[PollDecision] = []
    approval_lower = {lbl.lower() for lbl in cfg.security.approval_labels}

    for item in raw_prs:
        if not isinstance(item, dict):
            continue
        ctx = _parse_open_pr(item, repository)
        if ctx is None or ctx.pr_number is None:
            continue

        if state_store.has_processed(ctx.repository, ctx.pr_number, ctx.head_sha):
            decisions.append(
                PollDecision(
                    pr_number=ctx.pr_number,
                    head_sha=ctx.head_sha,
                    pr_author=ctx.pr_author,
                    action="skipped_seen",
                    reason="Already processed in local poll state.",
                )
            )
            continue

        # 1. Try standard author-based policy first (e.g. own PRs by Kololu777).
        eff_ctx = ctx
        sec = evaluate_trigger_security(cfg.security, eff_ctx)

        # 2. If rejected and PR carries an approval label (e.g. `ok-to-test`), verify via timeline
        #    that a trusted maintainer added that label AFTER the latest commit on this PR.
        if not sec.allowed and approval_lower and any(lbl.lower() in approval_lower for lbl in ctx.labels):
            approved = _resolve_label_approval_from_timeline(
                ctx.repository,
                ctx.pr_number,
                approval_labels=cfg.security.approval_labels,
                allowed_senders=cfg.security.allowed_senders,
                runner=gh_runner,
            )
            if approved is not None:
                actor_login, lbl_name = approved
                eff_ctx = GitHubTriggerContext(
                    repository=ctx.repository,
                    head_sha=ctx.head_sha,
                    pr_number=ctx.pr_number,
                    pr_author=ctx.pr_author,
                    sender=actor_login,
                    author_association=ctx.author_association,
                    pr_is_fork=ctx.pr_is_fork,
                    head_branch=ctx.head_branch,
                    base_branch=ctx.base_branch,
                    pr_url=ctx.pr_url,
                    github_event="pull_request",
                    action="labeled",
                    labels=ctx.labels,
                    added_label=lbl_name,
                )
                sec = evaluate_trigger_security(cfg.security, eff_ctx)

        if not sec.allowed:
            decisions.append(
                PollDecision(
                    pr_number=ctx.pr_number,
                    head_sha=ctx.head_sha,
                    pr_author=ctx.pr_author,
                    action="skipped_unauthorized",
                    reason=sec.reason,
                )
            )
            continue

        if dry_run:
            decisions.append(
                PollDecision(
                    pr_number=ctx.pr_number,
                    head_sha=ctx.head_sha,
                    pr_author=ctx.pr_author,
                    action="dry_run",
                    reason=sec.reason,
                )
            )
            continue

        try:
            run_cfg = cfg
            if cfg.jobs_from_repo is not None:
                if cfg.jobs_ref.startswith("origin/"):
                    ref_branch = cfg.jobs_ref[len("origin/") :]
                    if ref_branch and not ref_branch.startswith("-"):
                        subprocess.run(
                            ["git", "-c", "core.hooksPath=/dev/null", "fetch", "--no-tags", "origin", ref_branch],
                            cwd=repo_root,
                            env=_git_env(),
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            timeout=30.0,
                            check=False,
                        )
                run_cfg = resolve_repo_jobs(cfg, repo_root=repo_root, use_working_tree=False)
            target_ref = eff_ctx.head_sha
            if fetch_fn is not None:
                target_ref = fetch_fn(repo_root, eff_ctx.head_sha, eff_ctx.pr_number)
            summary = run_ci(
                run_cfg,
                repo_root=repo_root,
                commit_ref=target_ref,
                trigger=eff_ctx,
                verify_github_trigger=False,  # Just fetched live from GitHub API
                report_github=report_github,
                comment_pr=comment_pr,
                github_repo=eff_ctx.repository,
                github_sha=eff_ctx.head_sha,
                github_pr_number=eff_ctx.pr_number,
                base_ref=eff_ctx.base_branch or None,
                dry_run=False,
                executor=executor,
                gh_status_runner=gh_runner,
            )
            state_store.mark_processed(
                eff_ctx.repository,
                ctx.pr_number,
                eff_ctx.head_sha,
                run_id=summary.run_id,
                overall=summary.overall,
            )
            if on_summary is not None:
                on_summary(summary)
            decisions.append(
                PollDecision(
                    pr_number=ctx.pr_number,
                    head_sha=ctx.head_sha,
                    pr_author=ctx.pr_author,
                    action="ran",
                    reason=sec.reason,
                    run_id=summary.run_id,
                    overall=summary.overall,
                )
            )
        except Exception as exc:  # noqa: BLE001 - isolate per-PR failures so other PRs still run
            decisions.append(
                PollDecision(
                    pr_number=ctx.pr_number,
                    head_sha=ctx.head_sha,
                    pr_author=ctx.pr_author,
                    action="error",
                    reason=str(exc),
                )
            )

    pr_checked_count = len(decisions)

    # Also poll any configured trusted branches (e.g. `main`) for post-merge CI & baseline updates.
    if cfg.github.watch_branches:
        repo_allowed = bool(cfg.security.allowed_repos) and any(
            fnmatch.fnmatchcase(repository.lower(), pat.lower()) for pat in cfg.security.allowed_repos
        )
        for branch in cfg.github.watch_branches:
            if not repo_allowed:
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha="",
                        pr_author=f"branch:{branch}",
                        action="skipped_unauthorized",
                        reason=f"Repository {repository!r} is not in [security].allowed_repos.",
                        branch=branch,
                    )
                )
                continue

            encoded_branch = urllib.parse.quote(branch, safe="")
            br_cmd = ["gh", "api", f"repos/{repository}/branches/{encoded_branch}"]
            b_rc, b_out, b_err = gh_runner(br_cmd, 20.0)
            if b_rc != 0:
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha="",
                        pr_author=f"branch:{branch}",
                        action="error",
                        reason=f"Failed to query branch {branch!r} (`gh api` exit {b_rc}): {b_err.strip()}",
                        branch=branch,
                    )
                )
                continue

            try:
                br_payload = json.loads(b_out) if b_out.strip() else {}
            except json.JSONDecodeError as exc:
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha="",
                        pr_author=f"branch:{branch}",
                        action="error",
                        reason=f"Invalid JSON from GitHub branch API for {branch!r}: {exc}",
                        branch=branch,
                    )
                )
                continue

            commit_obj = br_payload.get("commit") if isinstance(br_payload, dict) else None
            branch_sha = str(commit_obj.get("sha") or "").strip() if isinstance(commit_obj, dict) else ""
            if not VALID_FULL_SHA_RE.match(branch_sha):
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha=branch_sha,
                        pr_author=f"branch:{branch}",
                        action="error",
                        reason=f"GitHub branch API returned invalid commit SHA for {branch!r}: {branch_sha!r}",
                        branch=branch,
                    )
                )
                continue

            if state_store.has_processed_branch(repository, branch, branch_sha):
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha=branch_sha,
                        pr_author=f"branch:{branch}",
                        action="skipped_seen",
                        reason="Already processed in local poll state.",
                        branch=branch,
                    )
                )
                continue

            if dry_run:
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha=branch_sha,
                        pr_author=f"branch:{branch}",
                        action="dry_run",
                        reason=f"Watched branch {branch!r} has new commit {branch_sha[:7]}.",
                        branch=branch,
                    )
                )
                continue

            try:
                # Best-effort sync of `origin/<branch>` so both snapshot checkout and `jobs_from_repo`
                # immediately see the newly merged commit on this branch.
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "fetch",
                        "--no-tags",
                        "origin",
                        f"refs/heads/{branch}:refs/remotes/origin/{branch}",
                    ],
                    cwd=repo_root,
                    env=_git_env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=30.0,
                    check=False,
                )
                run_cfg = cfg
                if cfg.jobs_from_repo is not None:
                    if cfg.jobs_ref.startswith("origin/"):
                        ref_branch = cfg.jobs_ref[len("origin/") :]
                        if ref_branch and ref_branch != branch and not ref_branch.startswith("-"):
                            subprocess.run(
                                ["git", "-c", "core.hooksPath=/dev/null", "fetch", "--no-tags", "origin", ref_branch],
                                cwd=repo_root,
                                env=_git_env(),
                                stdin=subprocess.DEVNULL,
                                capture_output=True,
                                timeout=30.0,
                                check=False,
                            )
                    run_cfg = resolve_repo_jobs(cfg, repo_root=repo_root, use_working_tree=False)

                target_ref = branch_sha
                if fetch_fn is not None:
                    target_ref = fetch_fn(repo_root, branch_sha, None)

                summary = run_ci(
                    run_cfg,
                    repo_root=repo_root,
                    checkout_mode_override="snapshot",
                    commit_ref=target_ref,
                    trigger=None,
                    verify_github_trigger=False,
                    report_github=report_github,
                    comment_pr=False,
                    github_repo=repository,
                    github_sha=branch_sha,
                    github_pr_number=None,
                    base_ref=None,
                    save_baseline_name=branch,
                    dry_run=False,
                    executor=executor,
                    gh_status_runner=gh_runner,
                )
                state_store.mark_processed_branch(
                    repository,
                    branch,
                    branch_sha,
                    run_id=summary.run_id,
                    overall=summary.overall,
                )
                if on_summary is not None:
                    on_summary(summary)
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha=branch_sha,
                        pr_author=f"branch:{branch}",
                        action="ran",
                        reason=f"Watched branch {branch!r} updated.",
                        run_id=summary.run_id,
                        overall=summary.overall,
                        branch=branch,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-branch failures so other branches/PRs continue
                decisions.append(
                    PollDecision(
                        pr_number=0,
                        head_sha=branch_sha,
                        pr_author=f"branch:{branch}",
                        action="error",
                        reason=str(exc),
                        branch=branch,
                    )
                )

    return PollCycleResult(
        repository=repository,
        checked_prs=pr_checked_count,
        decisions=tuple(decisions),
    )


def run_poll_loop(
    cfg: LocalCIConfig,
    *,
    repository: str,
    repo_root: Path,
    state_file: Path,
    interval_seconds: int = 60,
    once: bool = False,
    fetch_fn: Callable[[Path, str, int | None], str] | None = None,
    report_github: bool = True,
    comment_pr: bool = False,
    dry_run: bool = False,
    executor: CommandExecutor = default_command_executor,
    gh_runner: GHStatusRunner = _default_gh_runner,
    on_cycle: Callable[[PollCycleResult], None] | None = None,
    on_summary: Callable[[RunSummary], None] | None = None,
) -> int:
    """Poll open PRs continuously (or once) until SIGINT/SIGTERM."""
    stop_event = threading.Event()
    prev_sigterm = None
    prev_sigint = None
    in_main = True

    def _request_stop(_signum: int, _frame: object) -> None:
        stop_event.set()

    try:
        prev_sigterm = signal.signal(signal.SIGTERM, _request_stop)
        prev_sigint = signal.signal(signal.SIGINT, _request_stop)
    except ValueError:
        in_main = False

    store = PollStateStore(state_file)
    exit_code = 0
    try:
        while not stop_event.is_set():
            cycle = poll_once(
                cfg,
                repository=repository,
                repo_root=repo_root,
                state_store=store,
                fetch_fn=fetch_fn,
                report_github=report_github,
                comment_pr=comment_pr,
                dry_run=dry_run,
                executor=executor,
                gh_runner=gh_runner,
                on_summary=on_summary,
            )
            if on_cycle is not None:
                on_cycle(cycle)
            if cycle.error:
                print(f"[poll] ERROR: {cycle.error}", file=sys.stderr, flush=True)
                if once:
                    exit_code = 1
            if once:
                break
            stop_event.wait(timeout=max(5, interval_seconds))
    finally:
        if in_main:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
    return exit_code
