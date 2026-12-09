"""OPML 2.0 import and export helpers for standard RSS reader interoperability (stdlib only)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass

from bots.rss.models import SourceConfig
from bots.rss.security import is_safe_http_url_syntax

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class OpmlEntry:
    """Single feed entry imported from an OPML document."""

    name: str
    title: str
    url: str
    tags: tuple[str, ...] = ()


def _slugify(raw: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-._")
    if not cleaned or not cleaned[0].isalnum():
        return fallback
    return cleaned[:48]


def import_opml(xml_text: str) -> list[OpmlEntry]:
    """Parse an OPML document and return valid HTTP(S) feed entries."""
    root = ET.fromstring(xml_text)
    entries: list[OpmlEntry] = []
    used_names: set[str] = set()

    def _walk(elem: ET.Element, folder_tags: tuple[str, ...]) -> None:
        for child in elem:
            if child.tag.lower() != "outline":
                continue
            xml_url = (child.attrib.get("xmlUrl") or child.attrib.get("xmlurl") or "").strip()
            title = (child.attrib.get("title") or child.attrib.get("text") or "").strip()
            if xml_url:
                if not is_safe_http_url_syntax(xml_url):
                    continue
                base_name = _slugify(title or xml_url, f"feed-{len(entries) + 1}")
                name = base_name
                suffix = 2
                while name in used_names:
                    name = f"{base_name}-{suffix}"
                    suffix += 1
                used_names.add(name)
                entries.append(
                    OpmlEntry(
                        name=name,
                        title=title or name,
                        url=xml_url,
                        tags=folder_tags,
                    )
                )
            else:
                next_tags = (*folder_tags, title) if title else folder_tags
                _walk(child, next_tags)

    body = root.find("body")
    if body is not None:
        _walk(body, ())
    return entries


def render_opml_toml_snippet(entries: Sequence[OpmlEntry]) -> str:
    """Render imported OPML entries as `[[sources]]` TOML blocks for `rss.toml`."""
    blocks: list[str] = []
    for entry in entries:
        tags_lit = ", ".join(f'"{t}"' for t in entry.tags)
        escaped_url = entry.url.replace("\\", "\\\\").replace('"', '\\"')
        lines = [
            f"# {entry.title}",
            "[[sources]]",
            f'name = "{entry.name}"',
            'type = "feed"',
            f'url = "{escaped_url}"',
        ]
        if tags_lit:
            lines.append(f"tags = [{tags_lit}]")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_opml(sources: Sequence[SourceConfig], *, title: str = "Peanuts RSS Feeds") -> str:
    """Export configured `type = "feed"` sources as an OPML 2.0 XML document."""
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    title_el = ET.SubElement(head, "title")
    title_el.text = title
    body = ET.SubElement(opml, "body")

    for src in sources:
        if src.type != "feed" or not src.url:
            continue
        attrib: dict[str, str] = {
            "type": "rss",
            "text": src.name,
            "title": src.name,
            "xmlUrl": src.url,
        }
        if src.tags:
            attrib["category"] = ",".join(src.tags)
        ET.SubElement(body, "outline", attrib)

    ET.indent(opml, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(opml, encoding="unicode") + "\n"
