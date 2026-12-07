"""Safe, bounded test & coverage output converters (JUnit XML, Cobertura XML, LCOV, coverage.py JSON, Vitest, Cargo)."""

from __future__ import annotations

import json
import os
import re
import stat
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import (
    ConverterError,
    CoverageReport,
    FailureKind,
    FileCoverageEntry,
    TestCaseFailure,
    format_line_ranges,
)

MAX_ARTIFACT_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap
_MAX_FAILURE_MESSAGE_CHARS = 300
_MAX_FAILURE_DETAIL_CHARS = 1200

# Reject any <!ENTITY ...> declaration or internal DTD subset <!DOCTYPE ... [ ... ]> (XXE / Billion Laughs).
# Benign external DTD headers like `<!DOCTYPE coverage SYSTEM "...">` (never fetched by ElementTree) remain compatible.
_FORBIDDEN_ENTITY_RE = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)
_FORBIDDEN_INTERNAL_DTD_RE = re.compile(r"<!\s*DOCTYPE\b[^>\[]*\[", re.IGNORECASE)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
)

_PYTEST_TB_LOC_RE = re.compile(r"(?m)^([^\s:]+\.(?:py|ts|tsx|js|jsx|rs)):(\d+):\s*(.*)$")
_STACK_LOC_RE = re.compile(r"\(?([^\s():]+\.(?:ts|tsx|js|jsx|mjs|cjs)):(\d+)(?::\d+)?\)?")
_COBERTURA_COND_COV_RE = re.compile(r"\((\d+)\s*/\s*(\d+)\)")

_CARGO_TEST_LINE_RE = re.compile(r"^test\s+(?P<name>\S+)\s+\.\.\.\s+(?P<status>ok|FAILED|ignored)(?:\s|$)")
_CARGO_RESULT_RE = re.compile(
    r"^test result:\s+(?:ok|FAILED)\.\s+(?P<passed>\d+)\s+passed;\s+(?P<failed>\d+)\s+failed;\s+"
    r"(?P<ignored>\d+)\s+ignored;"
)
_CARGO_RUNNING_RE = re.compile(r"^\s*Running\s+(?:unittests\s+)?(?P<src>\S+\.rs)\s+\(")
_CARGO_FAILURE_HDR_RE = re.compile(r"^----\s+(?P<name>\S+)\s+stdout\s+----\s*$")
_CARGO_PANIC_NEW_RE = re.compile(
    r"thread\s+'[^']*'\s+panicked\s+at\s+(?P<path>[^:\n]+\.rs):(?P<line>\d+)(?::\d+)?:\s*\n?(?P<msg>.*)"
)
_CARGO_PANIC_OLD_RE = re.compile(
    r"thread\s+'[^']*'\s+panicked\s+at\s+'(?P<msg>[^']+)',\s+(?P<path>[^:\n]+\.rs):(?P<line>\d+)"
)


@dataclass(frozen=True, slots=True)
class ConverterContext:
    suite_id: str
    tool: str
    root: Path
    suite_cwd: Path


@dataclass(frozen=True, slots=True)
class ParsedTests:
    tests_total: int
    tests_passed: int
    tests_failed: int
    tests_errors: int
    tests_skipped: int
    failures: list[TestCaseFailure]


@dataclass(frozen=True, slots=True)
class ParsedCoverage:
    lines_covered: int
    lines_valid: int
    branches_covered: int
    branches_valid: int
    files: list[FileCoverageEntry]


TestConverterFn = Callable[[str, str, ConverterContext], ParsedTests]
CoverageConverterFn = Callable[[str, ConverterContext], ParsedCoverage]


def redact_secrets(text: str) -> str:
    redacted = text
    for pattern, repl in _SECRET_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return redacted


def _truncate_detail(text: str) -> str:
    cleaned = redact_secrets(text.strip())
    if not cleaned:
        return ""
    if len(cleaned) <= _MAX_FAILURE_DETAIL_CHARS:
        return cleaned
    head = cleaned[:400].rstrip()
    tail = cleaned[-(_MAX_FAILURE_DETAIL_CHARS - 420) :].lstrip()
    return f"{head}\n... [truncated] ...\n{tail}"


def _truncate_message(text: str, fallback: str) -> str:
    first = " ".join(redact_secrets(text).replace("\r", "\n").splitlines()[:1]).strip()
    if not first:
        first = fallback
    if len(first) > _MAX_FAILURE_MESSAGE_CHARS:
        return first[: _MAX_FAILURE_MESSAGE_CHARS - 3] + "..."
    return first


