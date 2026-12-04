"""CLI entrypoint for the standalone cron bot (stdlib only)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from bots.cron import __version__
from bots.cron.config import ConfigError, load_config
from bots.cron.memory import JobMemoryStore
from bots.cron.runner import CronBot

DEFAULT_EXAMPLE_TOML = r"""# Peanuts standalone cron bot configuration
# Run with: python -m bots.cron run -c cron.toml
# Or:       peanuts-bot-cron run -c cron.toml

timezone = "Asia/Tokyo"
tick_seconds = 1.0
log_level = "INFO"

# Per-job persistent memory & run logs:
#   memory/<job-name>/MEMORY.md
#   memory/<job-name>/latest.md
#   memory/<job-name>/runs/YYYY-MM-DDTHH-MM-SS.md
memory_dir = "./memory"
max_run_logs = 30
clean_orphan_memory = false

# Example: global output sinks (applied to all jobs unless inherit_outputs = false)
# [[outputs]]
# name = "events-jsonl"
# type = "jsonl"
# path = "./outbox/events.jsonl"
# when = "always"
#
# # Example: Slack Incoming Webhook on failure (reads SLACK_WEBHOOK_URL from env)
# [[outputs]]
# name = "slack-alerts"
# type = "webhook"
# url = "${SLACK_WEBHOOK_URL}"
# when = "on_failure"
# [outputs.payload]
# text = "[{status}] {job_name} (rc={returncode})\n{stdout}\n{stderr}"
#
# # Example: pipe completion event JSON to another microservice bot (e.g. slack/linear)
# [[outputs]]
# name = "linear-bot"
# type = "command"
# command = ["peanuts-bot-linear", "from-cron"]
# when = "on_failure"

[[jobs]]
name = "heartbeat"
schedule = "*/5 * * * *"
command = ["echo", "cron bot alive"]
timeout_seconds = 30
overlap = "skip"

