"""RSS 2.0, RSS 1.0 (RDF), Atom 1.0, and JSON Feed 1.1 parsers (stdlib only)."""

from __future__ import annotations

import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from bots.rss.models import FeedItem, ParsedFeed, compute_item_key
from bots.rss.security import is_safe_http_url_syntax, sanitize_text

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".svg")

MAX_CLOUD_ITEMS = 200
MAX_TITLE_LEN = 300
MAX_SUMMARY_LEN = 1200
MAX_AUTHOR_LEN = 120
MAX_TAG_LEN = 64
MAX_TAGS_PER_ITEM = 16


class FeedParseError(ValueError):
    """Raised when feed XML/JSON cannot be parsed or violates the expected schema."""


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _normalize_datetime(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    # Try ISO-8601 first
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except ValueError:
        pass
    # Try RFC 2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except (TypeError, ValueError):
        return None


def _clean_tags(raw_tags: list[str], default_tags: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in [*default_tags, *raw_tags]:
        tag = sanitize_text(raw, strip_html=True, max_length=MAX_TAG_LEN).strip()
        if not tag:
            continue
        low = tag.lower()
        if low in seen:
            continue
        seen.add(low)
        ordered.append(tag)
        if len(ordered) >= MAX_TAGS_PER_ITEM:
            break
    return tuple(ordered)


def _child_text(elem: ET.Element, *names: str) -> str | None:
    wanted = {name.lower() for name in names}
    for child in elem:
        if _local_name(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return None


def _looks_like_image_url(url: str, mime_type: str = "") -> bool:
    if not is_safe_http_url_syntax(url):
        return False
    if mime_type.lower().startswith("image/"):
        return True
    path_lower = urllib.parse.urlsplit(url).path.lower()
    return path_lower.endswith(_IMAGE_EXTS)


def _extract_item_image_url(elem: ET.Element) -> str | None:
    """Extract a safe HTTP(S) thumbnail/OGP image URL from RSS/Atom item elements."""
    for child in elem:
        name = _local_name(child.tag)
        if name == "thumbnail":
            url = (child.attrib.get("url") or "").strip()
            if is_safe_http_url_syntax(url):
                return url
        elif name == "content":
            url = (child.attrib.get("url") or "").strip()
            medium = (child.attrib.get("medium") or "").strip().lower()
            mime = (child.attrib.get("type") or "").strip().lower()
            if url and (medium == "image" or _looks_like_image_url(url, mime)):
                return url
        elif name == "enclosure":
            url = (child.attrib.get("url") or "").strip()
            mime = (child.attrib.get("type") or "").strip().lower()
            if url and _looks_like_image_url(url, mime):
                return url
        elif name == "link":
            rel = (child.attrib.get("rel") or "").strip().lower()
            href = (child.attrib.get("href") or "").strip()
            mime = (child.attrib.get("type") or "").strip().lower()
            if rel == "enclosure" and href and _looks_like_image_url(href, mime):
                return href
    return None


def _extract_rss_channel_icon(root: ET.Element) -> str | None:
    for child in root:
        if _local_name(child.tag) != "channel":
            continue
        for sub in child:
            if _local_name(sub.tag) == "image":
                img_url = (_child_text(sub, "url") or "").strip()
                if is_safe_http_url_syntax(img_url):
                    return img_url
    return None


def _extract_atom_feed_icon(root: ET.Element) -> str | None:
    for name in ("icon", "logo"):
        raw = (_child_text(root, name) or "").strip()
        if is_safe_http_url_syntax(raw):
            return raw
    return None


def _parse_rss_channel_items(
    item_elements: list[ET.Element],
    *,
    source_name: str,
    default_tags: tuple[str, ...],
    fetched_at: str,
) -> list[FeedItem]:
    items: list[FeedItem] = []
    for elem in item_elements:
        title = sanitize_text(_child_text(elem, "title"), max_length=MAX_TITLE_LEN)
        raw_link = (_child_text(elem, "link") or "").strip()
        url = raw_link if is_safe_http_url_syntax(raw_link) else ""
        guid = (_child_text(elem, "guid") or "").strip()
        if not url and is_safe_http_url_syntax(guid):
            url = guid
        summary = sanitize_text(
            _child_text(elem, "description", "summary", "encoded"),
            max_length=MAX_SUMMARY_LEN,
        )
        published_at = _normalize_datetime(_child_text(elem, "pubdate", "date", "published", "updated"))
        author_raw = _child_text(elem, "author", "creator")
        author = sanitize_text(author_raw, max_length=MAX_AUTHOR_LEN) or None

        raw_tags: list[str] = []
        for child in elem:
            if _local_name(child.tag) == "category":
                cat = "".join(child.itertext()).strip()
                if cat:
                    raw_tags.append(cat)

        if not title and not url:
            continue
        if not title:
            title = url

        external_id = guid or url or title
        item_key = compute_item_key(source_name, external_id, url, title)
        image_url = _extract_item_image_url(elem)
        items.append(
            FeedItem(
                source_name=source_name,
                source_kind="rss",
                item_key=item_key,
                external_id=external_id,
                title=title,
                url=url,
                summary=summary,
                published_at=published_at,
                author=author,
                tags=_clean_tags(raw_tags, default_tags),
                fetched_at=fetched_at,
                image_url=image_url,
            )
        )
    return items


def _extract_atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        if not href or not is_safe_http_url_syntax(href):
            continue
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if rel == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def _parse_atom_entries(
    root: ET.Element,
    *,
    source_name: str,
    default_tags: tuple[str, ...],
    fetched_at: str,
) -> list[FeedItem]:
    items: list[FeedItem] = []
    for child in root:
        if _local_name(child.tag) != "entry":
            continue
        title = sanitize_text(_child_text(child, "title"), max_length=MAX_TITLE_LEN)
        url = _extract_atom_link(child)
        entry_id = (_child_text(child, "id") or "").strip()
        summary = sanitize_text(_child_text(child, "summary", "content"), max_length=MAX_SUMMARY_LEN)
        published_at = _normalize_datetime(_child_text(child, "published", "updated"))

        author: str | None = None
        raw_tags: list[str] = []
        for sub in child:
            sub_name = _local_name(sub.tag)
            if sub_name == "author" and author is None:
                author_name = _child_text(sub, "name") or "".join(sub.itertext()).strip()
                author = sanitize_text(author_name, max_length=MAX_AUTHOR_LEN) or None
            elif sub_name == "category":
                term = (sub.attrib.get("label") or sub.attrib.get("term") or "").strip()
                if term:
                    raw_tags.append(term)

        if not title and not url:
            continue
        if not title:
            title = url

        external_id = entry_id or url or title
        item_key = compute_item_key(source_name, external_id, url, title)
        image_url = _extract_item_image_url(child)
        items.append(
            FeedItem(
                source_name=source_name,
                source_kind="atom",
                item_key=item_key,
                external_id=external_id,
                title=title,
                url=url,
                summary=summary,
                published_at=published_at,
                author=author,
                tags=_clean_tags(raw_tags, default_tags),
                fetched_at=fetched_at,
                image_url=image_url,
            )
        )
    return items


def parse_json_feed(
    raw_text: str,
    *,
    source_name: str,
    source_kind: str = "json_feed",
    default_tags: tuple[str, ...] = (),
    fetched_at: str | None = None,
    strict: bool = False,
) -> list[FeedItem]:
    """Parse a JSON Feed 1.1 (or Peanuts simplified feed) document into normalized FeedItems.

    When `strict=True` (used for untrusted cloud watch outputs), enforces tight structural
    validation, URL scheme validation, and item count limits.
    """
    ts = fetched_at or datetime.now(UTC).isoformat()
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise FeedParseError(f"Invalid JSON feed: {exc}") from exc

    if not isinstance(doc, dict):
        raise FeedParseError("JSON feed root must be an object")

    raw_items = doc.get("items")
    if not isinstance(raw_items, list):
        raise FeedParseError("JSON feed must contain an 'items' array")
    if strict and len(raw_items) > MAX_CLOUD_ITEMS:
        raise FeedParseError(f"Cloud JSON feed exceeds maximum allowed items ({MAX_CLOUD_ITEMS})")

    items: list[FeedItem] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            if strict:
                raise FeedParseError(f"items[{idx}] must be an object")
            continue

        raw_url = entry.get("url") or entry.get("external_url") or ""
        if not isinstance(raw_url, str):
            if strict:
                raise FeedParseError(f"items[{idx}].url must be a string")
            raw_url = ""
        raw_url = raw_url.strip()
        if raw_url and not is_safe_http_url_syntax(raw_url):
            if strict:
                raise FeedParseError(f"items[{idx}].url has disallowed scheme or invalid URL: {raw_url!r}")
            raw_url = ""

        raw_title = entry.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            if strict:
                raise FeedParseError(f"items[{idx}].title must be a string")
            raw_title = ""
        title = sanitize_text(raw_title, max_length=MAX_TITLE_LEN)

        raw_summary = entry.get("summary") or entry.get("content_text") or entry.get("content_html") or ""
        if not isinstance(raw_summary, str):
            raw_summary = ""
        summary = sanitize_text(raw_summary, max_length=MAX_SUMMARY_LEN)

        raw_id = entry.get("id")
        external_id = str(raw_id).strip() if isinstance(raw_id, (str, int)) else ""

        raw_date = entry.get("date_published") or entry.get("date_modified") or entry.get("published_at")
        published_at = _normalize_datetime(raw_date) if isinstance(raw_date, str) else None

        author: str | None = None
        authors = entry.get("authors")
        if isinstance(authors, list) and authors:
            first_author = authors[0]
            if isinstance(first_author, dict) and isinstance(first_author.get("name"), str):
                author = sanitize_text(first_author["name"], max_length=MAX_AUTHOR_LEN) or None
            elif isinstance(first_author, str):
                author = sanitize_text(first_author, max_length=MAX_AUTHOR_LEN) or None
        elif isinstance(entry.get("author"), dict):
            author_dict = entry["author"]
            if isinstance(author_dict.get("name"), str):
                author = sanitize_text(author_dict["name"], max_length=MAX_AUTHOR_LEN) or None
        elif isinstance(entry.get("author"), str):
            author = sanitize_text(entry["author"], max_length=MAX_AUTHOR_LEN) or None

        raw_tags: list[str] = []
        tags_val = entry.get("tags")
        if isinstance(tags_val, list):
            for tag_entry in tags_val:
                if isinstance(tag_entry, str):
                    raw_tags.append(tag_entry)

        if not title and not raw_url:
            if strict:
                raise FeedParseError(f"items[{idx}] must have at least 'title' or 'url'")
            continue
        if not title:
            title = raw_url
        if not external_id:
            external_id = raw_url or title

        raw_image = entry.get("image") or entry.get("banner_image")
        image_url: str | None = None
        if isinstance(raw_image, str):
            cleaned_img = raw_image.strip()
            if cleaned_img and is_safe_http_url_syntax(cleaned_img):
                image_url = cleaned_img

        item_key = compute_item_key(source_name, external_id, raw_url, title)
        items.append(
            FeedItem(
                source_name=source_name,
                source_kind=source_kind,
                item_key=item_key,
                external_id=external_id,
                title=title,
                url=raw_url,
                summary=summary,
                published_at=published_at,
                author=author,
                tags=_clean_tags(raw_tags, default_tags),
                fetched_at=ts,
                image_url=image_url,
            )
        )
    return items


def parse_feed_document(
    raw_bytes: bytes,
    *,
    source_name: str,
    default_tags: tuple[str, ...] = (),
    fetched_at: str | None = None,
) -> ParsedFeed:
    """Auto-detect and parse RSS/Atom/JSON Feed, returning both items and feed-level icon metadata."""
    ts = fetched_at or datetime.now(UTC).isoformat()
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
    if not text:
        raise FeedParseError("Empty feed response")

    if text.startswith("{"):
        items = parse_json_feed(
            text,
            source_name=source_name,
            source_kind="json_feed",
            default_tags=default_tags,
            fetched_at=ts,
            strict=False,
        )
        icon_url: str | None = None
        try:
            doc = json.loads(text)
            if isinstance(doc, dict):
                for key in ("icon", "favicon"):
                    val = doc.get(key)
                    if isinstance(val, str) and is_safe_http_url_syntax(val.strip()):
                        icon_url = val.strip()
                        break
        except json.JSONDecodeError:
            pass
        return ParsedFeed(items=tuple(items), icon_url=icon_url)

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise FeedParseError(f"Invalid XML feed: {exc}") from exc

    root_name = _local_name(root.tag)
    if root_name == "feed":
        return ParsedFeed(
            items=tuple(_parse_atom_entries(root, source_name=source_name, default_tags=default_tags, fetched_at=ts)),
            icon_url=_extract_atom_feed_icon(root),
        )

    if root_name == "rss":
        item_elements: list[ET.Element] = []
        for child in root:
            if _local_name(child.tag) == "channel":
                for sub in child:
                    if _local_name(sub.tag) == "item":
                        item_elements.append(sub)
        return ParsedFeed(
            items=tuple(
                _parse_rss_channel_items(
                    item_elements,
                    source_name=source_name,
                    default_tags=default_tags,
                    fetched_at=ts,
                )
            ),
            icon_url=_extract_rss_channel_icon(root),
        )

    if root_name == "rdf":
        item_elements = [child for child in root if _local_name(child.tag) == "item"]
        return ParsedFeed(
            items=tuple(
                _parse_rss_channel_items(
                    item_elements,
                    source_name=source_name,
                    default_tags=default_tags,
                    fetched_at=ts,
                )
            ),
            icon_url=None,
        )

    raise FeedParseError(f"Unsupported feed root element: <{root.tag}>")


def parse_feed(
    raw_bytes: bytes,
    *,
    source_name: str,
    default_tags: tuple[str, ...] = (),
    fetched_at: str | None = None,
) -> list[FeedItem]:
    """Auto-detect and parse RSS 2.0, RSS 1.0 (RDF), Atom 1.0, or JSON Feed 1.1."""
    return list(
        parse_feed_document(
            raw_bytes,
            source_name=source_name,
            default_tags=default_tags,
            fetched_at=fetched_at,
        ).items
    )
