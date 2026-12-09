"""Command-line interface for the Peanuts RSS & Cloud Watch Bot (`peanuts-bot-rss` / `prss`)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from bots.rss.cloud import build_cloud_watch_prompt
from bots.rss.config import ConfigError, RssBotConfig, load_config
from bots.rss.models import SourceKind
from bots.rss.opml import export_opml, import_opml, render_opml_toml_snippet
from bots.rss.runner import (
    collect_cloud_sources,
    dispatch_cloud_sources,
    fetch_sources,
    generate_cron_snippet,
    render_items,
)
from bots.rss.server import DEFAULT_UI_HOST, DEFAULT_UI_PORT, serve_ui
from bots.rss.state import RssStateStore

DEFAULT_CONFIG_PATH = Path("~/.config/peanuts/rss.toml")
_EXAMPLE_CONFIG_PATH = Path(__file__).resolve().with_name("rss.example.toml")
_DURATION_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)


def _resolve_config_path(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser()
    env_path = os.environ.get("RSS_BOT_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def _parse_since_to_iso(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    m = _DURATION_RE.match(cleaned)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta_map = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }
        return (datetime.now(UTC) - delta_map[unit]).isoformat()
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError as exc:
        raise ValueError(f"Invalid --since value {raw!r}: use e.g. '24h', '7d', or ISO-8601 date") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _configure_logging(level_name: str) -> logging.Logger:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    return logging.getLogger("bots.rss")


def _load_or_exit(raw_config: str | None) -> tuple[RssBotConfig, Path]:
    cfg_path = _resolve_config_path(raw_config)
    try:
        return load_config(cfg_path), cfg_path
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser() if args.path else DEFAULT_CONFIG_PATH.expanduser()
    if target.exists() and not args.force:
        print(f"Refusing to overwrite existing file: {target} (pass --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Wrote starter RSS config to {target}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    config, cfg_path = _load_or_exit(args.config)
    feed_count = sum(1 for s in config.sources if s.type == "feed")
    cloud_count = sum(1 for s in config.sources if s.type == "cloud_watch")
    print(
        f"OK: {cfg_path} ({len(config.sources)} sources: {feed_count} feed, {cloud_count} cloud_watch; "
        f"{len(config.outputs)} global outputs; db={config.db_path})"
    )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    with RssStateStore(config.db_path) as state:
        states = state.list_source_states()
        pending_by_source: dict[str, int] = {}
        for task in state.list_cloud_tasks(status="pending"):
            pending_by_source[task.source_name] = pending_by_source.get(task.source_name, 0) + 1
        unread_by_source = {src.name: state.count_unread(src.name) for src in config.sources}

    rows: list[dict[str, object]] = []
    for src in config.sources:
        st = states.get(src.name)
        rows.append(
            {
                "name": src.name,
                "type": src.type,
                "provider": src.provider or "local",
                "enabled": src.enabled,
                "tags": list(src.tags),
                "unread": unread_by_source.get(src.name, 0),
                "pending_cloud_tasks": pending_by_source.get(src.name, 0),
                "last_status": st.last_status if st else None,
                "last_fetched_at": st.last_fetched_at if st else None,
                "last_error": st.last_error if st else None,
            }
        )

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if not rows:
        print("No sources configured.")
        return 0

    for row in rows:
        enabled_str = "on" if row["enabled"] else "off"
        status_str = str(row["last_status"] or "never")
        pending_val = row["pending_cloud_tasks"]
        pending = pending_val if isinstance(pending_val, int) else 0
        pending_part = f" pending_tasks={pending}" if pending else ""
        print(
            f"{row['name']}  [{enabled_str}]  type={row['type']} ({row['provider']})  "
            f"unread={row['unread']}  status={status_str}{pending_part}"
        )
    return 0


def _print_fetch_results(results: list[object], *, as_json: bool) -> int:
    from bots.rss.models import FetchResult

    typed_results = [r for r in results if isinstance(r, FetchResult)]
    if as_json:
        print(json.dumps([r.to_dict() for r in typed_results], ensure_ascii=False, indent=2))
    else:
        for res in typed_results:
            extra = f" pr=#{res.pr_number}" if res.pr_number is not None else ""
            extra += f" task={res.task_id}" if res.task_id else ""
            if res.succeeded:
                print(
                    f"[{res.status}] {res.source_name}: new={len(res.new_items)} "
                    f"parsed={res.total_parsed} filtered={res.filtered_out}{extra}"
                    + (f" ({res.detail})" if res.detail else "")
                )
            else:
                print(f"[error] {res.source_name}: {res.error}", file=sys.stderr)
    return 0 if all(r.succeeded for r in typed_results) else 1


def _cmd_fetch(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    logger = _configure_logging(config.log_level)
    kind = cast(SourceKind | None, args.kind)
    with RssStateStore(config.db_path) as state:
        try:
            results = fetch_sources(
                config,
                state,
                source_names=args.source or (),
                kind=kind,
                tag=args.tag,
                force_seed=args.seed,
                dry_run=args.dry_run,
                emit_outputs=not args.no_outputs,
                logger=logger,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    return _print_fetch_results(list(results), as_json=args.json)


def _cmd_cloud_dispatch(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    _configure_logging(config.log_level)
    with RssStateStore(config.db_path) as state:
        try:
            results = dispatch_cloud_sources(
                config,
                state,
                source_names=args.source or (),
                tag=args.tag,
                dry_run=args.dry_run,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    return _print_fetch_results(list(results), as_json=args.json)


def _cmd_cloud_collect(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    logger = _configure_logging(config.log_level)
    with RssStateStore(config.db_path) as state:
        try:
            results = collect_cloud_sources(
                config,
                state,
                source_names=args.source or (),
                tag=args.tag,
                force_seed=args.seed,
                dry_run=args.dry_run,
                emit_outputs=not args.no_outputs,
                logger=logger,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    return _print_fetch_results(list(results), as_json=args.json)


def _cmd_cloud_prompt(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    match = next((s for s in config.sources if s.name == args.source), None)
    if match is None:
        print(f"Error: unknown source {args.source!r}", file=sys.stderr)
        return 2
    if match.type != "cloud_watch":
        print(f"Error: source {args.source!r} is type={match.type!r}, expected 'cloud_watch'", file=sys.stderr)
        return 2
    print(build_cloud_watch_prompt(match), end="")
    return 0


def _cmd_items(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    try:
        since_iso = _parse_since_to_iso(args.since)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    with RssStateStore(config.db_path) as state:
        items = state.query_items(
            source_name=args.source,
            tag=args.tag,
            unread_only=args.unread,
            since_iso=since_iso,
            query=args.query,
            limit=args.limit,
        )
        print(render_items(items, fmt=args.format), end="")
        if args.mark_read and items:
            state.mark_read(item_keys=[item.item_key for item in items])
    return 0


def _cmd_mark_read(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    with RssStateStore(config.db_path) as state:
        updated = state.mark_read(
            item_keys=args.keys or (),
            source_name=args.source,
            all_items=args.all,
        )
    print(f"Marked {updated} item(s) as read.")
    return 0


def _cmd_retag(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    with RssStateStore(config.db_path) as state:
        updated = state.retag_items(config.tag_rules)
    print(f"Updated tags on {updated} item(s).")
    return 0


def _cmd_opml_import(args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    try:
        entries = import_opml(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Error importing OPML {path}: {exc}", file=sys.stderr)
        return 2
    print(render_opml_toml_snippet(entries), end="")
    return 0


def _cmd_opml_export(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    print(export_opml(config.sources), end="")
    return 0


def _cmd_cron_snippet(args: argparse.Namespace) -> int:
    config, cfg_path = _load_or_exit(args.config)
    print(generate_cron_snippet(config, config_path=cfg_path), end="")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    config, _cfg_path = _load_or_exit(args.config)
    logger = _configure_logging(config.log_level)
    dist_dir = Path(args.dist_dir).expanduser() if args.dist_dir else None
    return serve_ui(
        config,
        host=args.host,
        port=args.port,
        dist_dir=dist_dir,
        open_browser=args.open,
        logger=logger,
    )


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to rss.toml (defaults to $RSS_BOT_CONFIG or ~/.config/peanuts/rss.toml)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-bot-rss",
        description="Peanuts RSS & Cloud Watch Bot (local stdlib RSS core + Claude/Codex Cloud site patrol)",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # init
    p_init = sub.add_parser("init", help="Generate a starter rss.toml configuration file")
    p_init.add_argument("path", nargs="?", default=None, help="Destination path (default: ~/.config/peanuts/rss.toml)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")
    p_init.set_defaults(func=_cmd_init)

    # validate
    p_val = sub.add_parser("validate", help="Validate rss.toml without fetching")
    _add_config_arg(p_val)
    p_val.set_defaults(func=_cmd_validate)

    # list
    p_list = sub.add_parser("list", help="List configured sources and their persisted status")
    _add_config_arg(p_list)
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")
    p_list.set_defaults(func=_cmd_list)

    # fetch (alias: run-once)
    p_fetch = sub.add_parser("fetch", aliases=["run-once"], help="Fetch RSS feeds and collect ready cloud watches")
    _add_config_arg(p_fetch)
    p_fetch.add_argument("--source", action="append", help="Limit to named source (repeatable)")
    p_fetch.add_argument("--kind", choices=["feed", "cloud_watch"], default=None, help="Filter by source type")
    p_fetch.add_argument("--tag", default=None, help="Filter sources by tag")
    p_fetch.add_argument("--seed", action="store_true", help="Mark fetched items read without emitting outputs")
    p_fetch.add_argument("--dry-run", action="store_true", help="Do not write SQLite state or dispatch outputs")
    p_fetch.add_argument("--no-outputs", action="store_true", help="Skip output sinks")
    p_fetch.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_fetch.set_defaults(func=_cmd_fetch)

    # cloud
    p_cloud = sub.add_parser("cloud", help="Dispatch or collect Claude Cloud / Codex Cloud / GitHub PR watches")
    cloud_sub = p_cloud.add_subparsers(dest="cloud_cmd", required=True)

    p_cdisp = cloud_sub.add_parser("dispatch", help="Dispatch cloud_watch jobs to Codex Cloud / Claude Cloud")
    _add_config_arg(p_cdisp)
    p_cdisp.add_argument("--source", action="append", help="Limit to named source (repeatable)")
    p_cdisp.add_argument("--tag", default=None, help="Filter sources by tag")
    p_cdisp.add_argument("--dry-run", action="store_true", help="Show dispatch intent without calling cloud providers")
    p_cdisp.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_cdisp.set_defaults(func=_cmd_cloud_dispatch)

    p_ccol = cloud_sub.add_parser("collect", help="Collect completed cloud_watch results and GitHub PR feeds")
    _add_config_arg(p_ccol)
    p_ccol.add_argument("--source", action="append", help="Limit to named source (repeatable)")
    p_ccol.add_argument("--tag", default=None, help="Filter sources by tag")
    p_ccol.add_argument("--seed", action="store_true", help="Mark collected items read without emitting outputs")
    p_ccol.add_argument("--dry-run", action="store_true", help="Do not write SQLite state or dispatch outputs")
    p_ccol.add_argument("--no-outputs", action="store_true", help="Skip output sinks")
    p_ccol.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_ccol.set_defaults(func=_cmd_cloud_collect)

    p_cprompt = cloud_sub.add_parser(
        "prompt",
        help="Print the security-hardened crawl prompt for a cloud_watch source (useful for Claude Cloud UI)",
    )
    _add_config_arg(p_cprompt)
    p_cprompt.add_argument("--source", required=True, help="Name of the cloud_watch source")
    p_cprompt.set_defaults(func=_cmd_cloud_prompt)

    # items & digest
    for cmd_name, help_text in (
        ("items", "Query stored feed items from SQLite (for CLI reading or thin skills)"),
        ("digest", "Render a digest of stored feed items (ideal for peanuts-bot-cron)"),
    ):
        p_it = sub.add_parser(cmd_name, help=help_text)
        _add_config_arg(p_it)
        p_it.add_argument("--source", default=None, help="Filter by source name")
        p_it.add_argument("--tag", default=None, help="Filter by tag")
        p_it.add_argument("--unread", action="store_true", help="Show unread items only")
        p_it.add_argument("--since", default=None, help="Relative duration (24h, 7d) or ISO-8601 timestamp")
        p_it.add_argument("--query", default=None, help="Case-insensitive substring search in title/summary")
        p_it.add_argument("--limit", type=int, default=50, help="Maximum items to return (default: 50)")
        p_it.add_argument("--mark-read", action="store_true", help="Mark returned items as read")
        p_it.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
        p_it.set_defaults(func=_cmd_items)

    # mark-read
    p_mr = sub.add_parser("mark-read", help="Mark stored items as read")
    _add_config_arg(p_mr)
    p_mr.add_argument("keys", nargs="*", help="Specific item_key values to mark read")
    p_mr.add_argument("--source", default=None, help="Mark all unread items for a source as read")
    p_mr.add_argument("--all", action="store_true", help="Mark all unread items as read")
    p_mr.set_defaults(func=_cmd_mark_read)

    # retag
    p_retag = sub.add_parser("retag", help="Re-apply [[tag_rules]] to all stored items in SQLite")
    _add_config_arg(p_retag)
    p_retag.set_defaults(func=_cmd_retag)

    # opml
    p_opml = sub.add_parser("opml", help="Import or export OPML 2.0 subscriptions")
    opml_sub = p_opml.add_subparsers(dest="opml_cmd", required=True)
    p_oimp = opml_sub.add_parser("import", help="Convert an OPML file into [[sources]] TOML blocks")
    p_oimp.add_argument("file", help="Path to OPML XML file")
    p_oimp.set_defaults(func=_cmd_opml_import)

    p_oexp = opml_sub.add_parser("export", help="Export configured feed sources as OPML 2.0 XML")
    _add_config_arg(p_oexp)
    p_oexp.set_defaults(func=_cmd_opml_export)

    # cron-snippet
    p_cron = sub.add_parser("cron-snippet", help="Generate ready-to-paste peanuts-bot-cron [[jobs]] blocks")
    _add_config_arg(p_cron)
    p_cron.set_defaults(func=_cmd_cron_snippet)

    # ui
    p_ui = sub.add_parser("ui", help="Start the local Web Reader UI server (React/TypeScript SPA + stdlib API)")
    _add_config_arg(p_ui)
    p_ui.add_argument("--host", default=DEFAULT_UI_HOST, help=f"Bind address (default: {DEFAULT_UI_HOST})")
    p_ui.add_argument("--port", type=int, default=DEFAULT_UI_PORT, help=f"Port (default: {DEFAULT_UI_PORT})")
    p_ui.add_argument("--dist-dir", default=None, help="Override built frontend dist directory")
    p_ui.add_argument("--open", action="store_true", help="Open the UI in your default browser")
    p_ui.set_defaults(func=_cmd_ui)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
