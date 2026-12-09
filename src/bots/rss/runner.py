"""High-level fetch, cloud dispatch/collect, digest rendering, and cron snippet orchestration (stdlib only)."""

from __future__ import annotations

import json
import logging
import urllib.error
from collections.abc import Sequence
from pathlib import Path

from bots.rss.cloud import (
    CloudAdapterError,
    collect_github_pr_feed,
    collect_result_feed_url,
    dispatch_claude_cloud,
    dispatch_codex_cloud,
    poll_codex_cloud_task,
)
from bots.rss.config import RssBotConfig
from bots.rss.filters import apply_tag_rules, filter_items
from bots.rss.models import FeedItem, FetchResult, SourceConfig, SourceKind
from bots.rss.outputs import dispatch_outputs
from bots.rss.parser import FeedParseError, parse_feed_document
from bots.rss.security import SecurityError, expand_env_vars, safe_http_request
from bots.rss.state import RssStateStore


def _select_sources(
    config: RssBotConfig,
    *,
    source_names: Sequence[str] = (),
    kind: SourceKind | None = None,
    tag: str | None = None,
    include_disabled: bool = False,
) -> list[SourceConfig]:
    wanted_names = set(source_names)
    known_names = {s.name for s in config.sources}
    missing = wanted_names - known_names
    if missing:
        raise ValueError(f"Unknown source(s): {', '.join(sorted(missing))}")

    tag_lower = tag.lower() if tag else None
    selected: list[SourceConfig] = []
    for src in config.sources:
        if not include_disabled and not src.enabled and src.name not in wanted_names:
            continue
        if wanted_names and src.name not in wanted_names:
            continue
        if kind is not None and src.type != kind:
            continue
        if tag_lower is not None and not any(t.lower() == tag_lower for t in src.tags):
            continue
        selected.append(src)
    return selected


def fetch_feed_source(
    config: RssBotConfig,
    state: RssStateStore,
    source: SourceConfig,
    *,
    force_seed: bool = False,
    dry_run: bool = False,
    emit_outputs: bool = True,
    logger: logging.Logger | None = None,
) -> FetchResult:
    """Fetch, parse, filter, deduplicate, and optionally emit outputs for a single `type = "feed"` source."""
    assert source.url is not None
    log = logger or logging.getLogger("bots.rss")
    cursor = state.get_source_state(source.name)

    try:
        url = expand_env_vars(source.url)
        headers = {k: expand_env_vars(v) for k, v in source.headers.items()}
        if cursor.etag and not force_seed:
            headers["If-None-Match"] = cursor.etag
        if cursor.last_modified and not force_seed:
            headers["If-Modified-Since"] = cursor.last_modified

        resp = safe_http_request(
            url,
            method="GET",
            headers=headers,
            timeout=config.timeout_for(source),
            max_bytes=config.max_response_bytes,
            allow_private=config.allow_private_urls,
            user_agent=config.user_agent,
        )
    except (urllib.error.URLError, SecurityError, ValueError, OSError, TimeoutError) as exc:
        err_msg = str(exc)
        if not dry_run:
            state.record_source_error(source.name, err_msg)
        result = FetchResult(source_name=source.name, source_type="feed", status="error", error=err_msg)
        if emit_outputs and not dry_run:
            dispatch_outputs(
                config.effective_outputs_for(source),
                result,
                allow_private=config.allow_private_urls,
                logger=log,
            )
        return result

    if resp.not_modified:
        if not dry_run:
            state.record_source_success(source.name, status="not_modified")
        return FetchResult(
            source_name=source.name,
            source_type="feed",
            status="not_modified",
            detail="HTTP 304",
        )

    try:
        parsed_doc = parse_feed_document(resp.body, source_name=source.name, default_tags=source.tags)
    except FeedParseError as exc:
        err_msg = str(exc)
        if not dry_run:
            state.record_source_error(source.name, err_msg)
        result = FetchResult(source_name=source.name, source_type="feed", status="error", error=err_msg)
        if emit_outputs and not dry_run:
            dispatch_outputs(
                config.effective_outputs_for(source),
                result,
                allow_private=config.allow_private_urls,
                logger=log,
            )
        return result

    enriched_items = apply_tag_rules(parsed_doc.items, config.tag_rules)
    kept, dropped = filter_items(
        enriched_items,
        include_keywords=source.include_keywords,
        exclude_keywords=source.exclude_keywords,
    )
    new_items, was_seeded = state.ingest_items(
        source.name,
        kept,
        initial_mode=config.initial_mode_for(source),
        force_seed=force_seed,
        dry_run=dry_run,
    )
    status = "seeded" if was_seeded else "ok"
    if not dry_run:
        state.record_source_success(
            source.name,
            status=status,
            etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"),
            initialized=True,
            icon_url=parsed_doc.icon_url,
        )

    result = FetchResult(
        source_name=source.name,
        source_type="feed",
        status=status,
        new_items=tuple(new_items),
        total_parsed=len(parsed_doc.items),
        filtered_out=dropped,
        detail=f"HTTP {resp.status}",
    )
    if emit_outputs and not dry_run:
        dispatch_outputs(
            config.effective_outputs_for(source),
            result,
            allow_private=config.allow_private_urls,
            logger=log,
        )
    return result


