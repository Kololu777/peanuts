"""Keyword filtering and automatic tag classification for feed items (stdlib only)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from bots.rss.models import FeedItem, TagRule

MAX_ITEM_TAGS = 16


def matches_keywords(
    item: FeedItem,
    *,
    include_keywords: Sequence[str] = (),
    exclude_keywords: Sequence[str] = (),
) -> bool:
    """Return True if `item` satisfies include/exclude case-insensitive substring filters."""
    haystack = " ".join([item.title, item.summary, *item.tags]).lower()

    if include_keywords:
        if not any(kw.lower() in haystack for kw in include_keywords if kw):
            return False

    if exclude_keywords:
        if any(kw.lower() in haystack for kw in exclude_keywords if kw):
            return False

    return True


def filter_items(
    items: Sequence[FeedItem],
    *,
    include_keywords: Sequence[str] = (),
    exclude_keywords: Sequence[str] = (),
) -> tuple[list[FeedItem], int]:
    """Filter items and return `(kept_items, dropped_count)`."""
    kept: list[FeedItem] = []
    dropped = 0
    for item in items:
        if matches_keywords(
            item,
            include_keywords=include_keywords,
            exclude_keywords=exclude_keywords,
        ):
            kept.append(item)
        else:
            dropped += 1
    return kept, dropped


def compute_enriched_tags(
    title: str,
    summary: str,
    existing_tags: Sequence[str],
    tag_rules: Sequence[TagRule],
) -> tuple[str, ...]:
    """Append any matching `TagRule.tag` values to `existing_tags` (deduplicated, case-insensitive)."""
    if not tag_rules:
        return tuple(existing_tags)

    haystack = " ".join([title, summary, *existing_tags]).lower()
    seen = {t.lower() for t in existing_tags}
    merged = list(existing_tags)

    for rule in tag_rules:
        if len(merged) >= MAX_ITEM_TAGS:
            break
        if rule.tag.lower() in seen:
            continue
        if any(kw.lower() in haystack for kw in rule.keywords if kw):
            merged.append(rule.tag)
            seen.add(rule.tag.lower())
    return tuple(merged)


def apply_tag_rules(items: Sequence[FeedItem], tag_rules: Sequence[TagRule]) -> list[FeedItem]:
    """Apply automatic `[[tag_rules]]` classification to a sequence of `FeedItem` objects."""
    if not tag_rules:
        return list(items)
    out: list[FeedItem] = []
    for item in items:
        new_tags = compute_enriched_tags(item.title, item.summary, item.tags, tag_rules)
        if new_tags != item.tags:
            out.append(replace(item, tags=new_tags))
        else:
            out.append(item)
    return out
