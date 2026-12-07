"""Safe Cobertura `coverage.xml` parser for `skills.local_ci` (trusted host only, stdlib only)."""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

from skills.local_ci.config import is_path_inside
from skills.local_ci.models import CoverageSummary, FileCoverage

MAX_COVERAGE_XML_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap against XML bombs
_FORBIDDEN_XML_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+\-]+$")


class CoverageParseError(ValueError):
    """Raised when a coverage XML file is missing, unsafe, or malformed."""


def format_line_ranges(lines: Sequence[int], *, max_ranges: int = 8) -> str:
    """Compress sorted line numbers into compact ranges like `10-14, 22, 30-31`."""
    unique = sorted({n for n in lines if n > 0})
    if not unique:
        return "-"
    ranges: list[str] = []
    start = prev = unique[0]
    for num in unique[1:]:
        if num == prev + 1:
            prev = num
            continue
        ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
        start = prev = num
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    if len(ranges) > max_ranges:
        return ", ".join(ranges[:max_ranges]) + f", ... (+{len(ranges) - max_ranges})"
    return ", ".join(ranges)


def _safe_int(raw: str | None) -> int:
    if raw is None:
        return 0
    try:
        val = int(raw.strip())
    except ValueError:
        return 0
    return max(0, val)


def _safe_rate_pct(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val < 0.0:
        return 0.0
    # Cobertura uses 0.0..1.0; clamp defensively.
    return min(100.0, val * 100.0)


def _normalize_repo_file_path(raw_filename: str, workspace_root: Path) -> str | None:
    """Normalize a Cobertura `<class filename=...>` path and verify it is a safe relative path inside workspace."""
    cleaned = raw_filename.strip().replace("\\", "/")
    if not cleaned:
        return None
    # Strip common container workspace prefixes if present.
    for prefix in ("/workspace/", "./"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    cleaned = cleaned.lstrip("/")
    if not cleaned or ".." in cleaned.split("/"):
        return None
    if not _SAFE_REL_PATH_RE.match(cleaned):
        return None

    # Verify the file exists inside the ephemeral workspace (or under `src/`), preventing spoofed paths.
    candidates = [cleaned]
    if not cleaned.startswith("src/"):
        candidates.append(f"src/{cleaned}")
    for cand in candidates:
        full = workspace_root / cand
        if full.is_file() and not full.is_symlink() and is_path_inside(full, workspace_root):
            return cand
    return cleaned


def parse_cobertura_coverage_xml(
    workspace_dir: Path,
    relative_xml_path: str,
    *,
    job_name: str,
) -> CoverageSummary:
    """Safely read and parse a Cobertura XML report written inside an isolated job workspace."""
    rel = Path(relative_xml_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise CoverageParseError(f"coverage_xml must be a relative path inside workspace, got {relative_xml_path!r}")

    ws_resolved = workspace_dir.expanduser().resolve()
    target = ws_resolved / rel

    # Reject symlinks along the path or escaping outside the ephemeral workspace directory.
    cur = ws_resolved
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise CoverageParseError(f"Refusing symlink in coverage_xml path: {relative_xml_path!r}")
    if not is_path_inside(target, ws_resolved):
        raise CoverageParseError(f"coverage_xml escapes workspace: {relative_xml_path!r}")
    if not target.is_file():
        raise CoverageParseError(f"Coverage XML file not found: {relative_xml_path!r}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise CoverageParseError(f"Failed to open coverage XML {relative_xml_path!r}: {exc}") from exc

    fd_owned = True
    try:
        st = os.fstat(fd)
        if st.st_size > MAX_COVERAGE_XML_BYTES:
            raise CoverageParseError(
                f"Coverage XML {relative_xml_path!r} exceeds size limit ({st.st_size} > {MAX_COVERAGE_XML_BYTES} bytes)"
            )
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            raw_bytes = fh.read(MAX_COVERAGE_XML_BYTES + 1)
    finally:
        if fd_owned:
            os.close(fd)

    if len(raw_bytes) > MAX_COVERAGE_XML_BYTES:
        raise CoverageParseError(f"Coverage XML {relative_xml_path!r} exceeds {MAX_COVERAGE_XML_BYTES} bytes")
    if _FORBIDDEN_XML_DECL_RE.search(raw_bytes):
        raise CoverageParseError("Refusing coverage XML containing DOCTYPE or ENTITY declarations")

    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise CoverageParseError(f"Malformed coverage XML {relative_xml_path!r}: {exc}") from exc

    if root.tag != "coverage":
        raise CoverageParseError(f"Expected Cobertura <coverage> root element, got <{root.tag}>")

    lines_covered = _safe_int(root.attrib.get("lines-covered"))
    lines_valid = _safe_int(root.attrib.get("lines-valid"))
    branches_covered = _safe_int(root.attrib.get("branches-covered"))
    branches_valid = _safe_int(root.attrib.get("branches-valid"))

    # Aggregate per-file line hits across all `<class>` elements (multiple classes can map to one file).
    file_line_hits: dict[str, dict[int, int]] = {}
    for cls_el in root.findall(".//class"):
        fname = cls_el.attrib.get("filename", "")
        norm_path = _normalize_repo_file_path(fname, ws_resolved)
        if norm_path is None:
            continue
        hits_map = file_line_hits.setdefault(norm_path, {})
        for line_el in cls_el.findall("./lines/line"):
            num = _safe_int(line_el.attrib.get("number"))
            hits = _safe_int(line_el.attrib.get("hits"))
            if num > 0:
                hits_map[num] = max(hits_map.get(num, 0), hits)

    file_summaries: list[FileCoverage] = []
    agg_covered = 0
    agg_valid = 0
    for fpath in sorted(file_line_hits.keys()):
        hits_map = file_line_hits[fpath]
        f_valid = len(hits_map)
        f_covered = sum(1 for h in hits_map.values() if h > 0)
        f_missing = tuple(sorted(num for num, h in hits_map.items() if h == 0))
        f_rate = (f_covered / f_valid * 100.0) if f_valid > 0 else 100.0
        agg_covered += f_covered
        agg_valid += f_valid
        file_summaries.append(
            FileCoverage(
                path=fpath,
                lines_covered=f_covered,
                lines_valid=f_valid,
                line_rate=round(f_rate, 2),
                missing_lines=f_missing,
            )
        )

    if lines_valid == 0 and agg_valid > 0:
        lines_valid = agg_valid
        lines_covered = agg_covered

    attr_line_rate = _safe_rate_pct(root.attrib.get("line-rate"))
    if lines_valid > 0:
        line_rate = round((lines_covered / lines_valid) * 100.0, 2)
    elif attr_line_rate is not None:
        line_rate = round(attr_line_rate, 2)
    else:
        line_rate = 0.0

    attr_branch_rate = _safe_rate_pct(root.attrib.get("branch-rate"))
    if branches_valid > 0:
        branch_rate: float | None = round((branches_covered / branches_valid) * 100.0, 2)
    elif attr_branch_rate is not None:
        branch_rate = round(attr_branch_rate, 2)
    else:
        branch_rate = None

    return CoverageSummary(
        job_name=job_name,
        source_file=relative_xml_path,
        lines_covered=lines_covered,
        lines_valid=lines_valid,
        line_rate=line_rate,
        branches_covered=branches_covered,
        branches_valid=branches_valid,
        branch_rate=branch_rate,
        files=tuple(file_summaries),
    )
