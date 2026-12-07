"""CLI entrypoint for the standalone GitHub PR subscriber bot (direct HTTP webhook only, stdlib only)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from bots.github_pr import __version__
from bots.github_pr.config import ConfigError, GitHubPRBotConfig, load_config
from bots.github_pr.events import SUPPORTED_GITHUB_EVENTS
from bots.github_pr.runner import GitHubPRBot, rule_executes_host_command, rule_has_empty_command_allowlist
from bots.github_pr.state import OverallStatus, PRStateStore
from bots.github_pr.webhook_server import WebhookServer

DEFAULT_EXAMPLE_TOML = r"""# Peanuts standalone GitHub PR subscriber bot configuration (event-driven HTTP webhook, zero polling)
# Run with: python -m bots.github_pr run -c github-pr.toml
# Or:       peanuts-bot-github-pr run -c github-pr.toml

log_level = "INFO"
dedup_cache_size = 1000

# Persistent SQLite PR & CI check status tracker + durable job queue + delivery deduplication
state_file = "./state/pr-status.db"

# Security allowlists (MUST stay above the first [table] header):
# Restrict who can trigger handlers/commands and block fork PRs (fail-closed).
# allowed_authors = ["owner"]
# allowed_senders = ["owner"]
# allowed_author_associations = ["OWNER", "MEMBER", "COLLABORATOR"]
ignore_forks = true

# Expected CI check names per repo (missing checks for a PR's head_sha show as NOT_RUN)
# [required_checks]
# "owner/repo" = ["pytest", "lint", "local-gpu-test"]

# Built-in HTTP Webhook Receiver (direct HTTP + HMAC-SHA256)
# For NAT traversal without port forwarding, forward raw HTTP bytes with:
#   - `gh webhook forward --repo owner/repo --events pull_request --url http://127.0.0.1:8787/webhook`
#   - Tailscale Funnel or Cloudflare Tunnel (`cloudflared`)
[server]
enabled = true
host = "127.0.0.1"
port = 8787
path = "/webhook"
health_path = "/healthz"
# Required whenever any enabled rule/output executes a command:
secret = "${GITHUB_WEBHOOK_SECRET}"

# Global output sinks (applied to all rules unless inherit_outputs = false)
[[outputs]]
name = "events-jsonl"
type = "jsonl"
path = "./outbox/pr-events.jsonl"
when = "always"

# Rule 1: Watch opened / updated / ready PRs on a specific repository
[[rules]]
name = "watch-my-repo-prs"
repos = ["owner/repo"]
events = ["pull_request"]
actions = ["opened", "reopened", "ready_for_review", "synchronize"]
authors = ["owner"]
senders = ["owner"]
ignore_drafts = true
ignore_authors = ["dependabot[bot]"]
concurrency = "per_pr_queue"
# Optional handler command (if allowlists are left blank on a `command` rule, all events are blocked fail-closed!)
command = ["echo", "--", "PR #{pr_number} ({action}) in {repo}: {pr_title} ({pr_url})"]
timeout_seconds = 60
kill_grace_seconds = 30