def dispatch_cloud_source(
    config: RssBotConfig,
    state: RssStateStore,
    source: SourceConfig,
    *,
    dry_run: bool = False,
) -> FetchResult:
    """Dispatch a single `type = "cloud_watch"` job to Claude Cloud or Codex Cloud."""
    if source.provider == "github_pr":
        return FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status="ok",
            detail="github_pr is pull-only (cloud agent opens PR externally)",
        )

    if dry_run:
        return FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status="dispatched",
            detail=f"dry-run dispatch ({source.provider})",
        )

    try:
        if source.provider == "codex_cloud":
            outcome = dispatch_codex_cloud(source, timeout=config.timeout_for(source))
        elif source.provider == "claude_cloud":
            outcome = dispatch_claude_cloud(
                source,
                timeout=config.timeout_for(source),
                allow_private=config.allow_private_urls,
                user_agent=config.user_agent,
            )
        else:
            raise CloudAdapterError(f"Unsupported cloud provider: {source.provider!r}")

        if outcome.task_id and source.provider is not None:
            state.save_cloud_task(
                task_id=outcome.task_id,
                source_name=source.name,
                provider=source.provider,
                status="pending",
                detail=outcome.detail,
            )
        status = "dispatched" if outcome.status == "dispatched" else "ok"
        state.record_source_success(source.name, status=status)
        return FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status=status,
            task_id=outcome.task_id,
            detail=outcome.detail,
        )
    except (CloudAdapterError, ValueError, OSError) as exc:
        err_msg = str(exc)
        state.record_source_error(source.name, err_msg)
        return FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status="error",
            error=err_msg,
        )


