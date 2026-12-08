"""Autonomous post-push pipeline worker (`pgit-agent`) with bounded autofix rounds (stdlib only)."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from bots.pgit.caller import ResumeRunner, deliver_to_caller
from bots.pgit.config import ActionKind, EffectivePolicy, LLMSpec, PGitConfig, RoleName
from bots.pgit.gh_ops import (
    CISnapshot,
    GhOpsError,
    GhRunner,
    GitHubReviewSnapshot,
    PRInfo,
    create_pr,
    find_open_pr,
    mark_pr_ready,
    post_pr_comment,
    resolve_default_branch,
    update_pr,
    wait_for_ci_and_github_reviews,
)
from bots.pgit.git_worktree import (
    DiffContext,
    GitWorktreeError,
    collect_diff_context,
    commit_and_push_from_worktree,
    detect_pr_triggered_workflows,
    extract_worktree_patch_bytes,
    isolated_worktree,
    resolve_base_ref,
)
from bots.pgit.outputs import deliver_all_outputs, send_desktop_notification
from bots.pgit.state import PGitStateStore, ReviewStateSummary, RunRecord, utc_now_iso
from bots.pgit.subagents import (
    LLMExecutor,
    LocalReviewResult,
    SubagentError,
    build_raw_failure_digest,
    create_default_llm_executor,
    fallback_pr_content,
    run_feedback_summarizer,
    run_local_review,
    run_pr_writer,
    run_worktree_fixer,
)


def _build_completion_event(rec: RunRecord, *, succeeded: bool) -> dict[str, object]:
    return {
        "schema_version": 1,
        "event": "pgit.run.completed",
        "run_id": rec.run_id,
        "repo_root": rec.repo_root,
        "github_repo": rec.github_repo,
        "branch": rec.branch,
        "initial_sha": rec.initial_sha,
        "final_sha": rec.current_sha,
        "role": rec.role,
        "llm_spec": rec.llm_spec,
        "status": rec.status,
        "outcome": rec.outcome,
        "succeeded": succeeded,
        "round": rec.round,
        "ci_status": rec.ci_status,
        "review_status": rec.review_status,
        "pr_number": rec.pr_number,
        "pr_url": rec.pr_url,
        "pr_is_draft": rec.pr_is_draft,
        "patch_path": rec.patch_path,
        "error": rec.error,
        "started_at": rec.created_at,
        "finished_at": rec.finished_at,
    }


def _describe_ci(ci_snap: CISnapshot) -> str:
    if ci_snap.overall == "none":
        return "CI チェック設定なし"
    total = len(ci_snap.checks)
    passed = sum(1 for c in ci_snap.checks if c.state == "passing")
    failed = sum(1 for c in ci_snap.checks if c.state == "failing")
    return f"{ci_snap.overall.upper()} ({passed}/{total} passed, {failed} failed)"


def _describe_reviews(gh_rev: GitHubReviewSnapshot, local_rev: LocalReviewResult | None) -> str:
    parts: list[str] = []
    if gh_rev.overall != "none":
        parts.append(f"GitHub Review: {gh_rev.overall} ({len(gh_rev.actionable_items())} actionable)")
    if local_rev is not None:
        parts.append(
            f"Local Sub-Agent: {local_rev.verdict} ({len(local_rev.blocking_findings())} blocking) — {local_rev.summary}"
        )
    return " / ".join(parts) if parts else "レビュー指摘なし"


def _combine_review_status(gh_rev: GitHubReviewSnapshot, local_rev: LocalReviewResult | None) -> ReviewStateSummary:
    has_local_blocking = local_rev is not None and bool(local_rev.blocking_findings())
    if gh_rev.overall == "findings" or has_local_blocking:
        return "findings"
    if gh_rev.overall == "pending":
        return "pending"
    if gh_rev.overall == "approved" or (local_rev is not None and local_rev.verdict == "approve"):
        return "approved"
    return "none"


def run_pgit_worker(
    *,
    run_id: str,
    config: PGitConfig,
    store: PGitStateStore,
    cli_role_override: RoleName | None = None,
    cli_llm_override: LLMSpec | None = None,
    gh_runner: GhRunner | None = None,
    llm_executor: LLMExecutor | None = None,
    resume_runner: ResumeRunner | None = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
) -> RunRecord:
    """Execute the full `pgit-agent` lifecycle for `run_id`."""
    log = logger or logging.getLogger("bots.pgit.worker")
    rec = store.get_run(run_id)
    if rec is None:
        raise KeyError(f"Unknown pgit run_id: {run_id}")
    if rec.status in ("cancelled", "superseded"):
        return rec

    repo_root = Path(rec.repo_root).resolve()
    policy: EffectivePolicy = config.resolve_policy(
        github_repo=rec.github_repo,
        repo_name=repo_root.name,
        cli_role=cli_role_override,
        cli_llm=cli_llm_override,
    )
    run_dir = store.run_dir(run_id)
    executor = llm_executor or create_default_llm_executor(caller_provider=rec.caller_provider)

    store.supersede_older_runs(repo_root=repo_root, branch=rec.branch, keep_run_id=run_id)
    rec = store.update_run(run_id, status="running", phase="starting", worker_pid=os.getpid())
    log.info("Started pgit-agent %s for %s @ %s (role=%s)", run_id, rec.branch, rec.current_sha[:7], policy.role)

    try:
        # Stage 1: Resolve base branch & ensure Draft PR early if needed for PR-CI / GitHub Review Bots
        store.update_run(run_id, phase="ensuring_pr")
        default_branch = (
            resolve_default_branch(rec.github_repo, repo_root, runner=gh_runner)
            if rec.github_repo
            else (rec.base_branch or "main")
        )
        base_ref = resolve_base_ref(repo_root, rec.remote, default_branch)
        current_sha = rec.current_sha
        current_round = rec.round

        pr_info: PRInfo | None = (
            find_open_pr(rec.github_repo, rec.branch, repo_root, runner=gh_runner) if rec.github_repo else None
        )

        if pr_info is None and rec.github_repo and policy.pr != "none":
            needs_early_pr = (
                policy.pr == "draft"
                or "github" in policy.review_by
                or detect_pr_triggered_workflows(repo_root, current_sha)
            )
            if needs_early_pr:
                init_diff = collect_diff_context(repo_root, base_ref, current_sha)
                init_pr_content = fallback_pr_content(
                    init_diff,
                    branch=rec.branch,
                    ci_summary="実行待ち (`pgit-agent` 監視中)",
                    review_summary="レビュー収集待ち",
                )
                try:
                    pr_info = create_pr(
                        rec.github_repo,
                        head=rec.branch,
                        base=default_branch,
                        title=init_pr_content.title,
                        body=init_pr_content.body,
                        draft=True,
                        cwd=repo_root,
                        runner=gh_runner,
                    )
                    log.info("Created early Draft PR #%s (%s)", pr_info.number, pr_info.url)
                    for comment_body in policy.summon:
                        post_pr_comment(rec.github_repo, pr_info.number, comment_body, repo_root, runner=gh_runner)
                except GhOpsError as exc:
                    log.warning("Could not create early Draft PR (continuing commit-level watch): %s", exc)

        store.update_run(
            run_id,
            base_branch=default_branch,
            pr_number=pr_info.number if pr_info else None,
            pr_url=pr_info.url if pr_info else None,
            pr_is_draft=pr_info.is_draft if pr_info else False,
        )

        # Stage 2..4: Multi-round Watch -> Judge -> Act loop
        while True:
            latest = store.get_run(run_id)
            if latest is not None and latest.status in ("cancelled", "superseded"):
                log.info("Run %s marked %s; stopping worker.", run_id, latest.status)
                return latest

            round_since_iso = utc_now_iso()
            diff_ctx: DiffContext = collect_diff_context(repo_root, base_ref, current_sha)
            store.update_run(
                run_id,
                phase="watching_ci_and_review",
                current_sha=current_sha,
                round=current_round,
            )

            watch_gh_reviews = ("github" in policy.review_by) and (pr_info is not None) and bool(rec.github_repo)
            run_local_rev = "local" in policy.review_by

            def _do_local_review(
                snap_diff: DiffContext,
                snap_sha: str,
                enabled_local: bool,
            ) -> LocalReviewResult | None:
                if not enabled_local:
                    return None
                try:
                    with isolated_worktree(repo_root, snap_sha, store.worktrees_dir(), f"{run_id}-rev") as wt:
                        return run_local_review(
                            snap_diff,
                            branch=rec.branch,
                            spec=policy.llm_for("review"),
                            cwd=wt,
                            timeout=policy.agent_timeout_seconds,
                            executor=executor,
                        )
                except (SubagentError, GitWorktreeError) as exc:
                    log.warning("Local sub-agent review skipped due to error: %s", exc)
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_local: Future[LocalReviewResult | None] = pool.submit(
                    _do_local_review,
                    diff_ctx,
                    current_sha,
                    run_local_rev,
                )
                if rec.github_repo:
                    ci_snap, gh_rev = wait_for_ci_and_github_reviews(
                        repo=rec.github_repo,
                        sha=current_sha,
                        pr_number=pr_info.number if pr_info else None,
                        watch_github_reviews=watch_gh_reviews,
                        since_iso=round_since_iso,
                        summon_markers=policy.summon,
                        ci_timeout_seconds=policy.ci_timeout_seconds,
                        poll_interval_seconds=policy.ci_poll_interval_seconds,
                        bot_appear_timeout_seconds=policy.bot_appear_timeout_seconds,
                        bot_complete_timeout_seconds=policy.bot_complete_timeout_seconds,
                        cwd=repo_root,
                        runner=gh_runner,
                        clock_fn=clock_fn,
                        sleep_fn=sleep_fn,
                    )
                else:
                    ci_snap = CISnapshot(sha=current_sha, overall="none", checks=())
                    gh_rev = GitHubReviewSnapshot(overall="none", bot_seen=False, bot_in_progress=False, items=())
                local_rev = fut_local.result()

            combined_rev_status = _combine_review_status(gh_rev, local_rev)
            store.update_run(run_id, ci_status=ci_snap.overall, review_status=combined_rev_status)

            ci_failed = ci_snap.overall == "failing"
            ci_pending_timeout = ci_snap.overall == "pending"
            rev_pending_timeout = combined_rev_status == "pending"
            has_findings = combined_rev_status == "findings"

            # Happy Path: CI passed (or none), review settled, AND no actionable review findings
            if not ci_failed and not ci_pending_timeout and not rev_pending_timeout and not has_findings:
                store.update_run(run_id, phase="publishing_pr")
                ci_desc = _describe_ci(ci_snap)
                rev_desc = _describe_reviews(gh_rev, local_rev)
                pr_content = run_pr_writer(
                    diff_ctx,
                    branch=rec.branch,
                    ci_summary=ci_desc,
                    review_summary=rev_desc,
                    spec=policy.llm_for("summary"),
                    cwd=repo_root,
                    timeout=policy.agent_timeout_seconds,
                    executor=executor,
                )

                outcome = "checks_passed"
                if rec.github_repo and policy.pr != "none":
                    if pr_info is None:
                        want_draft = policy.pr == "draft"
                        pr_info = create_pr(
                            rec.github_repo,
                            head=rec.branch,
                            base=default_branch,
                            title=pr_content.title,
                            body=pr_content.body,
                            draft=want_draft,
                            cwd=repo_root,
                            runner=gh_runner,
                        )
                        for comment_body in policy.summon:
                            post_pr_comment(rec.github_repo, pr_info.number, comment_body, repo_root, runner=gh_runner)
                        outcome = "pr_draft" if pr_info.is_draft else "pr_ready"
                    else:
                        update_pr(
                            rec.github_repo,
                            pr_info.number,
                            title=pr_content.title,
                            body=pr_content.body,
                            cwd=repo_root,
                            runner=gh_runner,
                        )
                        if pr_info.is_draft and policy.pr == "auto":
                            mark_pr_ready(rec.github_repo, pr_info.number, repo_root, runner=gh_runner)
                            pr_info = replace(pr_info, is_draft=False)
                        outcome = "pr_draft" if pr_info.is_draft else "pr_ready"

                summary_md = f"CI ({ci_desc}) とレビュー確認を通過しました。" + (
                    f"\nPR: {pr_info.url}" if pr_info else ""
                )
                (run_dir / "summary.md").write_text(summary_md + "\n", encoding="utf-8")
                deliver_to_caller(
                    store,
                    run_id=run_id,
                    caller_provider=rec.caller_provider,
                    caller_session_id=rec.caller_session_id,
                    caller_pid=rec.caller_pid,
                    repo_root=repo_root,
                    branch=rec.branch,
                    sha=current_sha,
                    kind="completed",
                    title=f"Push checks passed ({rec.branch})",
                    body_markdown=summary_md,
                    pr_url=pr_info.url if pr_info else None,
                    mode="inbox",
                )
                final_rec = store.update_run(
                    run_id,
                    status="completed",
                    phase="done",
                    pr_number=pr_info.number if pr_info else None,
                    pr_url=pr_info.url if pr_info else None,
                    pr_is_draft=pr_info.is_draft if pr_info else False,
                    summary_markdown=summary_md,
                    outcome=outcome,
                    finished_at=utc_now_iso(),
                )
                _emit_notifications(config, policy, final_rec, succeeded=True)
                return final_rec

            # Failure / Findings / Timeout Path: select configured action
            if ci_pending_timeout or rev_pending_timeout:
                chosen_action: ActionKind = "report"
                escalation_note = "> CI またはレビュー待機がタイムアウト（未完了 `pending`）したため、Ready 昇格を見送り元の Agent へ通知します。\n\n"
            else:
                chosen_action = policy.on_ci_fail if ci_failed else policy.on_review
                escalation_note = ""
            if chosen_action == "autofix" and current_round >= policy.max_autofix_rounds:
                chosen_action = "report"
                escalation_note = (
                    f"> 自動修正上限 (`max_autofix_rounds = {policy.max_autofix_rounds}`) に達したため、"
                    "自動 push を停止して元の Agent へ引き継ぎます。\n\n"
                )

            raw_digest = build_raw_failure_digest(
                ci_snapshot=ci_snap,
                gh_reviews=gh_rev,
                local_review=local_rev,
            )

            # Action A: Autofix & fast-forward push in isolated worktree (`autopilot`)
            if chosen_action == "autofix":
                store.update_run(run_id, phase="fixing")
                new_sha: str | None = None
                fix_note = ""
                try:
                    with isolated_worktree(repo_root, current_sha, store.worktrees_dir(), f"{run_id}-fix") as wt:
                        fix_out = run_worktree_fixer(
                            wt_path=wt,
                            branch=rec.branch,
                            sha=current_sha,
                            diff_ctx=diff_ctx,
                            failure_digest=raw_digest,
                            spec=policy.llm_for("fix"),
                            timeout=policy.agent_timeout_seconds,
                            executor=executor,
                        )
                        fix_note = fix_out.summary
                        new_sha = commit_and_push_from_worktree(
                            wt,
                            remote=rec.remote,
                            branch=rec.branch,
                            commit_message=fix_out.commit_message,
                        )
                except (SubagentError, GitWorktreeError) as exc:
                    log.warning("Autofix round failed; falling back to caller report: %s", exc)
                    escalation_note = f"> 自動修正中にエラーが発生したため元の Agent へ引き継ぎます: {exc}\n\n"

                if new_sha is not None:
                    current_round += 1
                    current_sha = new_sha
                    log.info("Autofix round %d pushed %s; re-watching CI & reviews", current_round, new_sha[:7])
                    store.update_run(
                        run_id,
                        round=current_round,
                        current_sha=new_sha,
                        summary_markdown=fix_note,
                    )
                    if pr_info is not None and rec.github_repo:
                        for comment_body in policy.summon:
                            post_pr_comment(rec.github_repo, pr_info.number, comment_body, repo_root, runner=gh_runner)
                    continue

                if not escalation_note:
                    escalation_note = "> 自動修正で有効な差分が生成されなかったため元の Agent へ引き継ぎます。\n\n"
                chosen_action = "report"

            # Summarize for `patch` (`copilot`) or `report` (`messenger`)
            summarized = run_feedback_summarizer(
                branch=rec.branch,
                sha=current_sha,
                ci_snapshot=ci_snap,
                gh_reviews=gh_rev,
                local_review=local_rev,
                spec=policy.llm_for("summary"),
                cwd=repo_root,
                timeout=policy.agent_timeout_seconds,
                executor=executor,
            )
            full_summary = f"{escalation_note}{summarized}".strip()

            patch_file: Path | None = None
            if chosen_action == "patch":
                store.update_run(run_id, phase="fixing")
                try:
                    with isolated_worktree(repo_root, current_sha, store.worktrees_dir(), f"{run_id}-patch") as wt:
                        fix_out = run_worktree_fixer(
                            wt_path=wt,
                            branch=rec.branch,
                            sha=current_sha,
                            diff_ctx=diff_ctx,
                            failure_digest=raw_digest,
                            spec=policy.llm_for("fix"),
                            timeout=policy.agent_timeout_seconds,
                            executor=executor,
                        )
                        patch_bytes = extract_worktree_patch_bytes(wt)
                        if patch_bytes.strip():
                            patch_file = run_dir / "fix.patch"
                            patch_file.write_bytes(patch_bytes)
                            full_summary = (
                                f"{full_summary}\n\n### 提案パッチ (`fix.patch`)\n"
                                f"{fix_out.summary}\n\n"
                                f"適用コマンド: `pgit agent apply {run_id}`"
                            )
                except (SubagentError, GitWorktreeError) as exc:
                    log.warning("Isolated worktree patch generation failed: %s", exc)
                    full_summary = f"{full_summary}\n\n> パッチ自動生成はスキップされました: {exc}"

            (run_dir / "summary.md").write_text(full_summary + "\n", encoding="utf-8")
            store.update_run(
                run_id,
                phase="delivering_to_caller",
                patch_path=str(patch_file) if patch_file else None,
                summary_markdown=full_summary,
            )

            issue_label = "CI 失敗" if ci_failed else "レビュー指摘"
            deliver_to_caller(
                store,
                run_id=run_id,
                caller_provider=rec.caller_provider,
                caller_session_id=rec.caller_session_id,
                caller_pid=rec.caller_pid,
                repo_root=repo_root,
                branch=rec.branch,
                sha=current_sha,
                kind="patch_ready" if patch_file is not None else "action_needed",
                title=f"{issue_label}: {rec.branch} @ {current_sha[:7]}",
                body_markdown=full_summary,
                patch_path=str(patch_file) if patch_file else None,
                pr_url=pr_info.url if pr_info else None,
                mode=policy.caller_return,
                resume_timeout_seconds=policy.agent_timeout_seconds,
                resume_runner=resume_runner,
            )

            outcome = "patch_proposed" if patch_file is not None else "caller_notified"
            final_rec = store.update_run(
                run_id,
                status="completed",
                phase="done",
                pr_number=pr_info.number if pr_info else None,
                pr_url=pr_info.url if pr_info else None,
                pr_is_draft=pr_info.is_draft if pr_info else False,
                patch_path=str(patch_file) if patch_file else None,
                summary_markdown=full_summary,
                outcome=outcome,
                finished_at=utc_now_iso(),
            )
            _emit_notifications(config, policy, final_rec, succeeded=False)
            return final_rec

    except Exception as exc:
        log.exception("Unhandled error in pgit-agent %s", run_id)
        failed_rec = store.update_run(
            run_id,
            status="failed",
            phase="done",
            outcome="error",
            error=str(exc),
            finished_at=utc_now_iso(),
        )
        _emit_notifications(config, policy, failed_rec, succeeded=False)
        return failed_rec


def _emit_notifications(
    config: PGitConfig,
    policy: EffectivePolicy,
    rec: RunRecord,
    *,
    succeeded: bool,
) -> None:
    if config.outputs:
        event = _build_completion_event(rec, succeeded=succeeded)
        deliver_all_outputs(config.outputs, event, succeeded=succeeded)
    if policy.desktop_notify:
        title = f"pgit ({rec.branch}): {rec.outcome or rec.status}"
        body = rec.pr_url or rec.summary_markdown[:180] or (rec.error or "")
        send_desktop_notification(title, body)