def read_safe_artifact_text(path: Path, *, allowed_root: Path | None = None) -> str:
    """Read an XML/JSON/LCOV file safely with size cap and symlink-escape protection."""
    if allowed_root is not None:
        root_resolved = allowed_root.resolve()
        try:
            # Verify every existing component does not escape allowed_root via symlink.
            resolved = path.resolve()
        except OSError as exc:
            raise ConverterError(f"Failed to resolve artifact path {path}: {exc}") from exc
        if not resolved.is_relative_to(root_resolved):
            raise ConverterError(f"Artifact path escapes repository root: {path}")
        if path.is_symlink():
            raise ConverterError(f"Refusing symlink artifact file: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ConverterError(f"Failed to open artifact file {path}: {exc}") from exc

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConverterError(f"Artifact path is not a regular file: {path}")
        if st.st_size > MAX_ARTIFACT_BYTES:
            raise ConverterError(f"Artifact file {path} exceeds {MAX_ARTIFACT_BYTES} byte limit ({st.st_size} bytes)")
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            raw_bytes = fh.read(MAX_ARTIFACT_BYTES + 1)
    finally:
        if fd_owned:
            os.close(fd)

    if len(raw_bytes) > MAX_ARTIFACT_BYTES:
        raise ConverterError(f"Artifact file {path} exceeds {MAX_ARTIFACT_BYTES} byte limit")
    return raw_bytes.decode("utf-8", errors="replace")


def normalize_repo_path(
    raw_path: str,
    *,
    root: Path,
    suite_cwd: Path,
    extra_source_dirs: Sequence[Path] = (),
) -> str:
    """Normalize a tool-reported file path to a clean POSIX path relative to `root` when inside `root`."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        return ""

    # Handle container `/workspace/...` paths produced by isolated Docker local-ci runs.
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]

    root_resolved = root.resolve()
    cwd_resolved = suite_cwd.resolve()
    p = Path(cleaned)

    if p.is_absolute():
        try:
            resolved = p.resolve()
            if resolved.is_relative_to(root_resolved):
                return resolved.relative_to(root_resolved).as_posix()
        except OSError:
            pass
        # Host re-mapping when XML came from another machine/container absolute path (e.g. /app/src/foo.py).
        parts = p.parts
        for idx in range(1, len(parts)):
            sub = Path(*parts[idx:])
            cand = (root_resolved / sub).resolve()
            if cand.is_file() and cand.is_relative_to(root_resolved):
                return cand.relative_to(root_resolved).as_posix()
        return cleaned

    if ".." in p.parts:
        try:
            resolved = (cwd_resolved / p).resolve()
            if resolved.is_relative_to(root_resolved):
                return resolved.relative_to(root_resolved).as_posix()
        except OSError:
            pass
        return ""

    search_bases = [cwd_resolved, *extra_source_dirs, root_resolved, root_resolved / "src"]
    for base in search_bases:
        try:
            cand = (base / p).resolve()
            if cand.exists() and cand.is_relative_to(root_resolved):
                rel = cand.relative_to(root_resolved).as_posix()
                return rel or "."
        except OSError:
            continue

    # Lexical fallback inside suite_cwd when source file is absent locally (e.g. partial checkout / container XML).
    try:
        cand_lex = (cwd_resolved / p).resolve()
        if cand_lex.is_relative_to(root_resolved):
            return cand_lex.relative_to(root_resolved).as_posix()
    except OSError:
        pass
    return cleaned.lstrip("/")


_ANSI_RAW_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_ILLEGAL_XML10_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _parse_xml_safe(raw_xml: str, label: str) -> ET.Element:
    if not raw_xml.strip():
        raise ConverterError(f"{label} received empty XML input")
    if len(raw_xml.encode("utf-8", errors="replace")) > MAX_ARTIFACT_BYTES:
        raise ConverterError(f"{label} XML exceeds {MAX_ARTIFACT_BYTES} byte limit")
    if _FORBIDDEN_ENTITY_RE.search(raw_xml) or _FORBIDDEN_INTERNAL_DTD_RE.search(raw_xml):
        raise ConverterError(f"{label} rejected XML containing ENTITY or internal DOCTYPE declarations")
    # Strip ANSI sequences and remaining raw C0 control bytes that violate XML 1.0 well-formedness.
    sanitized_xml = _ILLEGAL_XML10_CTRL_RE.sub("", _ANSI_RAW_RE.sub("", raw_xml))
    try:
        return ET.fromstring(sanitized_xml)
    except ET.ParseError as exc:
        raise ConverterError(f"{label} malformed XML: {exc}") from exc


def _safe_nonneg_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        return 0


def _safe_duration_ms(raw_seconds: Any) -> int:
    if raw_seconds is None or isinstance(raw_seconds, bool):
        return 0
    try:
        sec = float(str(raw_seconds).strip())
    except ValueError:
        return 0
    if sec < 0.0:
        return 0
    return int(round(sec * 1000.0))


def _strip_xml_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


# ---------------------------------------------------------------------------
# 1. Test Converter: junit-xml (pytest --junitxml, nextest, vitest junit)
# ---------------------------------------------------------------------------


def _infer_pytest_path_from_classname(classname: str, ctx: ConverterContext) -> str:
    if not classname:
        return ""
    parts = classname.split(".")
    # Try progressively shorter prefixes because trailing segments may be TestClass names.
    for end in range(len(parts), 0, -1):
        rel_py = "/".join(parts[:end]) + ".py"
        for base in (ctx.suite_cwd, ctx.root):
            cand = base / rel_py
            if cand.is_file():
                return normalize_repo_path(rel_py, root=ctx.root, suite_cwd=ctx.suite_cwd)
    return ""


def _extract_pytest_failure_summary(attr_message: str, body_text: str, fallback: str) -> str:
    # Prefer pytest `E   AssertionError: ...` lines when attr_message is generic.
    if attr_message.strip() and attr_message.strip() not in {"collection failure", "test failure"}:
        return _truncate_message(attr_message, fallback)
    for line in body_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("E   "):
            return _truncate_message(stripped[4:].strip(), fallback)
    if attr_message.strip():
        return _truncate_message(attr_message, fallback)
    non_empty = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
    if non_empty:
        return _truncate_message(non_empty[-1], fallback)
    return fallback


def convert_junit_xml(raw_output: str, _stderr: str, ctx: ConverterContext) -> ParsedTests:
    root_el = _parse_xml_safe(raw_output, "junit-xml")
    root_tag = _strip_xml_ns(root_el.tag)
    if root_tag == "testsuites":
        suites = [el for el in root_el if _strip_xml_ns(el.tag) == "testsuite"]
    elif root_tag == "testsuite":
        suites = [root_el]
    else:
        raise ConverterError(f"junit-xml expected <testsuites> or <testsuite> root, got <{root_tag}>")

    total = 0
    passed = 0
    failed = 0
    errors = 0
    skipped = 0
    failures: list[TestCaseFailure] = []

    for ts in suites:
        testcases = [el for el in ts.iter() if _strip_xml_ns(el.tag) == "testcase"]
        # Prevent double-counting nested <testsuite> inside <testsuites> by iterating direct children when nested.
        if any(_strip_xml_ns(ch.tag) == "testsuite" for ch in ts):
            testcases = [ch for ch in ts if _strip_xml_ns(ch.tag) == "testcase"]

        for tc in testcases:
            total += 1
            name = tc.attrib.get("name", "").strip() or "<unnamed>"
            classname = tc.attrib.get("classname", "").strip()
            file_attr = tc.attrib.get("file", "").strip()
            line_attr = _safe_nonneg_int(tc.attrib.get("line"))
            line_num: int | None = line_attr if line_attr > 0 else None
            dur_ms = _safe_duration_ms(tc.attrib.get("time"))

            err_el = next((c for c in tc if _strip_xml_ns(c.tag) == "error"), None)
            fail_el = next((c for c in tc if _strip_xml_ns(c.tag) == "failure"), None)
            skip_el = next((c for c in tc if _strip_xml_ns(c.tag) == "skipped"), None)

            problem_el = err_el if err_el is not None else fail_el
            if problem_el is None:
                if skip_el is not None:
                    skipped += 1
                else:
                    passed += 1
                continue

            kind: FailureKind = "error" if err_el is not None else "failed"
            if kind == "error":
                errors += 1
            else:
                failed += 1

            body_text = (problem_el.text or "").strip()
            attr_msg = problem_el.attrib.get("message", "")

            # Resolve file & line from attribute, traceback footer, or classname.
            norm_path = normalize_repo_path(file_attr, root=ctx.root, suite_cwd=ctx.suite_cwd) if file_attr else ""
            tb_matches = list(_PYTEST_TB_LOC_RE.finditer(body_text))
            if tb_matches:
                last_m = tb_matches[-1]
                tb_path = normalize_repo_path(last_m.group(1), root=ctx.root, suite_cwd=ctx.suite_cwd)
                tb_line = _safe_nonneg_int(last_m.group(2))
                if not norm_path and tb_path:
                    norm_path = tb_path
                if line_num is None and tb_line > 0 and (not norm_path or tb_path == norm_path):
                    line_num = tb_line

            if not norm_path and classname:
                norm_path = _infer_pytest_path_from_classname(classname, ctx)

            if norm_path:
                # Reconstruct pytest nodeid (preserve TestClass suffix if present in classname).
                mod_guess = norm_path[:-3].replace("/", ".") if norm_path.endswith(".py") else ""
                cls_tail = ""
                if mod_guess and classname.startswith(mod_guess + "."):
                    cls_tail = classname[len(mod_guess) + 1 :].replace(".", "::")
                nodeid = f"{norm_path}::{cls_tail}::{name}" if cls_tail else f"{norm_path}::{name}"
            elif classname:
                nodeid = f"{classname}::{name}"
            else:
                nodeid = name

            msg = _extract_pytest_failure_summary(attr_msg, body_text, fallback=kind)
            failures.append(
                TestCaseFailure(
                    suite_id=ctx.suite_id,
                    tool=ctx.tool,
                    kind=kind,
                    nodeid=nodeid,
                    name=name,
                    classname=classname,
                    path=norm_path,
                    line=line_num,
                    duration_ms=dur_ms,
                    message=msg,
                    detail=_truncate_detail(body_text),
                )
            )

    return ParsedTests(
        tests_total=total,
        tests_passed=passed,
        tests_failed=failed,
        tests_errors=errors,
        tests_skipped=skipped,
        failures=failures,
    )


# ---------------------------------------------------------------------------
# 2. Test Converter: vitest-json (Vitest / Jest --reporter=json)
# ---------------------------------------------------------------------------


def convert_vitest_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> ParsedTests:
    if not raw_output.strip():
        raise ConverterError("vitest-json received empty output (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ConverterError(f"vitest-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("testResults"), list):
        raise ConverterError("vitest-json expected JSON object containing 'testResults' array")

    total = 0
    passed = 0
    failed = 0
    errors = 0
    skipped = 0
    failures: list[TestCaseFailure] = []

    for suite in data["testResults"]:
        if not isinstance(suite, dict):
            continue
        raw_file = suite.get("name")
        norm_path = (
            normalize_repo_path(raw_file, root=ctx.root, suite_cwd=ctx.suite_cwd) if isinstance(raw_file, str) else ""
        )
        assertions = suite.get("assertionResults")
        if not isinstance(assertions, list):
            assertions = []

        if not assertions and suite.get("status") == "failed":
            # Suite-level syntax / transform / import error
            total += 1
            errors += 1
            suite_msg = str(suite.get("message") or "Suite failed to load")
            line_num: int | None = None
            m_loc = _STACK_LOC_RE.search(suite_msg)
            if m_loc:
                line_num = _safe_nonneg_int(m_loc.group(2)) or None
            failures.append(
                TestCaseFailure(
                    suite_id=ctx.suite_id,
                    tool=ctx.tool,
                    kind="error",
                    nodeid=norm_path or "<suite>",
                    name="<suite>",
                    classname="",
                    path=norm_path,
                    line=line_num,
                    duration_ms=0,
                    message=_truncate_message(suite_msg, "Suite failed to load"),
                    detail=_truncate_detail(suite_msg),
                )
            )
            continue

        for case in assertions:
            if not isinstance(case, dict):
                continue
            total += 1
            st = str(case.get("status") or "")
            title = str(case.get("fullName") or case.get("title") or "<unnamed>").strip()
            dur_raw = case.get("duration")
            dur_ms = (
                int(round(float(dur_raw)))
                if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) and dur_raw >= 0
                else 0
            )

            if st == "passed":
                passed += 1
                continue
            if st in {"skipped", "pending", "todo", "disabled"}:
                skipped += 1
                continue

            failed += 1
            loc = case.get("location")
            line_num = _safe_nonneg_int(loc.get("line")) or None if isinstance(loc, dict) else None
            msgs_raw = case.get("failureMessages")
            full_text = (
                "\n".join(str(x) for x in msgs_raw if x is not None)
                if isinstance(msgs_raw, list)
                else str(case.get("message") or "")
            )
            if line_num is None and full_text:
                m_loc = _STACK_LOC_RE.search(full_text)
                if m_loc:
                    line_num = _safe_nonneg_int(m_loc.group(2)) or None

            nodeid = f"{norm_path}::{title}" if norm_path else title
            failures.append(
                TestCaseFailure(
                    suite_id=ctx.suite_id,
                    tool=ctx.tool,
                    kind="failed",
                    nodeid=nodeid,
                    name=title,
                    classname="",
                    path=norm_path,
                    line=line_num,
                    duration_ms=dur_ms,
                    message=_truncate_message(full_text, "Test assertion failed"),
                    detail=_truncate_detail(full_text),
                )
            )

    return ParsedTests(
        tests_total=total,
        tests_passed=passed,
        tests_failed=failed,
        tests_errors=errors,
        tests_skipped=skipped,
        failures=failures,
    )


# ---------------------------------------------------------------------------
# 3. Test Converter: cargo-test-text (cargo test libtest stdout/stderr)
# ---------------------------------------------------------------------------


def convert_cargo_test_text(raw_output: str, stderr_output: str, ctx: ConverterContext) -> ParsedTests:
    combined_out = raw_output or ""
    combined_all = f"{stderr_output}\n{combined_out}"

    # Extract per-test stdout blocks from `failures:` sections first.
    failure_blocks: dict[str, str] = {}
    current_fail_name: str | None = None
    buf: list[str] = []
    for line in combined_out.splitlines():
        m_hdr = _CARGO_FAILURE_HDR_RE.match(line.strip())
        if m_hdr:
            if current_fail_name is not None:
                failure_blocks[current_fail_name] = "\n".join(buf).strip()
            current_fail_name = m_hdr.group("name")
            buf = []
            continue
        if current_fail_name is not None:
            if line.strip() == "failures:":
                failure_blocks[current_fail_name] = "\n".join(buf).strip()
                current_fail_name = None
                buf = []
            else:
                buf.append(line)
    if current_fail_name is not None:
        failure_blocks[current_fail_name] = "\n".join(buf).strip()

    passed = 0
    failed = 0
    skipped = 0
    saw_result_line = False
    current_bin_src = ""
    failed_cases: list[tuple[str, str]] = []

    for line in combined_all.splitlines():
        m_run = _CARGO_RUNNING_RE.match(line)
        if m_run:
            current_bin_src = normalize_repo_path(m_run.group("src"), root=ctx.root, suite_cwd=ctx.suite_cwd)
            continue
        m_case = _CARGO_TEST_LINE_RE.match(line.strip())
        if m_case:
            st = m_case.group("status")
            tname = m_case.group("name")
            if st == "FAILED":
                failed_cases.append((tname, current_bin_src))
            continue
        m_res = _CARGO_RESULT_RE.match(line.strip())
        if m_res:
            saw_result_line = True
            passed += int(m_res.group("passed"))
            failed += int(m_res.group("failed"))
            skipped += int(m_res.group("ignored"))

    if not saw_result_line and not failed_cases:
        if not combined_out.strip() and not stderr_output.strip():
            raise ConverterError("cargo-test-text received empty output")
        raise ConverterError("cargo-test-text found no `test result:` summary (compilation may have failed)")

    failures: list[TestCaseFailure] = []
    seen_failed: set[tuple[str, str]] = set()
    for tname, fallback_src in failed_cases:
        key = (tname, fallback_src)
        if key in seen_failed:
            continue
        seen_failed.add(key)
        block = failure_blocks.get(tname, "")
        path = fallback_src
        line_num: int | None = None
        msg = "Rust test panicked"

        m_new = _CARGO_PANIC_NEW_RE.search(block)
        m_old = _CARGO_PANIC_OLD_RE.search(block) if m_new is None else None
        if m_new is not None:
            cand_p = normalize_repo_path(m_new.group("path"), root=ctx.root, suite_cwd=ctx.suite_cwd)
            if cand_p:
                path = cand_p
            line_num = _safe_nonneg_int(m_new.group("line")) or None
            panic_msg = m_new.group("msg").strip()
            msg = _truncate_message(panic_msg, "Rust test panicked")
        elif m_old is not None:
            cand_p = normalize_repo_path(m_old.group("path"), root=ctx.root, suite_cwd=ctx.suite_cwd)
            if cand_p:
                path = cand_p
            line_num = _safe_nonneg_int(m_old.group("line")) or None
            msg = _truncate_message(m_old.group("msg"), "Rust test panicked")
        elif block:
            msg = _truncate_message(block, "Rust test failed")

        nodeid = f"{path}::{tname}" if path else tname
        failures.append(
            TestCaseFailure(
                suite_id=ctx.suite_id,
                tool=ctx.tool,
                kind="failed",
                nodeid=nodeid,
                name=tname,
                classname="",
                path=path,
                line=line_num,
                duration_ms=0,
                message=msg,
                detail=_truncate_detail(block),
            )
        )

    total = passed + failed + skipped
    return ParsedTests(
        tests_total=total,
        tests_passed=passed,
        tests_failed=failed,
        tests_errors=0,
        tests_skipped=skipped,
        failures=failures,
    )


# ---------------------------------------------------------------------------
# 4. Coverage Converter: cobertura-xml (coverage.py, pytest-cov, vitest, tarpaulin)
# ---------------------------------------------------------------------------


def _build_file_entries(
    file_line_hits: dict[str, dict[int, int]],
    file_branches: dict[str, tuple[int, int]],
) -> tuple[list[FileCoverageEntry], int, int, int, int]:
    entries: list[FileCoverageEntry] = []
    agg_lines_cov = 0
    agg_lines_val = 0
    agg_br_cov = 0
    agg_br_val = 0

    for fpath in sorted(file_line_hits.keys()):
        hits_map = file_line_hits[fpath]
        valid = len(hits_map)
        covered_list = tuple(sorted(ln for ln, h in hits_map.items() if h > 0))
        missing_list = tuple(sorted(ln for ln, h in hits_map.items() if h == 0))
        covered = len(covered_list)
        line_rate = round((covered / valid) * 100.0, 2) if valid > 0 else 100.0

        br_cov, br_val = file_branches.get(fpath, (0, 0))
        br_rate = round((br_cov / br_val) * 100.0, 2) if br_val > 0 else None

        agg_lines_cov += covered
        agg_lines_val += valid
        agg_br_cov += br_cov
        agg_br_val += br_val

        entries.append(
            FileCoverageEntry(
                path=fpath,
                lines_covered=covered,
                lines_valid=valid,
                line_rate=line_rate,
                branches_covered=br_cov,
                branches_valid=br_val,
                branch_rate=br_rate,
                covered_lines=covered_list,
                missing_lines=missing_list,
                missing_ranges=format_line_ranges(missing_list),
            )
        )

    return entries, agg_lines_cov, agg_lines_val, agg_br_cov, agg_br_val


def convert_cobertura_xml(raw_output: str, ctx: ConverterContext) -> ParsedCoverage:
    root_el = _parse_xml_safe(raw_output, "cobertura-xml")
    if _strip_xml_ns(root_el.tag) != "coverage":
        raise ConverterError(f"cobertura-xml expected <coverage> root element, got <{root_el.tag}>")

    source_dirs: list[Path] = []
    for src_el in root_el.findall("./sources/source"):
        txt = (src_el.text or "").strip()
        if txt and "\x00" not in txt:
            p = Path(txt)
            if p.is_dir():
                source_dirs.append(p.resolve())

    file_line_hits: dict[str, dict[int, int]] = {}
    file_branch_map: dict[str, dict[int, tuple[int, int]]] = {}

    for cls_el in root_el.findall(".//class"):
        fname = cls_el.attrib.get("filename", "")
        norm_path = normalize_repo_path(
            fname,
            root=ctx.root,
            suite_cwd=ctx.suite_cwd,
            extra_source_dirs=source_dirs,
        )
        if not norm_path:
            continue
        hits_map = file_line_hits.setdefault(norm_path, {})
        br_line_map = file_branch_map.setdefault(norm_path, {})

        for line_el in cls_el.findall("./lines/line"):
            num = _safe_nonneg_int(line_el.attrib.get("number"))
            if num <= 0:
                continue
            hits = _safe_nonneg_int(line_el.attrib.get("hits"))
            hits_map[num] = max(hits_map.get(num, 0), hits)

            if line_el.attrib.get("branch", "").lower() == "true":
                cond = line_el.attrib.get("condition-coverage", "")
                m_cond = _COBERTURA_COND_COV_RE.search(cond)
                if m_cond:
                    c_cov = int(m_cond.group(1))
                    c_val = int(m_cond.group(2))
                    prev_cov, prev_val = br_line_map.get(num, (0, 0))
                    br_line_map[num] = (max(prev_cov, c_cov), max(prev_val, c_val))

    file_branches: dict[str, tuple[int, int]] = {
        fpath: (sum(v[0] for v in lmap.values()), sum(v[1] for v in lmap.values()))
        for fpath, lmap in file_branch_map.items()
    }
    entries, agg_cov, agg_val, agg_br_cov, agg_br_val = _build_file_entries(file_line_hits, file_branches)

    hdr_cov = _safe_nonneg_int(root_el.attrib.get("lines-covered"))
    hdr_val = _safe_nonneg_int(root_el.attrib.get("lines-valid"))
    hdr_br_cov = _safe_nonneg_int(root_el.attrib.get("branches-covered"))
    hdr_br_val = _safe_nonneg_int(root_el.attrib.get("branches-valid"))

    lines_valid = agg_val if agg_val > 0 else hdr_val
    lines_covered = agg_cov if agg_val > 0 else min(hdr_cov, lines_valid)
    branches_valid = agg_br_val if agg_br_val > 0 else hdr_br_val
    branches_covered = agg_br_cov if agg_br_val > 0 else min(hdr_br_cov, branches_valid)

    return ParsedCoverage(
        lines_covered=lines_covered,
        lines_valid=lines_valid,
        branches_covered=branches_covered,
        branches_valid=branches_valid,
        files=entries,
    )


# ---------------------------------------------------------------------------
# 5. Coverage Converter: lcov (cargo-llvm-cov, c8/vitest, coverage lcov)
# ---------------------------------------------------------------------------


def convert_lcov(raw_output: str, ctx: ConverterContext) -> ParsedCoverage:
    if not raw_output.strip():
        raise ConverterError("lcov received empty input")

    file_line_hits: dict[str, dict[int, int]] = {}
    file_brda: dict[str, dict[tuple[int, str, str], int]] = {}
    file_br_fallback: dict[str, tuple[int, int]] = {}

    current_file = ""
    saw_record = False
    rec_brf = 0
    rec_brh = 0

    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "end_of_record":
            if current_file and current_file not in file_brda and rec_brf > 0:
                prev_cov, prev_val = file_br_fallback.get(current_file, (0, 0))
                file_br_fallback[current_file] = (max(prev_cov, rec_brh), max(prev_val, rec_brf))
            current_file = ""
            rec_brf = 0
            rec_brh = 0
            saw_record = True
            continue
        if line.startswith("SF:"):
            saw_record = True
            current_file = normalize_repo_path(line[3:], root=ctx.root, suite_cwd=ctx.suite_cwd)
            if current_file:
                file_line_hits.setdefault(current_file, {})
            rec_brf = 0
            rec_brh = 0
            continue
        if not current_file:
            continue
        if line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                ln = _safe_nonneg_int(parts[0])
                hits = _safe_nonneg_int(parts[1])
                if ln > 0:
                    hmap = file_line_hits.setdefault(current_file, {})
                    hmap[ln] = max(hmap.get(ln, 0), hits)
        elif line.startswith("BRDA:"):
            parts = line[5:].split(",")
            if len(parts) >= 4:
                ln = _safe_nonneg_int(parts[0])
                taken_raw = parts[3].strip()
                taken = 0 if taken_raw == "-" else _safe_nonneg_int(taken_raw)
                if ln > 0:
                    bmap = file_brda.setdefault(current_file, {})
                    bkey = (ln, parts[1].strip(), parts[2].strip())
                    bmap[bkey] = max(bmap.get(bkey, 0), taken)
        elif line.startswith("BRF:"):
            rec_brf = _safe_nonneg_int(line[4:])
        elif line.startswith("BRH:"):
            rec_brh = _safe_nonneg_int(line[4:])

    if not saw_record:
        raise ConverterError("lcov input contains no SF:/end_of_record blocks")

    file_branches: dict[str, tuple[int, int]] = {}
    for fpath in file_line_hits:
        if fpath in file_brda:
            bmap = file_brda[fpath]
            file_branches[fpath] = (sum(1 for t in bmap.values() if t > 0), len(bmap))
        elif fpath in file_br_fallback:
            file_branches[fpath] = file_br_fallback[fpath]

    entries, agg_cov, agg_val, agg_br_cov, agg_br_val = _build_file_entries(file_line_hits, file_branches)
    return ParsedCoverage(
        lines_covered=agg_cov,
        lines_valid=agg_val,
        branches_covered=agg_br_cov,
        branches_valid=agg_br_val,
        files=entries,
    )


# ---------------------------------------------------------------------------
# 6. Coverage Converter: coverage-py-json (`coverage json`)
# ---------------------------------------------------------------------------


def convert_coverage_py_json(raw_output: str, ctx: ConverterContext) -> ParsedCoverage:
    if not raw_output.strip():
        raise ConverterError("coverage-py-json received empty input")
    try:
        data = json.loads(raw_output)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ConverterError(f"coverage-py-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ConverterError("coverage-py-json expected JSON object with 'files' mapping")

    file_line_hits: dict[str, dict[int, int]] = {}
    file_branches: dict[str, tuple[int, int]] = {}

    for raw_file, info in data["files"].items():
        if not isinstance(raw_file, str) or not isinstance(info, dict):
            continue
        norm_path = normalize_repo_path(raw_file, root=ctx.root, suite_cwd=ctx.suite_cwd)
        if not norm_path:
            continue
        hmap = file_line_hits.setdefault(norm_path, {})
        for ln in info.get("executed_lines", []) if isinstance(info.get("executed_lines"), list) else []:
            num = _safe_nonneg_int(ln)
            if num > 0:
                hmap[num] = max(hmap.get(num, 0), 1)
        for ln in info.get("missing_lines", []) if isinstance(info.get("missing_lines"), list) else []:
            num = _safe_nonneg_int(ln)
            if num > 0:
                hmap.setdefault(num, 0)
        summary = info.get("summary")
        if isinstance(summary, dict):
            br_cov = _safe_nonneg_int(summary.get("covered_branches"))
            br_val = _safe_nonneg_int(summary.get("num_branches"))
            if br_val > 0:
                prev_c, prev_v = file_branches.get(norm_path, (0, 0))
                file_branches[norm_path] = (max(prev_c, br_cov), max(prev_v, br_val))

    entries, agg_cov, agg_val, agg_br_cov, agg_br_val = _build_file_entries(file_line_hits, file_branches)
    return ParsedCoverage(
        lines_covered=agg_cov,
        lines_valid=agg_val,
        branches_covered=agg_br_cov,
        branches_valid=agg_br_val,
        files=entries,
    )


def detect_coverage_converter(path: Path | None, raw_text: str) -> str:
    """Auto-detect coverage converter (`cobertura-xml` / `lcov` / `coverage-py-json`) from suffix or content."""
    if path is not None:
        suf = path.suffix.lower()
        if suf == ".xml":
            return "cobertura-xml"
        if suf in {".info", ".lcov"}:
            return "lcov"
        if suf == ".json":
            return "coverage-py-json"
    head = raw_text.lstrip()[:256]
    if head.startswith("<"):
        return "cobertura-xml"
    if head.startswith("{"):
        return "coverage-py-json"
    if head.startswith(("TN:", "SF:")):
        return "lcov"
    raise ConverterError("Unable to auto-detect coverage format; expected Cobertura XML, LCOV, or coverage.py JSON")


def merge_parsed_coverages(items: Sequence[ParsedCoverage]) -> CoverageReport | None:
    """Merge one or more ParsedCoverage results into a unified CoverageReport."""
    if not items:
        return None

    merged_hits: dict[str, dict[int, int]] = {}
    merged_branches: dict[str, tuple[int, int]] = {}

    for cov in items:
        for entry in cov.files:
            hmap = merged_hits.setdefault(entry.path, {})
            for ln in entry.covered_lines:
                hmap[ln] = 1
            for ln in entry.missing_lines:
                hmap.setdefault(ln, 0)
            if entry.branches_valid > 0:
                prev_c, prev_v = merged_branches.get(entry.path, (0, 0))
                merged_branches[entry.path] = (max(prev_c, entry.branches_covered), max(prev_v, entry.branches_valid))

    if merged_hits:
        entries, lines_cov, lines_val, br_cov, br_val = _build_file_entries(merged_hits, merged_branches)
    else:
        entries = []
        lines_cov = sum(c.lines_covered for c in items)
        lines_val = sum(c.lines_valid for c in items)
        br_cov = sum(c.branches_covered for c in items)
        br_val = sum(c.branches_valid for c in items)

    line_rate = round((lines_cov / lines_val) * 100.0, 2) if lines_val > 0 else 100.0
    branch_rate = round((br_cov / br_val) * 100.0, 2) if br_val > 0 else None
    uncovered = sum(1 for e in entries if e.missing_lines)

    return CoverageReport(
        lines_covered=lines_cov,
        lines_valid=lines_val,
        line_rate=line_rate,
        branches_covered=br_cov,
        branches_valid=br_val,
        branch_rate=branch_rate,
        files_total=len(entries),
        files_uncovered=uncovered,
        files_shown=len(entries),
        files_truncated=0,
        files=tuple(entries),
    )


TEST_CONVERTERS: dict[str, TestConverterFn] = {
    "junit-xml": convert_junit_xml,
    "vitest-json": convert_vitest_json,
    "cargo-test-text": convert_cargo_test_text,
}

COVERAGE_CONVERTERS: dict[str, CoverageConverterFn] = {
    "cobertura-xml": convert_cobertura_xml,
    "lcov": convert_lcov,
    "coverage-py-json": convert_coverage_py_json,
}


def convert_test_output(name: str, raw_output: str, stderr_output: str, ctx: ConverterContext) -> ParsedTests:
    fn = TEST_CONVERTERS.get(name)
    if fn is None:
        raise ConverterError(f"Unknown test converter: {name!r}")
    return fn(raw_output, stderr_output, ctx)


def convert_coverage_output(name: str, raw_output: str, ctx: ConverterContext) -> ParsedCoverage:
    fn = COVERAGE_CONVERTERS.get(name)
    if fn is None:
        raise ConverterError(f"Unknown coverage converter: {name!r}")
    return fn(raw_output, ctx)