def collect_cloud_source(
    config: RssBotConfig,
    state: RssStateStore,
    source: SourceConfig,
    *,
    force_seed: bool = False,
    dry_run: bool = False,
    emit_outputs: bool = True,
    logger: logging.Logger | None = None,
) -> FetchResult:
    """Collect completed results for a single `type = "cloud_watch"` source."""
    log = logger or logging.getLogger("bots.rss")
    cursor = state.get_source_state(source.name)

    try:
        collected_items: list[FeedItem] = []
        pr_number: int | None = None
        detail = ""
        new_etag: str | None = None
        new_lm: str | None = None

        # Strategy 1: Dedicated GitHub PR repository collection (supports claude_cloud, codex_cloud, github_pr)
        if source.github_repo:
            already_processed = state.list_processed_prs(source.name, source.github_repo)

            pr_outcome = collect_github_pr_feed(
                source,
                already_processed=already_processed,
                timeout=config.timeout_for(source),
                max_bytes=config.max_response_bytes,
                user_agent=config.user_agent,
            )
            if pr_outcome.status == "not_modified":
                if not dry_run:
                    state.record_source_success(source.name, status="not_modified")
                return FetchResult(
                    source_name=source.name,
                    source_type="cloud_watch",
                    status="not_modified",
                    detail=pr_outcome.detail,
                )
            collected_items.extend(pr_outcome.items)
            pr_number = pr_outcome.pr_number
            detail = pr_outcome.detail
            if not dry_run:
                for repo, pr_num, head_sha in pr_outcome.processed_prs:
                    state.mark_pr_processed(source.name, repo, pr_num, head_sha)
                # Mark pending cloud tasks for this source completed if PR arrived
                for pending_task in state.list_cloud_tasks(source_name=source.name, status="pending"):
                    state.update_cloud_task(
                        pending_task.task_id,
                        status="completed",
                        pr_number=pr_number,
                        detail=detail,
                    )

        # Strategy 2: Direct HTTP(S) result_feed_url
        elif source.result_feed_url:
            url_outcome, new_etag, new_lm = collect_result_feed_url(
                source,
                etag=None if force_seed else cursor.etag,
                last_modified=None if force_seed else cursor.last_modified,
                timeout=config.timeout_for(source),
                max_bytes=config.max_response_bytes,
                allow_private=config.allow_private_urls,
                user_agent=config.user_agent,
            )
            if url_outcome.status == "not_modified":
                if not dry_run:
                    state.record_source_success(source.name, status="not_modified")
                return FetchResult(
                    source_name=source.name,
                    source_type="cloud_watch",
                    status="not_modified",
                    detail=url_outcome.detail,
                )
            collected_items.extend(url_outcome.items)
            detail = url_outcome.detail

        # Strategy 3: Codex Cloud CLI polling + safe single-file diff extraction
        elif source.provider == "codex_cloud":
            pending_tasks = state.list_cloud_tasks(source_name=source.name, status="pending")
            if not pending_tasks:
                return FetchResult(
                    source_name=source.name,
                    source_type="cloud_watch",
                    status="not_modified",
                    detail="no pending codex cloud tasks",
                )
            any_completed = False
            still_pending = 0
            completed_task_id: str | None = None
            for task in pending_tasks:
                task_status, task_items = poll_codex_cloud_task(
                    source,
                    task,
                    timeout=config.timeout_for(source),
                )
                if task_status == "pending":
                    still_pending += 1
                    continue
                if task_status == "failed":
                    if not dry_run:
                        state.update_cloud_task(task.task_id, status="failed", detail="codex cloud task failed")
                    raise CloudAdapterError(f"Codex Cloud task {task.task_id} failed")
                any_completed = True
                completed_task_id = task.task_id
                collected_items.extend(task_items)
                if not dry_run:
                    state.update_cloud_task(
                        task.task_id,
                        status="completed",
                        detail=f"extracted {len(task_items)} item(s)",
                    )
            if not any_completed:
                return FetchResult(
                    source_name=source.name,
                    source_type="cloud_watch",
                    status="pending",
                    detail=f"{still_pending} task(s) still running",
                )
            detail = f"collected from codex cloud task {completed_task_id}"

        else:
            raise CloudAdapterError(
                f"Cloud source {source.name!r} has no collection backend configured "
                "(set github_repo, result_feed_url, or provider='codex_cloud')"
            )

        enriched_cloud = apply_tag_rules(collected_items, config.tag_rules)
        kept, dropped = filter_items(
            enriched_cloud,
            include_keywords=source.include_keywords,
            exclude_keywords=source.exclude_keywords,
        )
        new_items, was_seeded = state.ingest_items(
            source.name,
            kept,
            initial_mode=config.initial_mode_for(source),
            force_seed=force_seed,
            dry_run=dry_run,
        )
        status = "seeded" if was_seeded else "ok"
        if not dry_run:
            state.record_source_success(
                source.name,
                status=status,
                etag=new_etag,
                last_modified=new_lm,
                initialized=True,
            )

        result = FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status=status,
            new_items=tuple(new_items),
            total_parsed=len(collected_items),
            filtered_out=dropped,
            pr_number=pr_number,
            detail=detail,
        )
        if emit_outputs and not dry_run:
            dispatch_outputs(
                config.effective_outputs_for(source),
                result,
                allow_private=config.allow_private_urls,
                logger=log,
            )
        return result

    except (CloudAdapterError, SecurityError, ValueError, OSError) as exc:
        err_msg = str(exc)
        if not dry_run:
            state.record_source_error(source.name, err_msg)
        result = FetchResult(
            source_name=source.name,
            source_type="cloud_watch",
            status="error",
            error=err_msg,
        )
        if emit_outputs and not dry_run:
            dispatch_outputs(
                config.effective_outputs_for(source),
                result,
                allow_private=config.allow_private_urls,
                logger=log,
            )
        return result


def fetch_sources(
    config: RssBotConfig,
    state: RssStateStore,
    *,
    source_names: Sequence[str] = (),
    kind: SourceKind | None = None,
    tag: str | None = None,
    force_seed: bool = False,
    dry_run: bool = False,
    emit_outputs: bool = True,
    logger: logging.Logger | None = None,
) -> list[FetchResult]:
    """Fetch all matching `feed` sources and collect ready `cloud_watch` sources."""
    selected = _select_sources(config, source_names=source_names, kind=kind, tag=tag)
    results: list[FetchResult] = []
    for src in selected:
        if src.type == "feed":
            results.append(
                fetch_feed_source(
                    config,
                    state,
                    src,
                    force_seed=force_seed,
                    dry_run=dry_run,
                    emit_outputs=emit_outputs,
                    logger=logger,
                )
            )
        else:
            results.append(
                collect_cloud_source(
                    config,
                    state,
                    src,
                    force_seed=force_seed,
                    dry_run=dry_run,
                    emit_outputs=emit_outputs,
                    logger=logger,
                )
            )
    return results


def dispatch_cloud_sources(
    config: RssBotConfig,
    state: RssStateStore,
    *,
    source_names: Sequence[str] = (),
    tag: str | None = None,
    dry_run: bool = False,
) -> list[FetchResult]:
    """Dispatch all matching `cloud_watch` sources."""
    selected = _select_sources(config, source_names=source_names, kind="cloud_watch", tag=tag)
    return [dispatch_cloud_source(config, state, src, dry_run=dry_run) for src in selected]


