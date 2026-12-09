"""Data models for the Peanuts RSS & Cloud Watch Bot (stdlib only)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

SourceKind = Literal["feed", "cloud_watch"]
CloudProvider = Literal["codex_cloud", "claude_cloud", "github_pr"]
InitialMode = Literal["seed", "emit"]
OutputType = Literal["command", "webhook", "jsonl"]
OutputMode = Literal["per_item", "digest"]
OutputWhen = Literal["always", "on_new", "on_error"]
PrState = Literal["open", "closed", "all"]
FetchStatus = Literal["ok", "not_modified", "seeded", "dispatched", "pending", "error"]
CloudTaskStatus = Literal["pending", "completed", "failed"]


def compute_item_key(source_name: str, external_id: str, url: str, title: str) -> str:
    """Compute a deterministic deduplication key for a feed item."""
    identity = external_id.strip() or url.strip() or title.strip()
    raw = f"{source_name}\0{identity}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


@dataclass(frozen=True)
class TagRule:
    """Automatic keyword-to-tag classification rule."""

    tag: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class FeedItem:
    """Normalized feed entry produced by either local RSS/Atom/JSON parsers or cloud watches."""

    source_name: str
    source_kind: str
    item_key: str
    external_id: str
    title: str
    url: str
    summary: str
    published_at: str | None
    author: str | None
    tags: tuple[str, ...]
    fetched_at: str
    read_at: str | None = None
    image_url: str | None = None
    starred: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "source_name": self.source_name,
            "source_kind": self.source_kind,
            "item_key": self.item_key,
            "external_id": self.external_id,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "published_at": self.published_at,
            "author": self.author,
            "tags": list(self.tags),
            "fetched_at": self.fetched_at,
            "read_at": self.read_at,
            "image_url": self.image_url,
            "starred": self.starred,
        }


@dataclass(frozen=True)
class ParsedFeed:
    """Parsed feed items together with feed-level metadata such as site icon."""

    items: tuple[FeedItem, ...]
    icon_url: str | None = None


@dataclass(frozen=True)
class OutputConfig:
    """Configuration for one output sink."""

    name: str
    type: OutputType
    when: OutputWhen = "on_new"
    mode: OutputMode = "per_item"
    command: tuple[str, ...] | None = None
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    payload: dict[str, object] | None = None
    path: Path | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class OutputDeliveryResult:
    """Outcome of delivering an event to one output sink."""

    output_name: str
    output_type: OutputType
    succeeded: bool
    skipped: bool = False
    detail: str = ""
    error: str | None = None


@dataclass(frozen=True)
class SourceConfig:
    """Configuration for a single RSS/Atom/JSON feed or cloud-delegated site watch."""

    name: str
    type: SourceKind
    enabled: bool = True
    tags: tuple[str, ...] = ()
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    initial_mode: InitialMode | None = None
    outputs: tuple[OutputConfig, ...] = ()
    inherit_outputs: bool = True
    timeout_seconds: float | None = None
    cron_hint: str | None = None
    icon_url: str | None = None
    # Feed-specific
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    # Cloud watch-specific
    provider: CloudProvider | None = None
    targets: tuple[str, ...] = ()
    topic: str | None = None
    prompt: str | None = None
    output_file: str | None = None
    github_repo: str | None = None
    github_token_env: str | None = None
    pr_branch_prefix: str | None = None
    pr_label: str | None = None
    pr_state: PrState = "open"
    env_id: str | None = None
    codex_branch: str | None = None
    trigger_url: str | None = None
    auth_token: str | None = None
    result_feed_url: str | None = None


@dataclass(frozen=True)
class FetchResult:
    """Result of fetching, dispatching, or collecting a single source."""

    source_name: str
    source_type: SourceKind
    status: FetchStatus
    new_items: tuple[FeedItem, ...] = ()
    total_parsed: int = 0
    filtered_out: int = 0
    task_id: str | None = None
    pr_number: int | None = None
    error: str | None = None
    detail: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status != "error"

    def to_dict(self) -> dict[str, object]:
        return {
            "source_name": self.source_name,
            "source_type": self.source_type,
            "status": self.status,
            "succeeded": self.succeeded,
            "new_count": len(self.new_items),
            "total_parsed": self.total_parsed,
            "filtered_out": self.filtered_out,
            "task_id": self.task_id,
            "pr_number": self.pr_number,
            "error": self.error,
            "detail": self.detail,
            "new_items": [item.to_dict() for item in self.new_items],
        }


@dataclass(frozen=True)
class SourceState:
    """Persisted cursor & health state for a single source."""

    source_name: str
    etag: str | None = None
    last_modified: str | None = None
    last_fetched_at: str | None = None
    last_status: str | None = None
    last_error: str | None = None
    initialized: bool = False
    consecutive_errors: int = 0
    icon_url: str | None = None


@dataclass(frozen=True)
class CloudTaskRecord:
    """Persisted record of an asynchronous cloud crawl job."""

    task_id: str
    source_name: str
    provider: CloudProvider
    status: CloudTaskStatus
    created_at: str
    updated_at: str
    pr_number: int | None = None
    detail: str = ""