# Example: run an AI CLI (claude / codex / agy) with persistent per-job memory
# [[jobs]]
# name = "daily-git-summary"
# schedule = "0 9 * * 1-5"
# command = [
#   "claude", "-p",
#   "Read {memory_file} for context from previous runs, summarize yesterday's git commits in 3 bullets, and update {memory_file}."
# ]
# cwd = "."
# timeout_seconds = 300
# overlap = "skip"
#
# [jobs.env]
# LANG = "C.UTF-8"
"""


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )


def _resolve_config_path(raw_path: str | None) -> Path:
    candidate = raw_path or os.environ.get("CRON_BOT_CONFIG")
    if not candidate:
        raise ConfigError("Config path is required (pass -c/--config or set CRON_BOT_CONFIG)")
    return Path(candidate)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-bot-cron",
        description="Standalone cron-like scheduler microservice bot (zero external dependencies).",
    )
    parser.add_argument("--version", action="version", version=f"peanuts-bot-cron {__version__}")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    run_parser = subparsers.add_parser("run", help="Start the cron scheduler loop.")
    run_parser.add_argument("-c", "--config", help="Path to TOML config file (or CRON_BOT_CONFIG env var).")
    run_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override log_level from config.",
    )

    validate_parser = subparsers.add_parser("validate", help="Validate a TOML config file and exit.")
    validate_parser.add_argument("-c", "--config", help="Path to TOML config file (or CRON_BOT_CONFIG env var).")

    list_parser = subparsers.add_parser("list", help="List configured jobs and their next scheduled run.")
    list_parser.add_argument("-c", "--config", help="Path to TOML config file (or CRON_BOT_CONFIG env var).")

    run_once_parser = subparsers.add_parser("run-once", help="Immediately execute one configured job by name.")
    run_once_parser.add_argument("-c", "--config", help="Path to TOML config file (or CRON_BOT_CONFIG env var).")
    run_once_parser.add_argument("job_name", help="Name of the job to execute.")
    run_once_parser.add_argument(
        "--no-outputs",
        action="store_true",
        help="Skip configured output sinks (useful when testing locally).",
    )
    run_once_parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override log_level from config.",
    )

    clean_parser = subparsers.add_parser(
        "clean",
        help="Clean orphan memory directories for removed jobs, or reset a specific job's memory.",
    )
    clean_parser.add_argument("-c", "--config", help="Path to TOML config file (or CRON_BOT_CONFIG env var).")
    clean_parser.add_argument(
        "--job",
        dest="job_name",
        help="Reset memory for one specific job instead of cleaning orphan directories.",
    )
    clean_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without removing anything.",
    )

    init_parser = subparsers.add_parser("init", help="Write a starter cron.toml configuration file.")
    init_parser.add_argument("-o", "--output", default="cron.toml", help="Output path (default: cron.toml).")
    init_parser.add_argument("--force", action="store_true", help="Overwrite if the file already exists.")

    return parser


async def _run_bot_with_signals(bot: CronBot) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows fallback where add_signal_handler is not supported
            signal.signal(sig, lambda *_args: stop_event.set())

    await bot.run_forever(stop_event=stop_event)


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
    enabled_count = sum(1 for job in cfg.jobs if job.enabled)
    memory_note = f", memory_dir={cfg.memory_dir}" if cfg.memory_dir is not None else ""
    print(f"OK: {len(cfg.jobs)} job(s) loaded ({enabled_count} enabled), timezone={cfg.timezone_name}{memory_note}")
    return 0


def _cmd_list(config_path: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    if not cfg.jobs:
        print("No jobs configured.")
        return 0

    for job in cfg.jobs:
        state = "enabled" if job.enabled else "disabled"
        next_run = job.schedule.next_after(datetime.now(job.timezone)).isoformat() if job.enabled else "-"
        cmd_display = job.command if isinstance(job.command, str) else " ".join(job.command)
        print(f"{job.name}\t{state}\t{job.schedule.raw}\t{job.timezone_name}\tnext={next_run}\tcmd={cmd_display}")
    return 0


def _cmd_run_once(
    config_path: str | None,
    job_name: str,
    log_level_override: str | None,
    *,
    emit_outputs: bool = True,
) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    _configure_logging(log_level_override or cfg.log_level)
    bot = CronBot(cfg)
    job = bot.get_job(job_name)
    if job is None:
        print(f"Error: job {job_name!r} not found in config", file=sys.stderr)
        return 1

    result = asyncio.run(bot.run_job(job, emit_outputs=emit_outputs))
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    if result.error:
        print(f"Error: {result.error}", file=sys.stderr)
        return 1
    if result.timed_out:
        print(f"Error: job {job_name!r} timed out after {job.timeout_seconds}s", file=sys.stderr)
        return 124
    return result.returncode if result.returncode is not None else 1


def _cmd_clean(config_path: str | None, job_name: str | None, dry_run: bool) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    if cfg.memory_dir is None:
        print("Nothing to clean: 'memory_dir' is not configured.")
        return 0

    store = JobMemoryStore(cfg.memory_dir, max_run_logs=cfg.max_run_logs)
    action = "Would remove" if dry_run else "Removed"

    if job_name is not None:
        existed = store.clean_job(job_name, dry_run=dry_run)
        target = store.paths_for(job_name).root
        if existed:
            print(f"{action}: {target}")
        else:
            print(f"Already clean: {target} does not exist.")
        return 0

    active = {job.name for job in cfg.jobs}
    removed = store.clean_orphans(active, dry_run=dry_run)
    if not removed:
        print("No orphan memory directories found.")
        return 0

    for path in removed:
        print(f"{action}: {path}")
    return 0


def _cmd_run(config_path: str | None, log_level_override: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    _configure_logging(log_level_override or cfg.log_level)
    bot = CronBot(cfg)
    try:
        asyncio.run(_run_bot_with_signals(bot))
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `peanuts-bot-cron` and `python -m bots.cron`."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.subcommand == "init":
            return _cmd_init(args.output, args.force)
        if args.subcommand == "validate":
            return _cmd_validate(args.config)
        if args.subcommand == "list":
            return _cmd_list(args.config)
        if args.subcommand == "run-once":
            return _cmd_run_once(args.config, args.job_name, args.log_level, emit_outputs=not args.no_outputs)
        if args.subcommand == "clean":
            return _cmd_clean(args.config, args.job_name, args.dry_run)
        if args.subcommand == "run":
            return _cmd_run(args.config, args.log_level)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