def collect_cloud_sources(
    config: RssBotConfig,
    state: RssStateStore,
    *,
    source_names: Sequence[str] = (),
    tag: str | None = None,
    force_seed: bool = False,
    dry_run: bool = False,
    emit_outputs: bool = True,
    logger: logging.Logger | None = None,
) -> list[FetchResult]:
    """Collect results for all matching `cloud_watch` sources."""
    selected = _select_sources(config, source_names=source_names, kind="cloud_watch", tag=tag)
    return [
        collect_cloud_source(
            config,
            state,
            src,
            force_seed=force_seed,
            dry_run=dry_run,
            emit_outputs=emit_outputs,
            logger=logger,
        )
        for src in selected
    ]


def render_items(items: Sequence[FeedItem], *, fmt: str = "markdown") -> str:
    """Render feed items as Markdown or JSON for CLI output, cron digests, or thin skills."""
    if fmt == "json":
        return json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=2) + "\n"

    if not items:
        return "No items found.\n"

    grouped: dict[str, list[FeedItem]] = {}
    for item in items:
        grouped.setdefault(item.source_name, []).append(item)

    lines: list[str] = [f"# RSS Digest ({len(items)} items)", ""]
    for source_name, group in grouped.items():
        lines.append(f"## {source_name} ({len(group)})")
        for item in group:
            marker = "[NEW]" if item.read_at is None else "[READ]"
            date_part = f" ({item.published_at[:10]})" if item.published_at else ""
            title_part = f"[{item.title}]({item.url})" if item.url else item.title
            lines.append(f"- {marker} {title_part}{date_part}")
            if item.summary:
                lines.append(f"  {item.summary}")
        lines.append("")
    return "\n".join(lines)


def generate_cron_snippet(config: RssBotConfig, *, config_path: Path | None = None) -> str:
    """Generate ready-to-paste `peanuts-bot-cron` `[[jobs]]` TOML blocks."""
    cfg_args = ['"-c"', f'"{config_path}"'] if config_path is not None else []
    base_cmd_prefix = ", ".join(['"peanuts-bot-rss"', *cfg_args])

    has_feeds = any(s.enabled and s.type == "feed" for s in config.sources)
    has_dispatchable_cloud = any(
        s.enabled and s.type == "cloud_watch" and (s.provider == "codex_cloud" or bool(s.trigger_url))
        for s in config.sources
    )
    has_cloud = any(s.enabled and s.type == "cloud_watch" for s in config.sources)

    feed_schedule = next(
        (s.cron_hint for s in config.sources if s.enabled and s.type == "feed" and s.cron_hint),
        "*/30 * * * *",
    )
    cloud_schedule = next(
        (s.cron_hint for s in config.sources if s.enabled and s.type == "cloud_watch" and s.cron_hint),
        "0 8,18 * * *",
    )

    blocks: list[str] = ["# Paste into ~/.config/peanuts/cron.toml (peanuts-bot-cron)"]
    if has_feeds:
        blocks.append(
            "\n".join(
                [
                    "[[jobs]]",
                    'name = "rss-feeds"',
                    f'schedule = "{feed_schedule}"',
                    f'command = [{base_cmd_prefix}, "fetch", "--kind", "feed"]',
                    "timeout_seconds = 120",
                    'overlap = "skip"',
                ]
            )
        )
    if has_dispatchable_cloud:
        blocks.append(
            "\n".join(
                [
                    "[[jobs]]",
                    'name = "rss-cloud-dispatch"',
                    f'schedule = "{cloud_schedule}"',
                    f'command = [{base_cmd_prefix}, "cloud", "dispatch"]',
                    "timeout_seconds = 180",
                    'overlap = "skip"',
                ]
            )
        )
    if has_cloud:
        blocks.append(
            "\n".join(
                [
                    "[[jobs]]",
                    'name = "rss-cloud-collect"',
                    'schedule = "*/15 * * * *"',
                    f'command = [{base_cmd_prefix}, "cloud", "collect"]',
                    "timeout_seconds = 120",
                    'overlap = "skip"',
                ]
            )
        )
    blocks.append(
        "\n".join(
            [
                "[[jobs]]",
                'name = "rss-morning-digest"',
                'schedule = "0 9 * * *"',
                f'command = [{base_cmd_prefix}, "digest", "--unread", "--mark-read", "--format", "markdown"]',
                "timeout_seconds = 60",
                'overlap = "skip"',
            ]
        )
    )
    return "\n\n".join(blocks) + "\n"
