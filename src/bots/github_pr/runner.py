"""Event routing, rule matching, deduplication, and handler execution for the GitHub PR bot (stdlib only)."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from bots.github_pr.config import GitHubPRBotConfig, RuleConfig
from bots.github_pr.events import COMMAND_PLACEHOLDER_TOKENS, EventSource, PullRequestEvent, normalize_github_event
from bots.github_pr.outputs import OutputConfig, OutputDeliveryResult, dispatch_outputs, expand_env_vars
from bots.github_pr.state import PRStateStore

NowFn = Callable[[], datetime]
ResultCallback = Callable[["RuleResult"], None]
DeliveryStatus = Literal["accepted", "ping", "duplicate", "ignored"]

_KILL_GRACE_SECONDS = 5.0


def _default_now() -> datetime:
    return datetime.now(UTC)


def _sanitize_value(text: str) -> str:
    """Strip embedded NUL bytes that could break subprocess env/argv handling."""
    return text.replace("\x00", "")


def _apply_placeholders(text: str, replacements: dict[str, str]) -> str:
    rendered = text
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)
    return rendered


def event_passes_global_policy(config: GitHubPRBotConfig, event: PullRequestEvent) -> bool:
    """Check top-level global allowlists (`allowed_authors`, `allowed_senders`, `allowed_author_associations`, `ignore_forks`)."""
    if config.ignore_forks and event.pr_is_fork is True:
        return False

    if config.allowed_authors:
        if not event.pr_author or event.pr_author.lower() not in config.allowed_authors:
            return False

    if config.allowed_senders:
        if not event.sender or event.sender.lower() not in config.allowed_senders:
            return False

    if config.allowed_author_associations:
        if (
            event.author_association is None
            or event.author_association.upper() not in config.allowed_author_associations
        ):
            return False

    return True


def rule_matches_event(rule: RuleConfig, event: PullRequestEvent) -> bool:
    """Return True if a normalized `PullRequestEvent` matches all filters on `rule`."""
    if not rule.enabled:
        return False

    repo_lower = event.repository.lower()
    if not any(fnmatch.fnmatchcase(repo_lower, pat.lower()) for pat in rule.repos):
        return False

    if event.github_event not in rule.events:
        return False

    if rule.actions:
        action_matched = event.action in rule.actions or ("merged" in rule.actions and event.is_merged_event)
        if not action_matched:
            return False

    if rule.ignore_drafts and event.pr_draft is True:
        return False

    if rule.ignore_forks and event.pr_is_fork is True:
        return False

    if rule.base_branches:
        if not event.base_branch or not any(fnmatch.fnmatchcase(event.base_branch, pat) for pat in rule.base_branches):
            return False

    if rule.head_branches:
        if not event.head_branch or not any(fnmatch.fnmatchcase(event.head_branch, pat) for pat in rule.head_branches):
            return False

    if rule.labels:
        event_labels = {lbl.lower() for lbl in event.labels}
        if not any(lbl in event_labels for lbl in rule.labels):
            return False

    if rule.authors:
        if not event.pr_author or event.pr_author.lower() not in rule.authors:
            return False

    if rule.ignore_authors and event.pr_author and event.pr_author.lower() in rule.ignore_authors:
        return False

    if rule.senders:
        if not event.sender or event.sender.lower() not in rule.senders:
            return False

    if rule.ignore_senders and event.sender and event.sender.lower() in rule.ignore_senders:
        return False

    if rule.author_associations:
        if event.author_association is None or event.author_association.upper() not in rule.author_associations:
            return False

    if rule.review_states:
        if event.review_state is None or event.review_state.lower() not in rule.review_states:
            return False

    if rule.check_conclusions:
        if event.check_conclusion is None or event.check_conclusion.lower() not in rule.check_conclusions:
            return False

    return True


@dataclass(frozen=True)
class RuleResult:
    """Outcome of handling one normalized PR event with one matched rule."""

    rule_name: str
    event: PullRequestEvent
    has_command: bool
    started_at: datetime
    finished_at: datetime
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str | None = None
    skipped: bool = False
    output_results: tuple[OutputDeliveryResult, ...] = ()

    @property
    def succeeded(self) -> bool:
        if self.skipped:
            return True
        if not self.has_command:
            return self.error is None
        return self.returncode == 0 and not self.timed_out and self.error is None


@dataclass(frozen=True)
class DeliveryOutcome:
    """Immediate result of ingesting a raw GitHub webhook delivery."""

    status: DeliveryStatus
    delivery_id: str
    github_event: str
    matched_rules: tuple[str, ...] = ()
    results: tuple[RuleResult, ...] = ()
    detail: str = ""


class GitHubPRBot:
    """Event-driven GitHub Pull Request subscriber core (matcher, dedup, executor, outputs)."""

    def __init__(
        self,
        config: GitHubPRBotConfig,
        *,
        now_fn: NowFn | None = None,
        on_result: ResultCallback | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self._now_fn: NowFn = now_fn or _default_now
        self._on_result = on_result
        self._logger = logger or logging.getLogger("bots.github_pr")
        self._seen_deliveries: OrderedDict[str, None] = OrderedDict()
        self._pr_locks: dict[tuple[str, str, int | None], asyncio.Lock] = {}
        self._pr_lock_waiters: dict[tuple[str, str, int | None], int] = {}
        self._active_skip_keys: set[tuple[str, str, int | None]] = set()
        self._background_tasks: set[asyncio.Task[RuleResult]] = set()
        self.state_store: PRStateStore | None = (
            PRStateStore(config.state_file) if config.state_file is not None else None
        )

    def effective_outputs_for(self, rule: RuleConfig) -> tuple[OutputConfig, ...]:
        """Return the combined outputs (global defaults + rule-specific) for a rule."""
        if rule.inherit_outputs:
            return self.config.outputs + rule.outputs
        return rule.outputs

    def _is_duplicate_delivery(self, delivery_id: str) -> bool:
        limit = self.config.dedup_cache_size
        if limit <= 0 or not delivery_id:
            return False
        if delivery_id in self._seen_deliveries:
            self._seen_deliveries.move_to_end(delivery_id)
            return True
        self._seen_deliveries[delivery_id] = None
        while len(self._seen_deliveries) > limit:
            self._seen_deliveries.popitem(last=False)
        return False

    def _build_execution_context(
        self, rule: RuleConfig, event: PullRequestEvent
    ) -> tuple[str | tuple[str, ...], dict[str, str]]:
        assert rule.command is not None
        pr_num_str = "" if event.pr_number is None else str(event.pr_number)
        labels_str = ",".join(event.labels)
        draft_str = "" if event.pr_draft is None else str(event.pr_draft).lower()
        merged_str = "" if event.pr_merged is None else str(event.pr_merged).lower()
        fork_str = "" if event.pr_is_fork is None else str(event.pr_is_fork).lower()
        assoc_str = event.author_association or ""

        injected_env: dict[str, str] = {
            k: _sanitize_value(v)
            for k, v in {
                "GITHUB_PR_RULE_NAME": rule.name,
                "GITHUB_PR_DELIVERY_ID": event.delivery_id,
                "GITHUB_PR_SOURCE": event.source,
                "GITHUB_PR_EVENT": event.github_event,
                "GITHUB_PR_ACTION": event.action,
                "GITHUB_PR_REPO": event.repository,
                "GITHUB_PR_NUMBER": pr_num_str,
                "GITHUB_PR_TITLE": event.pr_title,
                "GITHUB_PR_URL": event.pr_url,
                "GITHUB_PR_STATE": event.pr_state,
                "GITHUB_PR_DRAFT": draft_str,
                "GITHUB_PR_MERGED": merged_str,
                "GITHUB_PR_IS_FORK": fork_str,
                "GITHUB_PR_AUTHOR": event.pr_author,
                "GITHUB_PR_SENDER": event.sender,
                "GITHUB_PR_AUTHOR_ASSOCIATION": assoc_str,
                "GITHUB_PR_BASE_BRANCH": event.base_branch,
                "GITHUB_PR_HEAD_BRANCH": event.head_branch,
                "GITHUB_PR_HEAD_SHA": event.head_sha,
                "GITHUB_PR_LABELS": labels_str,
                "GITHUB_PR_REVIEW_STATE": event.review_state or "",
                "GITHUB_PR_CHECK_NAME": event.check_name or "",
                "GITHUB_PR_CHECK_STATUS": event.check_status or "",
                "GITHUB_PR_CHECK_CONCLUSION": event.check_conclusion or "",
                "GITHUB_PR_COMMENT_URL": event.comment_url or "",
            }.items()
        }
        placeholders: dict[str, str] = {
            k: _sanitize_value(v)
            for k, v in {
                "{rule_name}": rule.name,
                "{delivery_id}": event.delivery_id,
                "{source}": event.source,
                "{github_event}": event.github_event,
                "{action}": event.action,
                "{repo}": event.repository,
                "{repository}": event.repository,
                "{pr_number}": pr_num_str,
                "{pr_title}": event.pr_title,
                "{pr_url}": event.pr_url,
                "{pr_state}": event.pr_state,
                "{pr_author}": event.pr_author,
                "{sender}": event.sender,
                "{author_association}": assoc_str,
                "{base_branch}": event.base_branch,
                "{head_branch}": event.head_branch,
                "{head_sha}": event.head_sha,
                "{labels}": labels_str,
                "{review_state}": event.review_state or "",
                "{check_name}": event.check_name or "",
                "{check_status}": event.check_status or "",
                "{check_conclusion}": event.check_conclusion or "",
                "{comment_url}": event.comment_url or "",
            }.items()
        }

        env = os.environ.copy()
        env.update(injected_env)
        for k, v in rule.env.items():
            env[k] = _sanitize_value(expand_env_vars(v))

        command: str | tuple[str, ...]
        if isinstance(rule.command, str):
            # Defense-in-depth against shell injection: never interpolate untrusted PR fields into shell strings.
            found = sorted(tok for tok in COMMAND_PLACEHOLDER_TOKENS if tok in rule.command)
            if found:
                raise ValueError(
                    f"Refusing to interpolate event placeholder(s) {found} into shell string command; "
                    "use array command = [...] or read GITHUB_PR_* env vars / stdin JSON"
                )
            command = rule.command
        else:
            command = tuple(_apply_placeholders(part, placeholders) for part in rule.command)

        return command, env

    async def _execute_rule_unlocked(
        self,
        rule: RuleConfig,
        event: PullRequestEvent,
        *,
        emit_outputs: bool = True,
    ) -> RuleResult:
        started_at = self._now_fn()
        has_command = rule.command is not None
        stdout_text = ""
        stderr_text = ""
        returncode: int | None = None
        timed_out = False
        error_msg: str | None = None

        self._logger.info(
            "rule=%s delivery=%s repo=%s pr=%s github_event=%s action=%s event=matched",
            rule.name,
            event.delivery_id,
            event.repository,
            event.pr_number,
            event.github_event,
            event.action,
        )

        if has_command:
            try:
                command, env = self._build_execution_context(rule, event)
                cwd = str(rule.cwd) if rule.cwd is not None else None
                stdin_bytes = (
                    (json.dumps(event.to_dict(), ensure_ascii=False) + "\n").encode("utf-8")
                    if rule.pass_event_stdin
                    else None
                )
                stdin_pipe = asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL

                if isinstance(command, str):
                    proc = await asyncio.create_subprocess_shell(
                        command,
                        cwd=cwd,
                        env=env,
                        stdin=stdin_pipe,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                else:
                    proc = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=cwd,
                        env=env,
                        stdin=stdin_pipe,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )

                try:
                    if rule.timeout_seconds is not None:
                        raw_out, raw_err = await asyncio.wait_for(
                            proc.communicate(input=stdin_bytes),
                            timeout=rule.timeout_seconds,
                        )
                    else:
                        raw_out, raw_err = await proc.communicate(input=stdin_bytes)
                    stdout_text = raw_out.decode("utf-8", errors="replace")
                    stderr_text = raw_err.decode("utf-8", errors="replace")
                    returncode = proc.returncode
                except TimeoutError:
                    timed_out = True
                    proc.terminate()
                    try:
                        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=_KILL_GRACE_SECONDS)
                    except TimeoutError:
                        proc.kill()
                        raw_out, raw_err = await proc.communicate()
                    stdout_text = raw_out.decode("utf-8", errors="replace")
                    stderr_text = raw_err.decode("utf-8", errors="replace")
                    returncode = proc.returncode
            except (OSError, ValueError) as exc:
                error_msg = str(exc)

        finished_at = self._now_fn()
        result = RuleResult(
            rule_name=rule.name,
            event=event,
            has_command=has_command,
            started_at=started_at,
            finished_at=finished_at,
            returncode=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            timed_out=timed_out,
            error=error_msg,
        )

        duration = (finished_at - started_at).total_seconds()
        if not has_command:
            self._logger.info("rule=%s delivery=%s event=handled status=matched", rule.name, event.delivery_id)
        elif result.succeeded:
            self._logger.info(
                "rule=%s delivery=%s event=handled status=ok rc=0 duration=%.3fs",
                rule.name,
                event.delivery_id,
                duration,
            )
        elif result.timed_out:
            self._logger.error(
                "rule=%s delivery=%s event=handled status=timeout timeout=%.3fs rc=%s duration=%.3fs",
                rule.name,
                event.delivery_id,
                rule.timeout_seconds,
                result.returncode,
                duration,
            )
        elif result.error is not None:
            self._logger.error(
                "rule=%s delivery=%s event=handled status=error error=%r duration=%.3fs",
                rule.name,
                event.delivery_id,
                result.error,
                duration,
            )
        else:
            self._logger.warning(
                "rule=%s delivery=%s event=handled status=failed rc=%s duration=%.3fs",
                rule.name,
                event.delivery_id,
                result.returncode,
                duration,
            )

        if emit_outputs:
            outputs = self.effective_outputs_for(rule)
            if outputs:
                deliveries = await dispatch_outputs(outputs, result, logger=self._logger)
                result = replace(result, output_results=tuple(deliveries))

        if self._on_result is not None:
            self._on_result(result)

        return result

    async def handle_rule(
        self,
        rule: RuleConfig,
        event: PullRequestEvent,
        *,
        emit_outputs: bool = True,
    ) -> RuleResult:
        """Execute one rule for an event respecting its per-PR concurrency policy."""
        key = (rule.name, event.repository.lower(), event.pr_number)

        if rule.concurrency == "allow":
            return await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)

        if rule.concurrency == "per_pr_skip":
            if key in self._active_skip_keys:
                now = self._now_fn()
                self._logger.warning(
                    "rule=%s delivery=%s repo=%s pr=%s event=skip reason=per_pr_running",
                    rule.name,
                    event.delivery_id,
                    event.repository,
                    event.pr_number,
                )
                return RuleResult(
                    rule_name=rule.name,
                    event=event,
                    has_command=rule.command is not None,
                    started_at=now,
                    finished_at=now,
                    returncode=None,
                    stdout="",
                    stderr="",
                    skipped=True,
                )
            self._active_skip_keys.add(key)
            try:
                return await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)
            finally:
                self._active_skip_keys.discard(key)

        # per_pr_queue: serialize runs for the same (rule, repo, pr_number)
        lock = self._pr_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._pr_locks[key] = lock
        self._pr_lock_waiters[key] = self._pr_lock_waiters.get(key, 0) + 1
        try:
            async with lock:
                return await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)
        finally:
            remaining = self._pr_lock_waiters.get(key, 1) - 1
            if remaining <= 0:
                self._pr_lock_waiters.pop(key, None)
                self._pr_locks.pop(key, None)
            else:
                self._pr_lock_waiters[key] = remaining

    async def ingest_webhook(
        self,
        github_event: str,
        payload: dict[str, object],
        *,
        delivery_id: str | None = None,
        source: EventSource = "webhook",
        wait: bool = False,
        emit_outputs: bool = True,
        deduplicate: bool = True,
    ) -> DeliveryOutcome:
        """Ingest a GitHub webhook event, match configured rules, and schedule/await execution."""
        event_name = github_event.strip().lower()
        resolved_delivery = (delivery_id or "").strip() or f"gen-{uuid.uuid4().hex[:12]}"

        if event_name == "ping":
            self._logger.info("delivery=%s source=%s event=ping", resolved_delivery, source)
            return DeliveryOutcome(
                status="ping",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="pong",
            )

        if deduplicate and self._is_duplicate_delivery(resolved_delivery):
            self._logger.info(
                "delivery=%s source=%s github_event=%s event=duplicate_ignored",
                resolved_delivery,
                source,
                event_name,
            )
            return DeliveryOutcome(
                status="duplicate",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="duplicate delivery",
            )

        normalized_events = normalize_github_event(
            event_name,
            payload,
            delivery_id=resolved_delivery,
            source=source,
            received_at=self._now_fn(),
        )
        if not normalized_events:
            self._logger.debug(
                "delivery=%s source=%s github_event=%s event=ignored reason=not_pr_event",
                resolved_delivery,
                source,
                event_name,
            )
            return DeliveryOutcome(
                status="ignored",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="not a supported PR event",
            )

        if self.state_store is not None:
            for pr_event in normalized_events:
                if pr_event.github_event == "pull_request":
                    if event_passes_global_policy(self.config, pr_event):
                        self.state_store.record_event(pr_event, allow_stub_pr=True)
                elif pr_event.github_event in ("check_run", "status"):
                    if not (self.config.ignore_forks and pr_event.pr_is_fork is True):
                        self.state_store.record_event(pr_event, allow_stub_pr=not self.config.allowed_authors)

        allowed_events = [ev for ev in normalized_events if event_passes_global_policy(self.config, ev)]
        if not allowed_events:
            self._logger.info(
                "delivery=%s source=%s github_event=%s repo=%s sender=%s event=ignored reason=global_allowlist",
                resolved_delivery,
                source,
                event_name,
                normalized_events[0].repository,
                normalized_events[0].sender,
            )
            return DeliveryOutcome(
                status="ignored",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="blocked by global allowlist / fork policy",
            )

        matched_pairs: list[tuple[RuleConfig, PullRequestEvent]] = []
        for pr_event in allowed_events:
            for rule in self.config.rules:
                if rule_matches_event(rule, pr_event):
                    matched_pairs.append((rule, pr_event))

        if not matched_pairs:
            self._logger.debug(
                "delivery=%s source=%s github_event=%s repo=%s event=ignored reason=no_matching_rule",
                resolved_delivery,
                source,
                event_name,
                normalized_events[0].repository,
            )
            return DeliveryOutcome(
                status="ignored",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="no matching rules",
            )

        matched_names = tuple(rule.name for rule, _ev in matched_pairs)

        if wait:
            results = await asyncio.gather(
                *(self.handle_rule(rule, pr_event, emit_outputs=emit_outputs) for rule, pr_event in matched_pairs)
            )
            return DeliveryOutcome(
                status="accepted",
                delivery_id=resolved_delivery,
                github_event=event_name,
                matched_rules=matched_names,
                results=tuple(results),
            )

        for rule, pr_event in matched_pairs:
            task: asyncio.Task[RuleResult] = asyncio.create_task(
                self.handle_rule(rule, pr_event, emit_outputs=emit_outputs),
                name=f"github-pr:{rule.name}:{resolved_delivery}",
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        return DeliveryOutcome(
            status="accepted",
            delivery_id=resolved_delivery,
            github_event=event_name,
            matched_rules=matched_names,
        )

    async def wait_for_pending(self) -> None:
        """Await all currently running background handler tasks (used during graceful shutdown)."""
        pending = [t for t in self._background_tasks if not t.done()]
        if pending:
            self._logger.info("Shutting down: waiting for %d running PR handler(s) to finish...", len(pending))
            await asyncio.gather(*pending, return_exceptions=True)
