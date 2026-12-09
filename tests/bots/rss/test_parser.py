"""Tests for RSS 2.0, RDF, Atom 1.0, JSON Feed 1.1 parsers and keyword filters."""

from __future__ import annotations

import json

import pytest

from bots.rss.filters import apply_tag_rules, filter_items
from bots.rss.models import TagRule
from bots.rss.parser import FeedParseError, parse_feed, parse_feed_document, parse_json_feed

RSS2_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Example Tech</title>
    <item>
      <title>Python 3.14 Released</title>
      <link>https://example.com/python-314</link>
      <guid>py-314</guid>
      <pubDate>Tue, 08 Dec 2026 10:00:00 +0000</pubDate>
      <dc:creator>Release Team</dc:creator>
      <category>Python</category>
      <description><![CDATA[<p>Big <b>speedup</b> in interpreter.</p>]]></description>
    </item>
    <item>
      <title>Malicious Link Item</title>
      <link>javascript:alert(1)</link>
      <description>Should drop unsafe url</description>
    </item>
  </channel>
</rss>
"""

ATOM_SAMPLE = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Blog</title>
  <entry>
    <id>tag:example.com,2026:1</id>
    <title>Async Rust Update</title>
    <link rel="alternate" href="https://example.com/rust-async"/>
    <updated>2026-12-09T01:30:00Z</updated>
    <author><name>Alice</name></author>
    <category term="rust"/>
    <summary>New runtime features.</summary>
  </entry>
</feed>
"""

JSON_FEED_SAMPLE = json.dumps(
    {
        "version": "https://jsonfeed.org/version/1.1",
        "title": "Cloud Watch",
        "items": [
            {
                "id": "watch-1",
                "title": "New Release v2.0",
                "url": "https://example.com/releases/v2",
                "summary": "Added sandbox support.",
                "date_published": "2026-12-09T00:00:00Z",
                "tags": ["release"],
            }
        ],
    }
)


def test_parse_rss2() -> None:
    items = parse_feed(RSS2_SAMPLE, source_name="tech", default_tags=("news",))
    assert len(items) == 2
    first = items[0]
    assert first.source_kind == "rss"
    assert first.title == "Python 3.14 Released"
    assert first.url == "https://example.com/python-314"
    assert first.external_id == "py-314"
    assert first.author == "Release Team"
    assert first.published_at == "2026-12-08T10:00:00+00:00"
    assert "Big speedup in interpreter." in first.summary
    assert first.tags == ("news", "Python")

    # Unsafe javascript: URL is stripped cleanly
    assert items[1].url == ""


def test_parse_atom() -> None:
    items = parse_feed(ATOM_SAMPLE, source_name="atom-blog", default_tags=("dev",))
    assert len(items) == 1
    item = items[0]
    assert item.source_kind == "atom"
    assert item.title == "Async Rust Update"
    assert item.url == "https://example.com/rust-async"
    assert item.author == "Alice"
    assert item.published_at == "2026-12-09T01:30:00+00:00"
    assert item.tags == ("dev", "rust")


def test_parse_json_feed_strict_mode() -> None:
    items = parse_json_feed(
        JSON_FEED_SAMPLE,
        source_name="watch",
        source_kind="cloud_watch",
        default_tags=("cloud",),
        strict=True,
    )
    assert len(items) == 1
    assert items[0].source_kind == "cloud_watch"
    assert items[0].tags == ("cloud", "release")

    # Rejects unsafe URL scheme in strict mode
    bad_url = json.dumps({"items": [{"id": "1", "title": "Bad", "url": "file:///etc/passwd"}]})
    with pytest.raises(FeedParseError, match="disallowed scheme"):
        parse_json_feed(bad_url, source_name="watch", strict=True)

    # Rejects non-list items
    with pytest.raises(FeedParseError, match="items"):
        parse_json_feed('{"items": "nope"}', source_name="watch", strict=True)


def test_keyword_filter() -> None:
    items = parse_feed(RSS2_SAMPLE, source_name="tech")
    kept, dropped = filter_items(items, include_keywords=("python",), exclude_keywords=("malicious",))
    assert len(kept) == 1
    assert kept[0].title == "Python 3.14 Released"
    assert dropped == 1


def test_extracts_feed_icon_enclosure_thumbnail_and_tag_rules() -> None:
    zenn_like = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Zenn</title>
    <image><url>https://static.zenn.studio/images/logo-only-dark.png</url></image>
    <item>
      <title>Claude Code Cache Optimization</title>
      <link>https://zenn.dev/example/articles/1</link>
      <enclosure url="https://res.cloudinary.com/zenn/image/upload/og.png?_a=1" length="0" type="false"/>
      <description>Reduced prompt cache writes.</description>
    </item>
  </channel>
</rss>
"""
    doc = parse_feed_document(zenn_like, source_name="zenn")
    assert doc.icon_url == "https://static.zenn.studio/images/logo-only-dark.png"
    assert len(doc.items) == 1
    assert doc.items[0].image_url == "https://res.cloudinary.com/zenn/image/upload/og.png?_a=1"

    enriched = apply_tag_rules(doc.items, [TagRule(tag="ai", keywords=("claude", "llm"))])
    assert "ai" in enriched[0].tags