# Rule 2 (Optional): Approve external / fork PRs by adding `ok-to-test` label yourself (`sender = "owner"`)
# [[rules]]
# name = "ok-to-test-approval"
# repos = ["owner/repo"]
# events = ["pull_request"]
# actions = ["labeled"]
# labels = ["ok-to-test"]
# senders = ["owner"]
# ignore_forks = false
# concurrency = "per_pr_queue"
# command = ["echo", "--", "Approved {repo}#{pr_number} @ {head_sha}"]
"""


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    root = logging.getLogger()
    if root.handlers:
        root.setLevel(level)
        return
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )


def _resolve_config_path(raw_path: str | None) -> Path:
    candidate = raw_path or os.environ.get("GITHUB_PR_BOT_CONFIG")
    if not candidate:
        raise ConfigError("Config path is required (pass -c/--config or set GITHUB_PR_BOT_CONFIG)")
    return Path(candidate)


async def run_subscribers(
    config: GitHubPRBotConfig,
    *,
    bot: GitHubPRBot | None = None,
    stop_event: asyncio.Event | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Run the HTTP webhook receiver (`[server]`) until `stop_event` is set."""
    log = logger or logging.getLogger("bots.github_pr")
    pr_bot = bot or GitHubPRBot(config, logger=log)
    stopper = stop_event or asyncio.Event()

    server: WebhookServer | None = None

    try:
        # MED-03: Resume unfinished durable jobs BEFORE opening the HTTP listening socket so
        # newly arriving webhooks cannot race with `claim_unfinished_jobs()` and execute twice.
        await pr_bot.resume_pending_jobs()
        if config.server is not None and config.server.enabled:
            server = WebhookServer(config.server, pr_bot, logger=log.getChild("server"))
            await server.start()

        await stopper.wait()
    finally:
        stopper.set()
        if server is not None:
            await server.stop()
        await pr_bot.wait_for_pending()
        log.info("GitHub PR bot stopped.")


async def _run_with_signals(config: GitHubPRBotConfig) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_args: loop.call_soon_threadsafe(stop_event.set))

    await run_subscribers(config, stop_event=stop_event)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-bot-github-pr",
        description="Standalone event-driven GitHub PR subscriber bot (direct HTTP Webhook + HMAC-SHA256, zero external deps).",
    )
    parser.add_argument("--version", action="version", version=f"peanuts-bot-github-pr {__version__}")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    run_parser = subparsers.add_parser("run", help="Start the HTTP Webhook server.")
    run_parser.add_argument("-c", "--config", help="Path to TOML config file (or GITHUB_PR_BOT_CONFIG env var).")
    run_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override log_level from config.",
    )

    validate_parser = subparsers.add_parser("validate", help="Validate a TOML config file and exit.")
    validate_parser.add_argument("-c", "--config", help="Path to TOML config file (or GITHUB_PR_BOT_CONFIG env var).")

    list_parser = subparsers.add_parser("list", help="List configured PR subscription rules.")
    list_parser.add_argument("-c", "--config", help="Path to TOML config file (or GITHUB_PR_BOT_CONFIG env var).")

    status_parser = subparsers.add_parser(
        "status",
        help="Show tracked PR CI check statuses (distinguishing success / failure / pending / not_run).",
    )
    status_parser.add_argument("-c", "--config", help="Path to TOML config file (or GITHUB_PR_BOT_CONFIG env var).")
    status_parser.add_argument("--repo", help="Filter by repository glob pattern (e.g. 'owner/repo').")
    status_parser.add_argument("--pr", type=int, help="Filter by a specific PR number.")
    status_parser.add_argument(
        "--only",
        choices=["passing", "failing", "pending", "not_run"],
        help="Show only PRs with this overall status.",
    )
    status_parser.add_argument("--all", dest="include_closed", action="store_true", help="Include closed/merged PRs.")
    status_parser.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON.")

    replay_parser = subparsers.add_parser(
        "replay",
        help="Replay a local GitHub webhook JSON payload through configured rules.",
    )
    replay_parser.add_argument("-c", "--config", help="Path to TOML config file (or GITHUB_PR_BOT_CONFIG env var).")
    replay_parser.add_argument(
        "--event",
        required=True,
        choices=sorted(SUPPORTED_GITHUB_EVENTS | {"ping"}),
        help="GitHub webhook event name (X-GitHub-Event).",
    )
    replay_parser.add_argument(
        "--payload",
        required=True,
        help="Path to JSON payload file, or '-' to read from stdin.",
    )
    replay_parser.add_argument("--delivery-id", help="Optional X-GitHub-Delivery value for this replay.")
    replay_parser.add_argument(
        "--no-outputs",
        action="store_true",
        help="Skip configured output sinks (useful when testing locally).",
    )
    replay_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override log_level from config.",
    )

    init_parser = subparsers.add_parser("init", help="Write a starter github-pr.toml configuration file.")
    init_parser.add_argument("-o", "--output", default="github-pr.toml", help="Output path (default: github-pr.toml).")
    init_parser.add_argument("--force", action="store_true", help="Overwrite if the file already exists.")

    return parser


