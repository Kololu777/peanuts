"""Centralized HTML artifact store, metadata extractor, and static site builder (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal, override

ArtifactKind = Literal["report", "explain", "architecture", "review", "dashboard", "note"]

VALID_KINDS: tuple[ArtifactKind, ...] = ("report", "explain", "architecture", "review", "dashboard", "note")
MANIFEST_VERSION = 1

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,95}$")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")

VIEWER_HTML_TEMPLATE_PATH = Path(__file__).resolve().parent / "viewer.html"


class ArtifactStoreError(ValueError):
    """Base error for invalid artifact operations."""


class ArtifactNotFoundError(ArtifactStoreError):
    """Raised when an artifact ID does not exist."""


class ArtifactExistsError(ArtifactStoreError):
    """Raised when attempting to overwrite an existing artifact slug without overwrite=True."""


@dataclass(frozen=True)
class ExtractedHtmlMeta:
    """Metadata extracted from an HTML document's `<title>`, `<h1>`, and `<meta>` tags."""

    title: str | None = None
    kind: ArtifactKind | None = None
    project: str | None = None
    tags: tuple[str, ...] = ()
    summary: str | None = None


@dataclass(frozen=True)
class ArtifactRecord:
    """Metadata for a single HTML artifact stored in the centralized hub."""

    id: str
    title: str
    kind: ArtifactKind
    file: str  # Relative path from artifacts_dir, e.g. "artifacts/<id>.html"
    created_at: str  # ISO-8601 UTC timestamp
    updated_at: str  # ISO-8601 UTC timestamp
    size_bytes: int
    project: str = ""
    tags: tuple[str, ...] = ()
    summary: str = ""
    pinned: bool = False
    source_cwd: str = ""
    discovered: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "file": self.file,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "size_bytes": self.size_bytes,
            "project": self.project,
            "tags": list(self.tags),
            "summary": self.summary,
            "pinned": self.pinned,
            "source_cwd": self.source_cwd,
            "discovered": self.discovered,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> ArtifactRecord | None:
        raw_id = data.get("id")
        if not isinstance(raw_id, str) or not _SAFE_ID_RE.match(raw_id):
            return None
        raw_title = data.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else raw_id
        kind = normalize_kind(data.get("kind"))
        raw_file = data.get("file")
        file_rel = (
            raw_file if isinstance(raw_file, str) and raw_file.startswith("artifacts/") else f"artifacts/{raw_id}.html"
        )
        raw_created = data.get("created_at")
        created_at = raw_created if isinstance(raw_created, str) else utc_now_iso()
        raw_updated = data.get("updated_at")
        updated_at = raw_updated if isinstance(raw_updated, str) else created_at
        raw_size = data.get("size_bytes")
        size_bytes = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
        raw_project = data.get("project")
        project = raw_project if isinstance(raw_project, str) else ""
        tags = normalize_tags(data.get("tags"))
        raw_summary = data.get("summary")
        summary = raw_summary if isinstance(raw_summary, str) else ""
        pinned = bool(data.get("pinned", False))
        raw_cwd = data.get("source_cwd")
        source_cwd = raw_cwd if isinstance(raw_cwd, str) else ""
        discovered = bool(data.get("discovered", False))
        return cls(
            id=raw_id,
            title=title,
            kind=kind,
            file=file_rel,
            created_at=created_at,
            updated_at=updated_at,
            size_bytes=size_bytes,
            project=project.strip(),
            tags=tags,
            summary=summary.strip(),
            pinned=pinned,
            source_cwd=source_cwd.strip(),
            discovered=discovered,
        )


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format (seconds precision)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _mtime_to_iso(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_kind(raw: object, default: ArtifactKind = "note") -> ArtifactKind:
    """Normalize a kind string into one of VALID_KINDS."""
    if not isinstance(raw, str):
        return default
    cleaned = raw.strip().lower()
    if cleaned == "report":
        return "report"
    if cleaned == "explain":
        return "explain"
    if cleaned == "architecture":
        return "architecture"
    if cleaned == "review":
        return "review"
    if cleaned == "dashboard":
        return "dashboard"
    if cleaned == "note":
        return "note"
    return default


def normalize_tags(raw: object) -> tuple[str, ...]:
    """Normalize tags from a list/tuple or comma-separated string into deduplicated lowercase strings."""
    items: list[str] = []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = [p for p in raw if isinstance(p, str)]
    else:
        return ()

    seen: set[str] = set()
    for part in parts:
        cleaned = part.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            items.append(cleaned)
    return tuple(items)


def slugify(text: str, *, max_len: int = 48) -> str:
    """Convert arbitrary text into a lowercase ASCII URL/filename-safe slug."""
    lowered = text.strip().lower()
    slug = _SLUG_STRIP_RE.sub("-", lowered).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug


def validate_artifact_id(artifact_id: str) -> str:
    """Validate an artifact ID so it cannot escape the `artifacts/` directory."""
    cleaned = artifact_id.strip().lower()
    if not _SAFE_ID_RE.match(cleaned):
        raise ArtifactStoreError(
            f"Invalid artifact id {artifact_id!r}; expected lowercase ASCII letters, digits, '-' or '_' (1-96 chars)."
        )
    return cleaned


class _HtmlMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._in_h1 = False
        self._title_parts: list[str] = []
        self._h1_parts: list[str] = []
        self.meta: dict[str, str] = {}

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "title" and not self._title_parts:
            self._in_title = True
        elif lower == "h1" and not self._h1_parts:
            self._in_h1 = True
        elif lower == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            name = attr_map.get("name", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if name and content and name not in self.meta:
                self.meta[name] = content

    @override
    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "title":
            self._in_title = False
        elif lower == "h1":
            self._in_h1 = False

    @override
    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_h1:
            self._h1_parts.append(data)

    def result(self) -> ExtractedHtmlMeta:
        raw_title = (
            self.meta.get("artifact:title")
            or " ".join("".join(self._title_parts).split())
            or " ".join("".join(self._h1_parts).split())
        )
        raw_kind = self.meta.get("artifact:kind")
        kind: ArtifactKind | None = None
        if raw_kind:
            cleaned = raw_kind.strip().lower()
            if cleaned in VALID_KINDS:
                kind = normalize_kind(cleaned)
        project = self.meta.get("artifact:project") or None
        tags = normalize_tags(self.meta.get("artifact:tags", ""))
        summary = self.meta.get("artifact:summary") or self.meta.get("description") or None
        return ExtractedHtmlMeta(
            title=raw_title or None,
            kind=kind,
            project=project,
            tags=tags,
            summary=summary,
        )


def extract_html_meta(html_text: str) -> ExtractedHtmlMeta:
    """Parse `<title>`, `<h1>`, and `<meta name='artifact:*'>` / `description` from HTML."""
    parser = _HtmlMetaParser()
    # Parse only the first 64 KiB for metadata efficiency on large interactive HTML files.
    parser.feed(html_text[:65536])
    parser.close()
    return parser.result()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


class ArtifactStore:
    """Manages a centralized directory of standalone HTML artifacts, manifest.json, and static index.html."""

    def __init__(self, root_dir: Path, *, site_title: str = "Peanuts Artifacts") -> None:
        self.root_dir = root_dir.expanduser().resolve()
        self.artifacts_subdir = self.root_dir / "artifacts"
        self.manifest_path = self.root_dir / "manifest.json"
        self.index_path = self.root_dir / "index.html"
        self.site_title = site_title

    def ensure_initialized(self) -> None:
        """Create directory layout, initial manifest.json, and static index.html if missing."""
        self.artifacts_subdir.mkdir(parents=True, exist_ok=True)
        if not self.manifest_path.is_file():
            self._write_manifest([])
        if not self.index_path.is_file():
            self.write_viewer_html()

    def write_viewer_html(self) -> Path:
        """Write the static gallery/viewer `index.html` into the store root."""
        template = VIEWER_HTML_TEMPLATE_PATH.read_text(encoding="utf-8")
        rendered = template.replace("__PEANUTS_SITE_TITLE__", self.site_title)
        _atomic_write_text(self.index_path, rendered)
        return self.index_path

    def _read_manifest_records(self) -> list[ArtifactRecord]:
        if not self.manifest_path.is_file():
            return []
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, dict):
            return []
        raw_items = raw.get("artifacts")
        if not isinstance(raw_items, list):
            return []
        records: list[ArtifactRecord] = []
        seen: set[str] = set()
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            rec = ArtifactRecord.from_dict(entry)
            if rec is not None and rec.id not in seen:
                seen.add(rec.id)
                records.append(rec)
        return records

    def _write_manifest(self, records: list[ArtifactRecord]) -> dict[str, object]:
        # Sort pinned first, then newest updated_at descending
        ordered = sorted(records, key=lambda r: r.updated_at, reverse=True)
        ordered.sort(key=lambda r: not r.pinned)
        payload: dict[str, object] = {
            "version": MANIFEST_VERSION,
            "site_title": self.site_title,
            "generated_at": utc_now_iso(),
            "count": len(ordered),
            "artifacts": [r.to_dict() for r in ordered],
        }
        _atomic_write_text(self.manifest_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return payload

    def artifact_file_path(self, artifact_id: str) -> Path:
        """Resolve an artifact ID to its HTML file path safely inside `artifacts/`."""
        safe_id = validate_artifact_id(artifact_id)
        target = (self.artifacts_subdir / f"{safe_id}.html").resolve()
        artifacts_root = self.artifacts_subdir.resolve()
        if target.parent != artifacts_root:
            raise ArtifactStoreError(f"Unsafe artifact path for id {artifact_id!r}")
        return target

    def _generate_unique_id(
        self,
        *,
        title: str,
        kind: ArtifactKind,
        html_text: str,
        requested_slug: str | None,
        overwrite: bool,
        existing_ids: set[str],
    ) -> str:
        if requested_slug is not None and requested_slug.strip():
            # Reject explicit path separators or traversal before sanitizing
            if "/" in requested_slug or "\\" in requested_slug or ".." in requested_slug:
                raise ArtifactStoreError(f"Slug must not contain path separators or '..': {requested_slug!r}")
            cleaned = slugify(requested_slug, max_len=96)
            safe_id = validate_artifact_id(cleaned)
            if safe_id in existing_ids and not overwrite:
                raise ArtifactExistsError(
                    f"Artifact {safe_id!r} already exists. Pass overwrite=True (--overwrite) to replace it."
                )
            return safe_id

        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        title_slug = slugify(title, max_len=48)
        if not title_slug:
            digest = hashlib.sha256(f"{title}\n{html_text[:512]}".encode()).hexdigest()[:6]
            title_slug = f"{kind}-{digest}"
        base_id = validate_artifact_id(f"{stamp}-{title_slug}")
        if base_id not in existing_ids:
            return base_id
        for suffix in range(2, 1000):
            candidate = validate_artifact_id(f"{base_id[:88]}-{suffix}")
            if candidate not in existing_ids:
                return candidate
        raise ArtifactStoreError("Could not allocate a unique artifact ID")

    def add_artifact(
        self,
        html_text: str,
        *,
        title: str | None = None,
        kind: ArtifactKind | None = None,
        project: str | None = None,
        tags: tuple[str, ...] | list[str] | str | None = None,
        summary: str | None = None,
        slug: str | None = None,
        pinned: bool = False,
        overwrite: bool = False,
        source_cwd: str = "",
        rebuild_viewer: bool = True,
    ) -> ArtifactRecord:
        """Store an HTML artifact, update manifest.json, and keep static index.html up to date."""
        if not html_text.strip():
            raise ArtifactStoreError("HTML content is empty.")
        self.ensure_initialized()

        extracted = extract_html_meta(html_text)
        resolved_kind: ArtifactKind = kind or extracted.kind or "report"
        resolved_title = (title or "").strip() or extracted.title or "Untitled Artifact"
        resolved_project = (project or "").strip() or (extracted.project or "")
        resolved_tags = normalize_tags(tags) if tags is not None else extracted.tags
        resolved_summary = (summary or "").strip() or (extracted.summary or "")

        records = self._read_manifest_records()
        existing_map = {r.id: r for r in records}
        artifact_id = self._generate_unique_id(
            title=resolved_title,
            kind=resolved_kind,
            html_text=html_text,
            requested_slug=slug,
            overwrite=overwrite,
            existing_ids=set(existing_map.keys()),
        )

        target_path = self.artifact_file_path(artifact_id)
        encoded = html_text.encode("utf-8")
        _atomic_write_text(target_path, html_text)

        now = utc_now_iso()
        prev = existing_map.get(artifact_id)
        record = ArtifactRecord(
            id=artifact_id,
            title=resolved_title,
            kind=resolved_kind,
            file=f"artifacts/{artifact_id}.html",
            created_at=prev.created_at if prev is not None else now,
            updated_at=now,
            size_bytes=len(encoded),
            project=resolved_project,
            tags=resolved_tags,
            summary=resolved_summary,
            pinned=pinned or (prev.pinned if prev is not None else False),
            source_cwd=source_cwd.strip() or (prev.source_cwd if prev is not None else ""),
            discovered=False,
        )

        updated_records = [r for r in records if r.id != artifact_id]
        updated_records.append(record)
        self._write_manifest(updated_records)
        if rebuild_viewer:
            self.write_viewer_html()
        return record

    def scan_artifacts(self, *, prune: bool = False) -> list[ArtifactRecord]:
        """Synchronize `manifest.json` with `artifacts/*.html`, auto-discovering dropped HTML files."""
        self.ensure_initialized()
        records = self._read_manifest_records()
        by_id: dict[str, ArtifactRecord] = {r.id: r for r in records}
        seen_on_disk: set[str] = set()
        changed = False

        artifacts_root = self.artifacts_subdir.resolve()
        for html_file in sorted(self.artifacts_subdir.glob("*.html")):
            if html_file.name.startswith("."):
                continue
            try:
                resolved_file = html_file.resolve()
            except OSError:
                continue
            if resolved_file.parent != artifacts_root or not resolved_file.is_file():
                continue

            stem = html_file.stem
            if not _SAFE_ID_RE.match(stem):
                safe_stem = slugify(stem, max_len=96)
                if not safe_stem or not _SAFE_ID_RE.match(safe_stem):
                    continue
                # Auto-normalize non-ASCII / space-containing dropped filenames into safe IDs
                candidate = safe_stem
                idx = 2
                while (self.artifacts_subdir / f"{candidate}.html").exists() and candidate != stem:
                    candidate = f"{safe_stem[:88]}-{idx}"
                    idx += 1
                new_path = self.artifacts_subdir / f"{candidate}.html"
                html_file.rename(new_path)
                html_file = new_path
                stem = candidate
                changed = True

            seen_on_disk.add(stem)
            stat = html_file.stat()
            size_bytes = stat.st_size
            mtime_iso = _mtime_to_iso(stat.st_mtime)

            existing = by_id.get(stem)
            if existing is None:
                try:
                    html_text = html_file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                meta = extract_html_meta(html_text)
                by_id[stem] = ArtifactRecord(
                    id=stem,
                    title=meta.title or stem.replace("-", " ").replace("_", " ").title(),
                    kind=meta.kind or "note",
                    file=f"artifacts/{stem}.html",
                    created_at=mtime_iso,
                    updated_at=mtime_iso,
                    size_bytes=size_bytes,
                    project=meta.project or "",
                    tags=meta.tags,
                    summary=meta.summary or "",
                    pinned=False,
                    source_cwd="",
                    discovered=True,
                )
                changed = True
            else:
                if existing.size_bytes != size_bytes or (existing.discovered and mtime_iso > existing.updated_at):
                    updated = replace(
                        existing,
                        size_bytes=size_bytes,
                        updated_at=max(existing.updated_at, mtime_iso),
                    )
                    by_id[stem] = updated
                    changed = True

        if prune:
            missing_ids = [aid for aid in by_id if aid not in seen_on_disk]
            for aid in missing_ids:
                del by_id[aid]
                changed = True

        result = list(by_id.values())
        if changed or not self.manifest_path.is_file():
            self._write_manifest(result)
        return self._read_manifest_records()

    def list_artifacts(
        self,
        *,
        kind: ArtifactKind | None = None,
        project: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        pinned_only: bool = False,
        auto_scan: bool = True,
    ) -> list[ArtifactRecord]:
        """Return artifacts matching the optional filter criteria."""
        records = self.scan_artifacts(prune=True) if auto_scan else self._read_manifest_records()
        filtered: list[ArtifactRecord] = []
        q_lower = query.strip().lower() if query else ""
        proj_lower = project.strip().lower() if project else ""
        tag_lower = tag.strip().lower() if tag else ""

        for rec in records:
            if kind and rec.kind != kind:
                continue
            if pinned_only and not rec.pinned:
                continue
            if proj_lower and rec.project.lower() != proj_lower:
                continue
            if tag_lower and not any(t.lower() == tag_lower for t in rec.tags):
                continue
            if q_lower:
                haystack = " ".join([rec.id, rec.title, rec.summary, rec.project, " ".join(rec.tags)]).lower()
                if q_lower not in haystack:
                    continue
            filtered.append(rec)
        return filtered

    def get_artifact(self, artifact_id: str, *, auto_scan: bool = True) -> ArtifactRecord:
        """Look up a single artifact record by ID."""
        safe_id = validate_artifact_id(artifact_id)
        records = self.scan_artifacts(prune=False) if auto_scan else self._read_manifest_records()
        for rec in records:
            if rec.id == safe_id:
                return rec
        raise ArtifactNotFoundError(f"Artifact not found: {safe_id}")

    def update_artifact(
        self,
        artifact_id: str,
        *,
        title: str | None = None,
        kind: ArtifactKind | None = None,
        project: str | None = None,
        tags: tuple[str, ...] | list[str] | str | None = None,
        summary: str | None = None,
        pinned: bool | None = None,
    ) -> ArtifactRecord:
        """Update mutable metadata (e.g., pin/unpin, title, tags) for an existing artifact."""
        safe_id = validate_artifact_id(artifact_id)
        records = self.scan_artifacts(prune=False)
        found: ArtifactRecord | None = None
        others: list[ArtifactRecord] = []
        for rec in records:
            if rec.id == safe_id:
                found = rec
            else:
                others.append(rec)
        if found is None:
            raise ArtifactNotFoundError(f"Artifact not found: {safe_id}")

        updated = replace(
            found,
            title=title.strip() if title is not None and title.strip() else found.title,
            kind=kind if kind is not None else found.kind,
            project=project.strip() if project is not None else found.project,
            tags=normalize_tags(tags) if tags is not None else found.tags,
            summary=summary.strip() if summary is not None else found.summary,
            pinned=pinned if pinned is not None else found.pinned,
            updated_at=utc_now_iso(),
        )
        others.append(updated)
        self._write_manifest(others)
        return updated

    def remove_artifact(self, artifact_id: str) -> ArtifactRecord:
        """Delete an artifact's HTML file and remove it from `manifest.json`."""
        safe_id = validate_artifact_id(artifact_id)
        records = self.scan_artifacts(prune=False)
        target: ArtifactRecord | None = None
        remaining: list[ArtifactRecord] = []
        for rec in records:
            if rec.id == safe_id:
                target = rec
            else:
                remaining.append(rec)
        if target is None:
            raise ArtifactNotFoundError(f"Artifact not found: {safe_id}")

        html_path = self.artifact_file_path(safe_id)
        if html_path.is_file():
            html_path.unlink()
        self._write_manifest(remaining)
        return target

    def build_static_site(self, *, prune: bool = True) -> dict[str, object]:
        """Rebuild `manifest.json` and `index.html` so the store is ready for S3/CloudFront/static hosting."""
        records = self.scan_artifacts(prune=prune)
        manifest = self._write_manifest(records)
        self.write_viewer_html()
        return manifest

    def compute_revision(self) -> tuple[str, int]:
        """Compute a lightweight fingerprint of the store for browser live-reload polling."""
        self.artifacts_subdir.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        count = 0
        if self.manifest_path.is_file():
            st = self.manifest_path.stat()
            hasher.update(f"m:{st.st_mtime_ns}:{st.st_size}\n".encode())
        for html_file in sorted(self.artifacts_subdir.glob("*.html")):
            if html_file.name.startswith("."):
                continue
            try:
                st = html_file.stat()
            except OSError:
                continue
            count += 1
            hasher.update(f"f:{html_file.name}:{st.st_mtime_ns}:{st.st_size}\n".encode())
        return hasher.hexdigest()[:16], count
