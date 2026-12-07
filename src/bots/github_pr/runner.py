"""Event routing, rule matching, persistent deduplication, and hardened handler execution (stdlib only)."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import signal
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from bots.github_pr.config import ConfigError, GitHubPRBotConfig, RuleConfig, validate_array_command_placeholders
from bots.github_pr.events import COMMAND_PLACEHOLDER_TOKENS, EventSource, PullRequestEvent, normalize_github_event
from bots.github_pr.outputs import (
    BoundedStreamBuffer,
    OutputConfig,
    OutputDeliveryResult,
    dispatch_outputs,
    drain_stream_into,
    expand_env_vars,
    extract_env_var_names,
    filter_safe_child_env,
    write_stdin_safely,
)
from bots.github_pr.state import PRStateStore

NowFn = Callable[[], datetime]
ResultCallback = Callable[["RuleResult"], None]
DeliveryStatus = Literal["accepted", "ping", "duplicate", "ignored"]

_MAX_OUTPUT_BYTES = 1 * 1024 * 1024  # 1 MiB cap per stream
_MAX_BACKGROUND_TASKS = 128
_ALWAYS_STRIPPED_BOT_SECRETS = frozenset({"GITHUB_WEBHOOK_SECRET", "SMEE_URL"})
_PLACEHOLDER_RE = re.compile("|".join(re.escape(tok) for tok in sorted(COMMAND_PLACEHOLDER_TOKENS)))


def _default_now() -> datetime:
    return datetime.now(UTC)


def _sanitize_value(text: str) -> str:
    """Strip embedded NUL bytes that could break subprocess env/argv handling."""
    return text.replace("\x00", "")


def _apply_placeholders(text: str, replacements: dict[str, str]) -> str:
    """Single-pass placeholder substitution (prevents chained double-expansion)."""
    return _PLACEHOLDER_RE.sub(lambda m: replacements.get(m.group(0), m.group(0)), text)


def _extract_unlinked_check_event(
    event_name: str,
    payload: dict[str, object],
    *,
    delivery_id: str,
    source: EventSource,
    received_at: datetime,
) -> PullRequestEvent | None:
    """Extract a SHA-indexed check event when GitHub sends `check_run`/`check_suite` with `pull_requests: []`."""
    if event_name not in ("check_run", "check_suite"):
        return None
    repo_raw = payload.get("repository")
    if not isinstance(repo_raw, dict):
        return None
    repository = str(repo_raw.get("full_name") or "").strip()
    check_raw = payload.get("check_run" if event_name == "check_run" else "check_suite")
    if not repository or not isinstance(check_raw, dict):
        return None
    sha = str(check_raw.get("head_sha") or "").strip()
    name = str(check_raw.get("name") or "").strip()
    if not sha or not name:
        return None
    status_val = str(check_raw.get("status") or "").strip().lower() or None
    conclusion_val = str(check_raw.get("conclusion") or "").strip().lower() or None
    check_url = str(check_raw.get("html_url") or "").strip() or None
    check_ts = (
        str(
            check_raw.get("completed_at")
            or check_raw.get("updated_at")
            or check_raw.get("started_at")
            or check_raw.get("created_at")
            or ""
        ).strip()
        or None
    )
    raw_id = check_raw.get("id")
    check_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    suite_raw = check_raw.get("check_suite")
    suite_id: int | None = None
    if event_name == "check_run" and isinstance(suite_raw, dict):
        s_id = suite_raw.get("id")
        suite_id = s_id if isinstance(s_id, int) and not isinstance(s_id, bool) else None
    elif event_name == "check_suite":
        suite_id = check_id
    sender_raw = payload.get("sender")
    sender = str(sender_raw.get("login") or "").strip() if isinstance(sender_raw, dict) else ""
    return PullRequestEvent(
        delivery_id=delivery_id,
        github_event=event_name,
        action=str(payload.get("action") or "").strip().lower(),
        received_at=received_at,
        source=source,
        repository=repository,
        pr_number=None,
        sender=sender,
        head_sha=sha,
        check_name=name,
        check_status=status_val,
        check_conclusion=conclusion_val,
        comment_url=check_url,
        github_updated_at=check_ts,
        check_run_id=check_id,
        check_suite_id=suite_id,
    )


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        if hasattr(os, "killpg") and proc.pid is not None:
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


def event_passes_global_policy(config: GitHubPRBotConfig, event: PullRequestEvent) -> bool:
    """Check top-level global allowlists (`allowed_authors`, `allowed_senders`, `allowed_author_associations`, `ignore_forks`).

    `ignore_forks = True` is strictly fail-closed: events where `pr_is_fork` is `True` OR `None` (unknown,
    such as `issue_comment` / `status`) are rejected.
    """
    if config.ignore_forks is True and event.pr_is_fork is not False:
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

    if rule.ignore_forks is True and event.pr_is_fork is not False:
        return False

    if rule.base_branches:
        if not event.base_branch or not any(fnmatch.fnmatchcase(event.base_branch, pat) for pat in rule.base_branches):
            return False

    if rule.head_branches:
        if not event.head_branch or not any(fnmatch.fnmatchcase(event.head_branch, pat) for pat in rule.head_branches):
            return False

    if rule.labels:
        # On `pull_request: labeled`, match the newly added label (`added_label`) when present so adding an
        # unrelated label to a PR that already has `ok-to-test` does not re-trigger label-gated workflows.
        if event.github_event == "pull_request" and event.action == "labeled" and event.added_label is not None:
            if event.added_label.lower() not in rule.labels:
                return False
        else:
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


_COMMENT_OR_REVIEW_EVENTS = frozenset({"issue_comment", "pull_request_review", "pull_request_review_comment"})


def rule_executes_host_command(config: GitHubPRBotConfig, rule: RuleConfig) -> bool:
    """Return True if `rule` or any of its effective output sinks executes a host command."""
    if rule.command is not None:
        return True
    eff_outputs = (config.outputs + rule.outputs) if rule.inherit_outputs else rule.outputs
    return any(out.type == "command" for out in eff_outputs)


def rule_has_empty_command_allowlist(config: GitHubPRBotConfig, rule: RuleConfig) -> bool:
    """Return True when a command-executing rule has zero identity allowlists configured (fail-closed)."""
    if not rule_executes_host_command(config, rule):
        return False
    return not (
        config.allowed_authors
        or config.allowed_senders
        or config.allowed_author_associations
        or rule.authors
        or rule.senders
        or rule.author_associations
    )


def evaluate_rule_authorization(
    config: GitHubPRBotConfig,
    rule: RuleConfig,
    event: PullRequestEvent,
) -> tuple[bool, str]:
    """Evaluate global + rule-level security policy and filters (fail-closed when allowlists are blank).

    - `rule.ignore_forks` defaults to `None` (inherits `config.ignore_forks`, which defaults to `True`),
      while an explicit `ignore_forks = false` on a rule (e.g. maintainer `ok-to-test` label approval)
      allows fork PRs ONLY for that specific rule when its actor allowlist matches.
    - For any rule that executes a host command:
      * Leaving all identity allowlists blank blocks 100% of events (0 people allowed, fail-closed).
      * Comment/review events MUST match an actor allowlist (`senders` or `author_associations`);
        `allowed_authors` (PR author) alone NEVER authorizes third-party comments/reviews.
      * Even on PR/check events, if only `authors`/`allowed_authors` is set (no sender/association list),
        `event.sender` must also belong to that authors list so third parties cannot trigger commands.
    """
    if not rule.enabled:
        return False, "rule disabled"

    executes_cmd = rule_executes_host_command(config, rule)
    if rule.ignore_forks is not None:
        eff_ignore_forks = rule.ignore_forks
    elif config.ignore_forks is not None:
        eff_ignore_forks = config.ignore_forks
    else:
        # F-09: Command-executing rules default to `ignore_forks = True` (fail-closed)!
        eff_ignore_forks = executes_cmd

    if eff_ignore_forks and event.pr_is_fork is not False:
        return False, "blocked by fork policy"

    if config.allowed_authors:
        if not event.pr_author or event.pr_author.lower() not in config.allowed_authors:
            return False, "blocked by global allowed_authors"

    if config.allowed_senders:
        if not event.sender or event.sender.lower() not in config.allowed_senders:
            return False, "blocked by global allowed_senders"

    if config.allowed_author_associations:
        if (
            event.author_association is None
            or event.author_association.upper() not in config.allowed_author_associations
        ):
            return False, "blocked by global allowed_author_associations"

    if executes_cmd:
        if rule_has_empty_command_allowlist(config, rule):
            return False, "blocked: allowlist is empty for command rule (fail-closed)"

        has_explicit_sender_allowlist = bool(config.allowed_senders or rule.senders)
        has_assoc_allowlist = bool(config.allowed_author_associations or rule.author_associations)
        has_actor_allowlist = has_explicit_sender_allowlist or has_assoc_allowlist
        if event.github_event in _COMMENT_OR_REVIEW_EVENTS and not has_actor_allowlist:
            return (
                False,
                "blocked: comment/review command rule requires sender or author_association allowlist (fail-closed)",
            )
        # MED-05: On `edited` comments/reviews or `pull_request: synchronize` pushed by someone other than
        # the PR author, `author_association` reflects the original author rather than the current actor (`sender`),
        # so require an explicit `senders` allowlist rather than relying on `author_associations` alone.
        if (
            event.github_event in _COMMENT_OR_REVIEW_EVENTS
            and event.action == "edited"
            and has_assoc_allowlist
            and not has_explicit_sender_allowlist
        ):
            return (
                False,
                "blocked: edited comment/review command rule requires explicit senders allowlist (fail-closed)",
            )
        if (
            event.github_event == "pull_request"
            and event.action == "synchronize"
            and has_assoc_allowlist
            and not has_explicit_sender_allowlist
            and (not event.sender or not event.pr_author or event.sender.lower() != event.pr_author.lower())
        ):
            return (
                False,
                "blocked: synchronize by non-PR-author requires explicit senders allowlist (fail-closed)",
            )
        if not has_actor_allowlist:
            # Only PR author allowlists are configured -> require the event actor (`sender`) to match too!
            eff_authors = set(rule.authors) if rule.authors else set(config.allowed_authors)
            if config.allowed_authors and rule.authors:
                eff_authors = set(config.allowed_authors) & set(rule.authors)
            if not event.sender or event.sender.lower() not in eff_authors:
                return False, "blocked: event sender is not in allowed authors (fail-closed)"

    if not rule_matches_event(rule, event):
        return False, "no matching rules"

    return True, "authorized"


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
    """Event-driven GitHub Pull Request subscriber core (matcher, persistent dedup, executor, outputs)."""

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
        if config.server is not None and config.server.allow_unsigned:
            if any(rule_executes_host_command(config, r) for r in config.rules if r.enabled) or any(
                o.type == "command" for o in config.outputs
            ):
                raise ConfigError(
                    "[server].allow_unsigned = true is prohibited when any rule or output executes a host command"
                )
        self._inflight_deliveries: dict[str, asyncio.Future[bool]] = {}
        self._pr_locks: dict[tuple[str, str, int | str | None], asyncio.Lock] = {}
        self._pr_lock_waiters: dict[tuple[str, str, int | str | None], int] = {}
        self._active_skip_keys: set[tuple[str, str, int | str | None]] = set()
        self._background_tasks: set[asyncio.Task[RuleResult]] = set()
        self._reserved_bg_slots: int = 0
        self._worker_sem = asyncio.Semaphore(_MAX_BACKGROUND_TASKS)
        self.state_store: PRStateStore | None = (
            PRStateStore(config.state_file, max_deliveries=config.dedup_cache_size)
            if config.state_file is not None
            else None
        )
        # Identify env vars referenced by server secret so we strip them from child handler envs.
        self._bot_secret_env_vars: frozenset[str] = _ALWAYS_STRIPPED_BOT_SECRETS | (
            extract_env_var_names(config.server.secret) if config.server is not None else set()
        )

    def effective_outputs_for(self, rule: RuleConfig) -> tuple[OutputConfig, ...]:
        """Return the combined outputs (global defaults + rule-specific) for a rule."""
        if rule.inherit_outputs:
            return self.config.outputs + rule.outputs
        return rule.outputs

    def _check_seen_in_memory(self, delivery_id: str) -> bool:
        """Event-loop-only LRU check (never called from worker threads — F-08)."""
        limit = self.config.dedup_cache_size
        if limit <= 0 or not delivery_id:
            return False
        if delivery_id in self._seen_deliveries:
            self._seen_deliveries.move_to_end(delivery_id)
            return True
        return False

    def _has_seen_delivery(self, delivery_id: str) -> bool:
        if self._check_seen_in_memory(delivery_id):
            return True
        limit = self.config.dedup_cache_size
        if limit <= 0 or not delivery_id:
            return False
        if self.state_store is not None and self.state_store.has_seen_delivery(delivery_id):
            return True
        return False

    def _remember_deliveries_in_memory(self, delivery_keys: list[str]) -> None:
        limit = self.config.dedup_cache_size
        if limit <= 0:
            return
        for dk in delivery_keys:
            if not dk:
                continue
            self._seen_deliveries[dk] = None
            self._seen_deliveries.move_to_end(dk)
            while len(self._seen_deliveries) > limit:
                self._seen_deliveries.popitem(last=False)

    def _record_delivery_seen(self, delivery_id: str) -> None:
        limit = self.config.dedup_cache_size
        if limit <= 0 or not delivery_id:
            return
        # Persist to SQLite FIRST so if disk persistence fails (returning 500),
        # in-memory dedup is NOT poisoned and GitHub's redelivery will be processed.
        if self.state_store is not None:
            self.state_store.mark_delivery_seen(delivery_id)
        self._remember_deliveries_in_memory([delivery_id])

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
                "GITHUB_PR_ADDED_LABEL": event.added_label or "",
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

        # Strip host credential/secret environment variables by default; forward only explicit `pass_env`
        # (bot webhook secrets are NEVER passable even if listed in `pass_env`).
        env = filter_safe_child_env(os.environ, pass_env=rule.pass_env, never_pass=self._bot_secret_env_vars)
        env.update(injected_env)
        for k, v in rule.env.items():
            env[k] = _sanitize_value(expand_env_vars(v, never_pass=self._bot_secret_env_vars))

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
            # F-10: Reject array commands that still invoke a shell/interpreter `-c` or `ssh` with placeholders,
            # even if `RuleConfig` was constructed programmatically bypassing TOML parsing!
            try:
                validate_array_command_placeholders(rule.command, label=f"rule {rule.name!r}")
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
            # Never substitute untrusted event placeholders into command[0] (the executable path).
            rendered_parts = [rule.command[0]]
            after_end_of_options = False
            for part in rule.command[1:]:
                if part == "--":
                    after_end_of_options = True
                    rendered_parts.append(part)
                    continue
                has_placeholder = bool(_PLACEHOLDER_RE.search(part))
                rendered = _apply_placeholders(part, placeholders)
                if (
                    not after_end_of_options
                    and has_placeholder
                    and not part.startswith("-")
                    and rendered.startswith("-")
                ):
                    raise ValueError(
                        f"Refusing leading-dash option injection from placeholder arg {part!r} -> {rendered!r}; "
                        "insert '--' before positional arguments or use --flag={placeholder}"
                    )
                rendered_parts.append(rendered)
            command = tuple(rendered_parts)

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
                    (json.dumps(event.to_dict(), ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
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
                        start_new_session=True,
                    )
                else:
                    proc = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=cwd,
                        env=env,
                        stdin=stdin_pipe,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        start_new_session=True,
                    )

                out_buf = BoundedStreamBuffer(_MAX_OUTPUT_BYTES)
                err_buf = BoundedStreamBuffer(_MAX_OUTPUT_BYTES)
                stdin_task = asyncio.create_task(write_stdin_safely(proc, stdin_bytes))
                out_task = asyncio.create_task(drain_stream_into(proc.stdout, out_buf))
                err_task = asyncio.create_task(drain_stream_into(proc.stderr, err_buf))
                kill_grace = rule.kill_grace_seconds

                try:
                    # Wait ONLY on proc.wait() so pipe drain tasks are NOT cancelled on timeout
                    # and continue draining child output during the SIGTERM cleanup grace period.
                    if rule.timeout_seconds is not None:
                        await asyncio.wait_for(proc.wait(), timeout=rule.timeout_seconds)
                    else:
                        await proc.wait()
                    # MED-04: Bound post-exit pipe drain so detached grandchildren holding pipe FDs cannot hang forever.
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True),
                            timeout=5.0,
                        )
                    except TimeoutError:
                        _signal_process_group(proc, signal.SIGKILL)
                        for t in (stdin_task, out_task, err_task):
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
                    stdout_text = out_buf.to_text()
                    stderr_text = err_buf.to_text()
                    returncode = proc.returncode
                except TimeoutError:
                    timed_out = True
                    _signal_process_group(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=kill_grace)
                    except TimeoutError:
                        pass
                    # Always SIGKILL the entire process group after grace to eliminate surviving grandchildren.
                    _signal_process_group(proc, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=min(kill_grace, 5.0))
                    except TimeoutError:
                        pass
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True),
                            timeout=2.0,
                        )
                    except TimeoutError:
                        for t in (stdin_task, out_task, err_task):
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
                    stdout_text = out_buf.to_text()
                    stderr_text = err_buf.to_text()
                    returncode = proc.returncode
                except asyncio.CancelledError:
                    _signal_process_group(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=kill_grace)
                    except TimeoutError:
                        pass
                    _signal_process_group(proc, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
                    for t in (stdin_task, out_task, err_task):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(stdin_task, out_task, err_task, return_exceptions=True)
                    raise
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
                deliveries = await dispatch_outputs(
                    outputs,
                    result,
                    logger=self._logger,
                    extra_stripped_env=self._bot_secret_env_vars,
                )
                result = replace(result, output_results=tuple(deliveries))

        if self._on_result is not None:
            self._on_result(result)

        return result

    def _concurrency_key(self, rule: RuleConfig, event: PullRequestEvent) -> tuple[str, str, int | str | None]:
        # Avoid colliding unrelated `status` events (which have `pr_number=None`) across different commits.
        entity_key: int | str | None = event.pr_number
        if entity_key is None and event.head_sha:
            entity_key = f"sha:{event.head_sha.lower()}"
        return (rule.name, event.repository.lower(), entity_key)

    async def handle_rule(
        self,
        rule: RuleConfig,
        event: PullRequestEvent,
        *,
        emit_outputs: bool = True,
    ) -> RuleResult:
        """Execute one rule for an event respecting its per-PR concurrency policy."""
        key = self._concurrency_key(rule, event)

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

        # per_pr_queue: serialize runs for the same (rule, repo, pr/sha)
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

    def _has_configured_repos(self) -> bool:
        return bool(self.config.required_checks) or any(bool(rule.repos) for rule in self.config.rules)

    def _is_configured_repo(self, repository: str) -> bool:
        repo_lower = repository.lower()
        return any(
            fnmatch.fnmatchcase(repo_lower, pat.lower())
            for pat in (
                *self.config.required_checks.keys(),
                *(rpat for rule in self.config.rules for rpat in rule.repos),
            )
        )

    def _on_background_task_done(self, task: asyncio.Task[RuleResult]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._logger.error(
                "Unhandled exception in background PR handler task %s: %r",
                task.get_name(),
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _run_tracked_job(
        self,
        rule: RuleConfig,
        event: PullRequestEvent,
        *,
        emit_outputs: bool,
        job_id: int | None,
    ) -> RuleResult:
        """Execute a background rule job with FIFO per-PR locking BEFORE `running` DB transition (F-12 / MED-02)."""
        final_status = "failed"
        started_running = False
        cancelled_by_shutdown = False

        def _job_ok(res: RuleResult) -> bool:
            return res.succeeded and all(o.succeeded or o.skipped for o in res.output_results)

        try:
            key = self._concurrency_key(rule, event)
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
                    res_skip = RuleResult(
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
                    final_status = "done"
                    return res_skip
                self._active_skip_keys.add(key)
                try:
                    async with self._worker_sem:
                        started_running = True
                        if job_id is not None and self.state_store is not None:
                            await asyncio.to_thread(self.state_store.mark_job_status, job_id, "running")
                        result = await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)
                        final_status = "done" if _job_ok(result) else "failed"
                        return result
                finally:
                    self._active_skip_keys.discard(key)

            if rule.concurrency == "per_pr_queue":
                # Enqueue onto `lock` synchronously on the event loop BEFORE any `await to_thread(...)`
                # so task creation order is strictly preserved and queued jobs remain `queued` until active!
                lock = self._pr_locks.get(key)
                if lock is None:
                    lock = asyncio.Lock()
                    self._pr_locks[key] = lock
                self._pr_lock_waiters[key] = self._pr_lock_waiters.get(key, 0) + 1
                try:
                    async with lock:
                        async with self._worker_sem:
                            started_running = True
                            if job_id is not None and self.state_store is not None:
                                await asyncio.to_thread(self.state_store.mark_job_status, job_id, "running")
                            result = await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)
                            final_status = "done" if _job_ok(result) else "failed"
                            return result
                finally:
                    remaining = self._pr_lock_waiters.get(key, 1) - 1
                    if remaining <= 0:
                        self._pr_lock_waiters.pop(key, None)
                        self._pr_locks.pop(key, None)
                    else:
                        self._pr_lock_waiters[key] = remaining

            async with self._worker_sem:
                started_running = True
                if job_id is not None and self.state_store is not None:
                    await asyncio.to_thread(self.state_store.mark_job_status, job_id, "running")
                result = await self._execute_rule_unlocked(rule, event, emit_outputs=emit_outputs)
                final_status = "done" if _job_ok(result) else "failed"
                return result
        except asyncio.CancelledError:
            # MED-02: Never overwrite an unstarted or shutdown-interrupted durable job as `failed` —
            # preserve/restore `queued` so the next restart resumes it cleanly within `_MAX_RESUME_ATTEMPTS`.
            cancelled_by_shutdown = True
            final_status = "queued"
            raise
        finally:
            self._reserved_bg_slots = max(0, self._reserved_bg_slots - 1)
            if job_id is not None and self.state_store is not None:
                if cancelled_by_shutdown:
                    if started_running:
                        try:
                            self.state_store.mark_job_status(job_id, "queued")
                        except Exception:
                            self._logger.exception("Failed to restore interrupted durable job %d to queued", job_id)
                else:
                    try:
                        await asyncio.to_thread(self.state_store.mark_job_status, job_id, final_status)
                    except Exception:
                        self._logger.exception("Failed to update durable job %d status to %s", job_id, final_status)

    async def resume_pending_jobs(self, *, emit_outputs: bool = True) -> int:
        """Reload, re-authorize against current config (F-13), and schedule unfinished durable jobs."""
        if self.state_store is None:
            return 0
        unfinished = await asyncio.to_thread(self.state_store.claim_unfinished_jobs)
        if not unfinished:
            return 0
        rules_by_name = {r.name: r for r in self.config.rules if r.enabled}
        resumed = 0
        for pending in unfinished:
            rule = rules_by_name.get(pending.rule_name)
            if rule is None:
                await asyncio.to_thread(self.state_store.mark_job_status, pending.job_id, "failed")
                continue
            d = pending.event_dict
            raw_ts = str(d.get("received_at") or "")
            try:
                rec_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except ValueError:
                rec_dt = self._now_fn()
            raw_labels = d.get("labels")
            labels = tuple(str(x) for x in raw_labels) if isinstance(raw_labels, list) else ()
            pr_num_raw = d.get("pr_number")
            pr_num = pr_num_raw if isinstance(pr_num_raw, int) and not isinstance(pr_num_raw, bool) else None
            chk_id_raw = d.get("check_run_id")
            chk_id = chk_id_raw if isinstance(chk_id_raw, int) and not isinstance(chk_id_raw, bool) else None
            suite_id_raw = d.get("check_suite_id")
            suite_id = suite_id_raw if isinstance(suite_id_raw, int) and not isinstance(suite_id_raw, bool) else None
            src_raw = str(d.get("source") or "webhook")
            src: EventSource = "replay" if src_raw == "replay" else "webhook"
            pr_draft_raw = d.get("pr_draft")
            pr_merged_raw = d.get("pr_merged")
            pr_is_fork_raw = d.get("pr_is_fork")
            added_lbl_raw = d.get("added_label")
            ev = PullRequestEvent(
                delivery_id=str(d.get("delivery_id") or pending.delivery_id),
                github_event=str(d.get("github_event") or "pull_request"),
                action=str(d.get("action") or ""),
                received_at=rec_dt,
                source=src,
                repository=str(d.get("repository") or ""),
                pr_number=pr_num,
                pr_title=str(d.get("pr_title") or ""),
                pr_url=str(d.get("pr_url") or ""),
                pr_state=str(d.get("pr_state") or ""),
                pr_draft=pr_draft_raw if isinstance(pr_draft_raw, bool) else None,
                pr_merged=pr_merged_raw if isinstance(pr_merged_raw, bool) else None,
                pr_is_fork=pr_is_fork_raw if isinstance(pr_is_fork_raw, bool) else None,
                pr_author=str(d.get("pr_author") or ""),
                sender=str(d.get("sender") or ""),
                author_association=str(d["author_association"])
                if isinstance(d.get("author_association"), str)
                else None,
                base_branch=str(d.get("base_branch") or ""),
                head_branch=str(d.get("head_branch") or ""),
                head_sha=str(d.get("head_sha") or ""),
                labels=labels,
                added_label=str(added_lbl_raw) if isinstance(added_lbl_raw, str) and added_lbl_raw else None,
                before_sha=str(d.get("before_sha") or ""),
                review_state=str(d["review_state"]) if isinstance(d.get("review_state"), str) else None,
                check_name=str(d["check_name"]) if isinstance(d.get("check_name"), str) else None,
                check_status=str(d["check_status"]) if isinstance(d.get("check_status"), str) else None,
                check_conclusion=str(d["check_conclusion"]) if isinstance(d.get("check_conclusion"), str) else None,
                comment_body=str(d["comment_body"]) if isinstance(d.get("comment_body"), str) else None,
                comment_url=str(d["comment_url"]) if isinstance(d.get("comment_url"), str) else None,
                comment_path=str(d["comment_path"]) if isinstance(d.get("comment_path"), str) else None,
                github_updated_at=str(d["github_updated_at"]) if isinstance(d.get("github_updated_at"), str) else None,
                check_run_id=chk_id,
                check_suite_id=suite_id,
            )
            # F-13: Always re-evaluate current security policy & rule filters before executing resumed jobs!
            ok_auth, auth_reason = evaluate_rule_authorization(self.config, rule, ev)
            if not ok_auth:
                self._logger.warning(
                    "Refusing to resume durable job %d (rule=%s): %s",
                    pending.job_id,
                    rule.name,
                    auth_reason,
                )
                await asyncio.to_thread(self.state_store.mark_job_status, pending.job_id, "failed")
                continue

            self._reserved_bg_slots += 1
            task: asyncio.Task[RuleResult] = asyncio.create_task(
                self._run_tracked_job(rule, ev, emit_outputs=emit_outputs, job_id=pending.job_id),
                name=f"github-pr:resume:{rule.name}:{pending.job_id}",
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._on_background_task_done)
            resumed += 1
        if resumed:
            self._logger.info("Resumed %d unfinished durable PR handler job(s) from SQLite.", resumed)
        return resumed

    async def ingest_webhook(
        self,
        github_event: str,
        payload: dict[str, object],
        *,
        delivery_id: str | None = None,
        body_digest: str | None = None,
        source: EventSource = "webhook",
        wait: bool = False,
        emit_outputs: bool = True,
        deduplicate: bool = True,
    ) -> DeliveryOutcome:
        """Ingest a GitHub webhook event, atomically persist state/dedup/jobs in SQLite, and run rules."""
        event_name = github_event.strip().lower()
        resolved_delivery = (delivery_id or "").strip() or f"gen-{uuid.uuid4().hex[:12]}"
        dedup_keys: list[str] = []
        if deduplicate and self.config.dedup_cache_size > 0:
            if delivery_id and delivery_id.strip():
                dedup_keys.append(resolved_delivery)
            if body_digest and body_digest.strip():
                dedup_keys.append(body_digest.strip())
            dedup_keys = list(dict.fromkeys(dedup_keys))

        if event_name == "ping":
            self._logger.info("delivery=%s source=%s event=ping", resolved_delivery, source)
            return DeliveryOutcome(
                status="ping",
                delivery_id=resolved_delivery,
                github_event=event_name,
                detail="pong",
            )

        # F-08 + MED-01: Synchronously check in-memory LRU and coordinate concurrent in-flight deliveries
        # via Futures BEFORE the first `await` so duplicate retries NEVER get an early HTTP 200 before
        # persistence commits (and if the primary fails with 500, the retry proceeds instead of losing the event!).
        reserved_futures: list[tuple[str, asyncio.Future[bool]]] = []
        if dedup_keys:
            while True:
                pending_wait: list[asyncio.Future[bool]] = []
                for dk in dedup_keys:
                    if self._check_seen_in_memory(dk):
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
                    inflight_fut = self._inflight_deliveries.get(dk)
                    if inflight_fut is not None:
                        pending_wait.append(inflight_fut)
                if pending_wait:
                    outcomes = await asyncio.gather(*pending_wait, return_exceptions=True)
                    if any(o is True for o in outcomes):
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
                    continue
                loop = asyncio.get_running_loop()
                for dk in dedup_keys:
                    fut: asyncio.Future[bool] = loop.create_future()
                    self._inflight_deliveries[dk] = fut
                    reserved_futures.append((dk, fut))
                break

        reserved_slots_here = 0
        spawned_tasks = False
        delivery_persisted = False
        try:
            if dedup_keys and self.state_store is not None:
                for dk in dedup_keys:
                    if await asyncio.to_thread(self.state_store.has_seen_delivery, dk):
                        self._remember_deliveries_in_memory([dk])
                        delivery_persisted = True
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

            now_ts = self._now_fn()
            normalized_events = normalize_github_event(
                event_name,
                payload,
                delivery_id=resolved_delivery,
                source=source,
                received_at=now_ts,
            )
            if not normalized_events:
                events_tx: list[tuple[PullRequestEvent, bool]] = []
                if self.state_store is not None and event_name in ("check_run", "check_suite"):
                    unlinked = _extract_unlinked_check_event(
                        event_name,
                        payload,
                        delivery_id=resolved_delivery,
                        source=source,
                        received_at=now_ts,
                    )
                    # F-11(3): Record unlinked check_runs for configured repos even before PR creation!
                    if unlinked is not None and (
                        self._is_configured_repo(unlinked.repository)
                        or await asyncio.to_thread(
                            self.state_store.has_tracked_sha, unlinked.repository, unlinked.head_sha
                        )
                    ):
                        events_tx.append((unlinked, False))
                if self.state_store is not None and (events_tx or dedup_keys):
                    was_dup, _ = await asyncio.to_thread(
                        self.state_store.check_and_commit_delivery_transaction,
                        events_tx,
                        delivery_keys=dedup_keys,
                    )
                    if was_dup:
                        self._remember_deliveries_in_memory(dedup_keys)
                        delivery_persisted = True
                        return DeliveryOutcome(
                            status="duplicate",
                            delivery_id=resolved_delivery,
                            github_event=event_name,
                            detail="duplicate delivery",
                        )
                self._remember_deliveries_in_memory(dedup_keys)
                delivery_persisted = True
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

            matched_pairs: list[tuple[RuleConfig, PullRequestEvent]] = []
            rejection_reasons: list[str] = []
            for pr_event in normalized_events:
                for rule in self.config.rules:
                    ok, reason = evaluate_rule_authorization(self.config, rule, pr_event)
                    if ok:
                        matched_pairs.append((rule, pr_event))
                    elif reason.startswith("blocked"):
                        rejection_reasons.append(reason)

            # F-08: Reserve background task slots synchronously on the event loop BEFORE SQLite `await`
            # so concurrent webhook arrivals can NEVER exceed `_MAX_BACKGROUND_TASKS`!
            if matched_pairs and not wait:
                if self._reserved_bg_slots + len(matched_pairs) > _MAX_BACKGROUND_TASKS:
                    raise RuntimeError(f"Background handler queue saturated (limit={_MAX_BACKGROUND_TASKS})")
                self._reserved_bg_slots += len(matched_pairs)
                reserved_slots_here = len(matched_pairs)

            events_to_record: list[tuple[PullRequestEvent, bool]] = []
            if self.state_store is not None:
                has_identity_allowlist = bool(
                    self.config.allowed_authors
                    or self.config.allowed_senders
                    or self.config.allowed_author_associations
                )
                matched_pr_keys = {
                    (ev.repository.lower(), ev.pr_number) for _r, ev in matched_pairs if ev.pr_number is not None
                }
                has_configured_repos = self._has_configured_repos()
                for pr_event in normalized_events:
                    if pr_event.github_event == "pull_request" and pr_event.pr_number is not None:
                        is_tracked_pr = await asyncio.to_thread(
                            self.state_store.is_tracked_pr, pr_event.repository, pr_event.pr_number
                        )
                        is_matched = (pr_event.repository.lower(), pr_event.pr_number) in matched_pr_keys
                        repo_in_scope = (not has_configured_repos) or self._is_configured_repo(pr_event.repository)
                        if (
                            (repo_in_scope and event_passes_global_policy(self.config, pr_event))
                            or is_tracked_pr
                            or is_matched
                        ):
                            events_to_record.append((pr_event, True))
                    elif pr_event.github_event in ("check_run", "status"):
                        if self.config.ignore_forks is True and pr_event.pr_is_fork is True:
                            continue
                        is_configured_repo = self._is_configured_repo(pr_event.repository)
                        is_tracked = (
                            pr_event.pr_number is not None
                            and await asyncio.to_thread(
                                self.state_store.is_tracked_pr, pr_event.repository, pr_event.pr_number
                            )
                        ) or (
                            bool(pr_event.head_sha)
                            and await asyncio.to_thread(
                                self.state_store.has_tracked_sha, pr_event.repository, pr_event.head_sha
                            )
                        )
                        if (
                            is_tracked
                            or is_configured_repo
                            or not has_identity_allowlist
                            or event_passes_global_policy(self.config, pr_event)
                        ):
                            events_to_record.append((pr_event, not has_identity_allowlist))

            if not matched_pairs:
                if self.state_store is not None and (events_to_record or dedup_keys):
                    was_dup, _ = await asyncio.to_thread(
                        self.state_store.check_and_commit_delivery_transaction,
                        events_to_record,
                        delivery_keys=dedup_keys,
                    )
                    if was_dup:
                        self._remember_deliveries_in_memory(dedup_keys)
                        delivery_persisted = True
                        return DeliveryOutcome(
                            status="duplicate",
                            delivery_id=resolved_delivery,
                            github_event=event_name,
                            detail="duplicate delivery",
                        )
                self._remember_deliveries_in_memory(dedup_keys)
                delivery_persisted = True
                any_global_pass = any(event_passes_global_policy(self.config, ev) for ev in normalized_events)
                if not any_global_pass:
                    detail_msg = "blocked by global allowlist / fork policy"
                    self._logger.info(
                        "delivery=%s source=%s github_event=%s repo=%s sender=%s event=ignored reason=global_allowlist",
                        resolved_delivery,
                        source,
                        event_name,
                        normalized_events[0].repository,
                        normalized_events[0].sender,
                    )
                elif rejection_reasons:
                    detail_msg = rejection_reasons[0]
                    self._logger.info(
                        "delivery=%s source=%s github_event=%s repo=%s sender=%s event=ignored reason=%r",
                        resolved_delivery,
                        source,
                        event_name,
                        normalized_events[0].repository,
                        normalized_events[0].sender,
                        detail_msg,
                    )
                else:
                    detail_msg = "no matching rules"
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
                    detail=detail_msg,
                )

            # Persist PR/check updates, dedup keys, and durable pending_jobs in ONE atomic SQLite transaction!
            durable_job_specs = (
                [(resolved_delivery, rule.name, pr_event) for rule, pr_event in matched_pairs] if not wait else []
            )
            job_ids: list[int] = []
            if self.state_store is not None:
                was_dup, job_ids = await asyncio.to_thread(
                    self.state_store.check_and_commit_delivery_transaction,
                    events_to_record,
                    delivery_keys=dedup_keys,
                    pending_jobs=durable_job_specs,
                )
                if was_dup:
                    self._remember_deliveries_in_memory(dedup_keys)
                    delivery_persisted = True
                    return DeliveryOutcome(
                        status="duplicate",
                        delivery_id=resolved_delivery,
                        github_event=event_name,
                        detail="duplicate delivery",
                    )
            self._remember_deliveries_in_memory(dedup_keys)
            delivery_persisted = True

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

            spawned_tasks = True
            for idx, (rule, pr_event) in enumerate(matched_pairs):
                jid = job_ids[idx] if idx < len(job_ids) else None
                task: asyncio.Task[RuleResult] = asyncio.create_task(
                    self._run_tracked_job(rule, pr_event, emit_outputs=emit_outputs, job_id=jid),
                    name=f"github-pr:{rule.name}:{resolved_delivery}",
                )
                self._background_tasks.add(task)
                task.add_done_callback(self._on_background_task_done)

            return DeliveryOutcome(
                status="accepted",
                delivery_id=resolved_delivery,
                github_event=event_name,
                matched_rules=matched_names,
            )
        finally:
            if reserved_slots_here and not spawned_tasks:
                self._reserved_bg_slots = max(0, self._reserved_bg_slots - reserved_slots_here)
            for rk, rf in reserved_futures:
                if self._inflight_deliveries.get(rk) is rf:
                    self._inflight_deliveries.pop(rk, None)
                if not rf.done():
                    rf.set_result(delivery_persisted)

    async def wait_for_pending(self, *, timeout: float | None = None) -> None:
        """Await running background handler tasks respecting configured `kill_grace_seconds`."""
        pending = [t for t in self._background_tasks if not t.done()]
        if not pending:
            return
        grace = timeout if timeout is not None else max((r.kill_grace_seconds for r in self.config.rules), default=30.0)
        self._logger.info("Shutting down: waiting up to %.1fs for %d running PR handler(s)...", grace, len(pending))
        _done, still_running = await asyncio.wait(pending, timeout=grace)
        if still_running:
            self._logger.warning(
                "Cancelling %d lingering PR handler(s) after %.1fs shutdown grace", len(still_running), grace
            )
            for task in still_running:
                task.cancel()
            await asyncio.gather(*still_running, return_exceptions=True)