def _cmd_init(output: str, force: bool) -> int:
    target = Path(output).expanduser()
    if target.exists() and not force:
        print(f"Error: {target} already exists (pass --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_EXAMPLE_TOML, encoding="utf-8")
    print(f"Wrote starter config to {target}")
    return 0


def _cmd_validate(config_path: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    enabled_rules = sum(1 for r in cfg.rules if r.enabled)
    transports: list[str] = []
    if cfg.server is not None and cfg.server.enabled:
        transports.append(f"webhook=http://{cfg.server.host}:{cfg.server.port}{cfg.server.path}")
    for rule in cfg.rules:
        if not rule.enabled:
            continue
        if rule_has_empty_command_allowlist(cfg, rule):
            print(
                f"Warning: rule {rule.name!r} executes a command with empty allowlists; "
                "all events will be blocked (fail-closed) until senders/authors/author_associations is set.",
                file=sys.stderr,
            )
        if rule.ignore_forks is not None:
            eff_if = rule.ignore_forks
        elif cfg.ignore_forks is not None:
            eff_if = cfg.ignore_forks
        else:
            eff_if = rule_executes_host_command(cfg, rule)
        if eff_if and any(ev in ("issue_comment", "status") for ev in rule.events):
            print(
                f"Warning: rule {rule.name!r} listens to issue_comment/status while ignore_forks=true; "
                "GitHub omits fork metadata on those events so they will fail-close unless rule sets ignore_forks=false.",
                file=sys.stderr,
            )
    print(f"OK: {len(cfg.rules)} rule(s) loaded ({enabled_rules} enabled), subscribers=[{', '.join(transports)}]")
    return 0


def _cmd_list(config_path: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    if not cfg.rules:
        print("No rules configured.")
        return 0

    for rule in cfg.rules:
        state = "enabled" if rule.enabled else "disabled"
        repos = ",".join(rule.repos)
        events = ",".join(rule.events)
        actions = ",".join(rule.actions) if rule.actions else "*"
        if rule.command is None:
            cmd_display = "(outputs-only)"
        elif isinstance(rule.command, str):
            cmd_display = rule.command
        else:
            cmd_display = " ".join(rule.command)
        print(f"{rule.name}\t{state}\trepos={repos}\tevents={events}\tactions={actions}\tcmd={cmd_display}")
    return 0


def _cmd_replay(
    config_path: str | None,
    *,
    event_name: str,
    payload_path: str,
    delivery_id: str | None,
    emit_outputs: bool,
    log_level_override: str | None,
) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    _configure_logging(log_level_override or cfg.log_level)

    try:
        if payload_path == "-":
            raw_text = sys.stdin.read()
        else:
            raw_text = Path(payload_path).expanduser().read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Error reading payload: {exc}", file=sys.stderr)
        return 1

    if not isinstance(parsed, dict):
        print("Error: payload JSON must be an object", file=sys.stderr)
        return 1

    payload = {str(k): v for k, v in parsed.items()}
    bot = GitHubPRBot(cfg)
    outcome = asyncio.run(
        bot.ingest_webhook(
            event_name,
            payload,
            delivery_id=delivery_id,
            source="replay",
            wait=True,
            emit_outputs=emit_outputs,
            deduplicate=False,
        )
    )

    if outcome.status != "accepted":
        print(f"{outcome.status}: {outcome.detail}")
        return 0

    exit_code = 0
    for res in outcome.results:
        if res.stdout:
            sys.stdout.write(res.stdout)
        if res.stderr:
            sys.stderr.write(res.stderr)
        if not res.succeeded:
            exit_code = 124 if res.timed_out else (res.returncode if res.returncode else 1)
        elif any(not d.succeeded and not d.skipped for d in res.output_results):
            exit_code = 1
    return exit_code


def _cmd_status(
    config_path: str | None,
    *,
    repo: str | None,
    pr_number: int | None,
    only: str | None,
    include_closed: bool,
    as_json: bool,
) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    if cfg.state_file is None:
        print(
            "Error: 'state_file' is not configured in TOML (set e.g. state_file = './state/pr-status.json')",
            file=sys.stderr,
        )
        return 1

    only_status: OverallStatus | None = None
    if only == "passing":
        only_status = "passing"
    elif only == "failing":
        only_status = "failing"
    elif only == "pending":
        only_status = "pending"
    elif only == "not_run":
        only_status = "not_run"

    store = PRStateStore(cfg.state_file, read_only=True)
    summaries = store.list_summaries(
        required_checks=cfg.required_checks,
        repo_filter=repo,
        pr_number=pr_number,
        include_closed=include_closed,
        only_status=only_status,
    )

    if as_json:
        print(json.dumps([s.to_dict() for s in summaries], ensure_ascii=False, indent=2))
        return 0

    if not summaries:
        print("No matching tracked PRs found.")
        return 0

    _ctrl_re = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[ -/]*[@-~]|[@-Z\\-_])|[\x00-\x1f\x7f-\x9f]")

    def _clean(text: str) -> str:
        return " ".join(_ctrl_re.sub("", text).splitlines()).strip()

    for summary in summaries:
        sha_short = summary.head_sha[:7] if summary.head_sha else "-"
        branches = f"{_clean(summary.base_branch)} <- {_clean(summary.head_branch)}" if summary.base_branch else "-"
        state_suffix = "" if summary.pr_state == "open" else f" [{_clean(summary.pr_state).upper()}]"
        print(
            f"[{summary.overall_status.upper()}] {_clean(summary.repository)}#{summary.pr_number}{state_suffix} "
            f"(sha={sha_short}, {branches}) {_clean(summary.pr_title)}"
        )
        if not summary.checks:
            print("  - [NOT_RUN] (no checks reported yet)")
            continue
        for chk in summary.checks:
            req_tag = "required" if chk.required else "optional"
            detail_parts: list[str] = [f"({req_tag})"]
            if chk.conclusion and chk.conclusion not in (chk.state,):
                detail_parts.append(f"conclusion={_clean(chk.conclusion)}")
            if chk.details_url:
                detail_parts.append(_clean(chk.details_url))
            print(f"  - [{chk.state.upper()}] {_clean(chk.name)} {' '.join(detail_parts)}")
    return 0


def _cmd_run(config_path: str | None, log_level_override: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    _configure_logging(log_level_override or cfg.log_level)
    try:
        asyncio.run(_run_with_signals(cfg))
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Server error: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `peanuts-bot-github-pr` and `python -m bots.github_pr`."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.subcommand == "init":
            return _cmd_init(args.output, args.force)
        if args.subcommand == "validate":
            return _cmd_validate(args.config)
        if args.subcommand == "list":
            return _cmd_list(args.config)
        if args.subcommand == "status":
            return _cmd_status(
                args.config,
                repo=args.repo,
                pr_number=args.pr,
                only=args.only,
                include_closed=args.include_closed,
                as_json=args.as_json,
            )
        if args.subcommand == "replay":
            return _cmd_replay(
                args.config,
                event_name=args.event,
                payload_path=args.payload,
                delivery_id=args.delivery_id,
                emit_outputs=not args.no_outputs,
                log_level_override=args.log_level,
            )
        if args.subcommand == "run":
            return _cmd_run(args.config, args.log_level)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
