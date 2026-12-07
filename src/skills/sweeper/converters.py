"""Built-in output converters normalizing external tool output into Unified Finding objects."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .models import ConverterError, Finding, Severity

_MAX_SOURCE_FILE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ConverterContext:
    check_id: str
    tool: str
    root: Path
    check_cwd: Path
    default_severity: Severity | None = None


ConverterFn = Callable[[str, str, ConverterContext], list[Finding]]

_RUFF_FMT_CONCISE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+):\s+unformatted:\s*(?P<msg>\S.*)$")
_RUFF_FMT_WOULD_RE = re.compile(r"^Would reformat:\s+(?P<path>\S.*)$")
_RUFF_FMT_DIFF_PATH_RE = re.compile(r"^\+\+\+\s+(?:b/)?(?P<path>[^\t]+?)(?:\t.*)?$")
_RUFF_FMT_DIFF_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(?P<line>\d+)(?:,\d+)?\s+@@")
_VULTURE_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>\S.*)$")
_VULTURE_CONF_RE = re.compile(r"\((?P<conf>\d+)%\s+confidence(?:,\s*\d+\s+lines?)?\)\s*$")
_VULTURE_SYM_RE = re.compile(r"'([^']+)'")
_CARGO_SUMMARY_RE = re.compile(
    r"^(?:\d+\s+warnings?\s+emitted|aborting due to \d+ previous errors?|could not compile\b)",
    re.IGNORECASE,
)

_VULTURE_RULE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("unused import", "unused-import"),
    ("unused function", "unused-function"),
    ("unused method", "unused-method"),
    ("unused class", "unused-class"),
    ("unused variable", "unused-variable"),
    ("unused attribute", "unused-attribute"),
    ("unused property", "unused-property"),
    ("unused parameter", "unused-parameter"),
    ("unreachable code", "unreachable-code"),
)

_SKYLOS_CATEGORY_KEYS: tuple[tuple[str, str], ...] = (
    ("unused_functions", "unused-function"),
    ("unused_methods", "unused-method"),
    ("unused_classes", "unused-class"),
    ("unused_imports", "unused-import"),
    ("unused_variables", "unused-variable"),
    ("unused_parameters", "unused-parameter"),
    ("unused_files", "unused-file"),
    ("dead_code", "dead-code"),
    ("findings", "dead-code"),
    ("danger", "danger"),
    ("quality", "quality"),
    ("unused", "dead-code"),
)

_SKYLOS_KNOWN_KEYS: frozenset[str] = frozenset(
    {k for k, _ in _SKYLOS_CATEGORY_KEYS}
    | {
        "total_unused",
        "whitelisted",
        "suppressed",
        "analysis_errors",
        "dead_code_evidence",
        "definitions",
        "summary",
        "analysis_summary",
        "files_analyzed",
    }
)

_KNIP_ARRAY_CATEGORIES: tuple[str, ...] = (
    "dependencies",
    "devDependencies",
    "optionalPeerDependencies",
    "unlisted",
    "binaries",
    "unresolved",
    "exports",
    "nsExports",
    "types",
    "nsTypes",
    "catalog",
    "catalogReferences",
    "namespaceMembers",
    "subpaths",
)


def normalize_finding_path(raw_path: str, *, root: Path, check_cwd: Path) -> str:
    """Normalize a tool-reported path/URI to a POSIX path relative to `root` when inside `root`."""
    cleaned = raw_path.strip()
    if not cleaned:
        return "."
    if cleaned.startswith("file://"):
        parsed = urlparse(cleaned)
        cleaned = unquote(parsed.path)
        if len(cleaned) >= 3 and cleaned[0] == "/" and cleaned[2] == ":":
            cleaned = cleaned[1:]
    else:
        cleaned = unquote(cleaned) if "%" in cleaned and "://" in cleaned else cleaned

    cleaned = cleaned.replace("\\", "/")
    p = Path(cleaned)
    root_resolved = root.resolve()
    cwd_resolved = check_cwd.resolve()

    resolved = p.resolve() if p.is_absolute() else (cwd_resolved / p).resolve()
    try:
        rel = resolved.relative_to(root_resolved).as_posix()
        return rel or "."
    except ValueError:
        return resolved.as_posix()


def _is_within_root(raw_path: str, *, root: Path, check_cwd: Path) -> bool:
    cleaned = raw_path.strip()
    if not cleaned:
        return True
    p = Path(cleaned.replace("\\", "/"))
    resolved = p.resolve() if p.is_absolute() else (check_cwd.resolve() / p).resolve()
    try:
        resolved.relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _opt_pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 1 else None


# ---------------------------------------------------------------------------
# 1. ruff-json
# ---------------------------------------------------------------------------


def convert_ruff_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("ruff-json received empty stdout (expected JSON array)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"ruff-json invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ConverterError(f"ruff-json expected JSON array, got {type(data).__name__}")

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            raise ConverterError("ruff-json item must be a JSON object")
        filename = item.get("filename")
        message = item.get("message")
        if not isinstance(filename, str) or not isinstance(message, str):
            raise ConverterError("ruff-json item missing string 'filename' or 'message'")
        code = item.get("code")
        rule = code if isinstance(code, str) and code else "syntax-error"
        severity: Severity = (
            "error"
            if (
                code is None
                or code == "invalid-syntax"
                or (isinstance(code, str) and (code.startswith("E9") or code in {"F821", "F822", "F823"}))
            )
            else "warning"
        )
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        end_loc = item.get("end_location") if isinstance(item.get("end_location"), dict) else {}
        extra: dict[str, Any] = {}
        if isinstance(item.get("url"), str):
            extra["url"] = item["url"]
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=severity,
                path=normalize_finding_path(filename, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message.strip(),
                line=_opt_pos_int(loc.get("row")),
                col=_opt_pos_int(loc.get("column")),
                end_line=_opt_pos_int(end_loc.get("row")),
                end_col=_opt_pos_int(end_loc.get("column")),
                fixable=item.get("fix") is not None,
                extra=extra,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 2. ruff-format
# ---------------------------------------------------------------------------


def convert_ruff_format(raw_output: str, stderr_output: str, ctx: ConverterContext) -> list[Finding]:
    combined = raw_output if raw_output.strip() else stderr_output
    if not combined.strip():
        return []

    by_path: dict[str, Finding] = {}
    pending_diff_path: str | None = None
    saw_diff_minus = False

    for line in combined.splitlines():
        stripped = line.strip()
        if not stripped:
            saw_diff_minus = False
            continue

        m_concise = _RUFF_FMT_CONCISE_RE.match(stripped)
        if m_concise:
            saw_diff_minus = False
            norm_path = normalize_finding_path(m_concise.group("path"), root=ctx.root, check_cwd=ctx.check_cwd)
            by_path.setdefault(
                norm_path,
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity="warning",
                    path=norm_path,
                    rule="format",
                    message=m_concise.group("msg").strip() or "File would be reformatted",
                    line=int(m_concise.group("line")),
                    col=int(m_concise.group("col")),
                    fixable=True,
                ),
            )
            continue

        m_would = _RUFF_FMT_WOULD_RE.match(stripped)
        if m_would:
            saw_diff_minus = False
            norm_path = normalize_finding_path(m_would.group("path").strip(), root=ctx.root, check_cwd=ctx.check_cwd)
            by_path.setdefault(
                norm_path,
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity="warning",
                    path=norm_path,
                    rule="format",
                    message="File would be reformatted",
                    line=1,
                    col=1,
                    fixable=True,
                ),
            )
            continue

        if line.startswith("--- "):
            saw_diff_minus = True
            pending_diff_path = None
            continue

        if saw_diff_minus:
            saw_diff_minus = False
            m_diff_path = _RUFF_FMT_DIFF_PATH_RE.match(line)
            if m_diff_path:
                pending_diff_path = m_diff_path.group("path").strip()
                continue

        if pending_diff_path is not None:
            m_hunk = _RUFF_FMT_DIFF_HUNK_RE.match(line)
            if m_hunk:
                norm_path = normalize_finding_path(pending_diff_path, root=ctx.root, check_cwd=ctx.check_cwd)
                by_path.setdefault(
                    norm_path,
                    Finding(
                        check_id=ctx.check_id,
                        tool=ctx.tool,
                        severity="warning",
                        path=norm_path,
                        rule="format",
                        message="File would be reformatted",
                        line=max(1, int(m_hunk.group("line"))),
                        col=1,
                        fixable=True,
                    ),
                )
                pending_diff_path = None

    return list(by_path.values())


# ---------------------------------------------------------------------------
# 3. gitlab-codequality (ty check --output-format gitlab, etc.)
# ---------------------------------------------------------------------------


def _map_gitlab_severity(raw: Any) -> Severity:
    val = str(raw).lower() if raw is not None else ""
    if val in {"blocker", "critical", "major"}:
        return "error"
    if val == "info":
        return "info"
    return "warning"


def convert_gitlab_codequality(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("gitlab-codequality received empty stdout (expected JSON array)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"gitlab-codequality invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ConverterError(f"gitlab-codequality expected JSON array, got {type(data).__name__}")

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            raise ConverterError("gitlab-codequality item must be a JSON object")
        location = item.get("location")
        if not isinstance(location, dict) or not isinstance(location.get("path"), str):
            raise ConverterError("gitlab-codequality item missing location.path")

        line: int | None = None
        col: int | None = None
        end_line: int | None = None
        end_col: int | None = None

        positions = location.get("positions")
        if isinstance(positions, dict):
            begin = positions.get("begin")
            end = positions.get("end")
            if isinstance(begin, dict):
                line = _opt_pos_int(begin.get("line"))
                col = _opt_pos_int(begin.get("column"))
            if isinstance(end, dict):
                end_line = _opt_pos_int(end.get("line"))
                end_col = _opt_pos_int(end.get("column"))
        if line is None:
            lines = location.get("lines")
            if isinstance(lines, dict):
                line = _opt_pos_int(lines.get("begin"))
                end_line = _opt_pos_int(lines.get("end"))

        check_name = item.get("check_name")
        rule = check_name if isinstance(check_name, str) and check_name else "codequality"
        desc = item.get("description")
        message = desc.strip() if isinstance(desc, str) and desc.strip() else rule
        extra: dict[str, Any] = {}
        if isinstance(item.get("severity"), str):
            extra["native_severity"] = item["severity"]

        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=_map_gitlab_severity(item.get("severity")),
                path=normalize_finding_path(location["path"], root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message,
                line=line,
                col=col,
                end_line=end_line,
                end_col=end_col,
                extra=extra,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 4. vulture-text
# ---------------------------------------------------------------------------


def convert_vulture_text(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        return []

    findings: list[Finding] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _VULTURE_LINE_RE.match(line)
        if not match:
            raise ConverterError(f"vulture-text unexpected output line: {line[:120]}")

        msg = match.group("msg").strip()
        msg_lower = msg.lower()
        rule = "dead-code"
        for prefix, mapped_rule in _VULTURE_RULE_PREFIXES:
            if msg_lower.startswith(prefix):
                rule = mapped_rule
                break

        extra: dict[str, Any] = {}
        conf_m = _VULTURE_CONF_RE.search(msg)
        if conf_m:
            extra["confidence"] = int(conf_m.group("conf"))
        sym_m = _VULTURE_SYM_RE.search(msg)
        if sym_m:
            extra["symbol"] = sym_m.group(1)

        col_raw = match.group("col")
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity="warning",
                path=normalize_finding_path(match.group("path"), root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=msg,
                line=int(match.group("line")),
                col=int(col_raw) if col_raw else None,
                extra=extra,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 5. skylos-json
# ---------------------------------------------------------------------------


def _map_generic_severity(raw: Any, default: Severity = "warning") -> Severity:
    val = str(raw).lower() if raw is not None else ""
    if val in {"critical", "high", "error", "blocker", "major"}:
        return "error"
    if val in {"low", "info", "note"}:
        return "info"
    if val in {"medium", "warning", "warn", "minor"}:
        return "warning"
    return default


def _parse_skylos_item(
    item: dict[str, Any],
    default_rule: str,
    ctx: ConverterContext,
    *,
    category_key: str = "",
) -> Finding | None:
    raw_path = item.get("file") or item.get("path") or item.get("filename")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    line = _opt_pos_int(item.get("line") or item.get("lineno") or item.get("start_line"))
    col = _opt_pos_int(item.get("col") or item.get("column"))
    item_type = item.get("type")
    rule_id = item.get("rule_id") or item.get("rule")
    if isinstance(rule_id, str) and rule_id:
        rule = rule_id
    elif isinstance(item_type, str) and item_type:
        lowered = item_type.lower()
        if category_key in {"danger", "quality"} or lowered.startswith("unused"):
            rule = lowered
        else:
            rule = f"unused-{lowered}"
    else:
        rule = default_rule

    name = item.get("name") or item.get("symbol") or item.get("simple_name")
    msg = item.get("message") or item.get("description")
    if isinstance(msg, str) and msg.strip():
        message = msg.strip()
    elif isinstance(name, str) and name:
        message = f"{rule} '{name}'"
    else:
        message = rule

    extra: dict[str, Any] = {}
    if isinstance(name, str) and name:
        extra["symbol"] = name
    conf = item.get("confidence")
    if isinstance(conf, int) and not isinstance(conf, bool):
        extra["confidence"] = conf

    return Finding(
        check_id=ctx.check_id,
        tool=ctx.tool,
        severity=_map_generic_severity(item.get("severity")),
        path=normalize_finding_path(raw_path, root=ctx.root, check_cwd=ctx.check_cwd),
        rule=rule,
        message=message,
        line=line,
        col=col,
        extra=extra,
    )


def convert_skylos_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("skylos-json received empty stdout (expected JSON)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"skylos-json invalid JSON: {exc}") from exc

    findings: list[Finding] = []
    if isinstance(data, list):
        for entry in data:
            if not isinstance(entry, dict):
                raise ConverterError("skylos-json list elements must be objects")
            parsed = _parse_skylos_item(entry, "dead-code", ctx)
            if parsed is not None:
                findings.append(parsed)
        return findings

    if not isinstance(data, dict):
        raise ConverterError(f"skylos-json expected JSON object or array, got {type(data).__name__}")
    if data and not (_SKYLOS_KNOWN_KEYS & set(data.keys())):
        raise ConverterError(f"skylos-json unrecognized JSON keys: {sorted(data.keys())[:6]}")

    for key, default_rule in _SKYLOS_CATEGORY_KEYS:
        entries = data.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                parsed = _parse_skylos_item(entry, default_rule, ctx, category_key=key)
                if parsed is not None:
                    findings.append(parsed)
            elif isinstance(entry, str) and entry.strip() and key == "unused_files":
                findings.append(
                    Finding(
                        check_id=ctx.check_id,
                        tool=ctx.tool,
                        severity="warning",
                        path=normalize_finding_path(entry, root=ctx.root, check_cwd=ctx.check_cwd),
                        rule="unused-file",
                        message="Unused file",
                        line=1,
                        col=1,
                    )
                )
    return findings


# ---------------------------------------------------------------------------
# 6. knip-json
# ---------------------------------------------------------------------------


def convert_knip_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("knip-json received empty stdout (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"knip-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or ("files" not in data and "issues" not in data):
        raise ConverterError("knip-json expected object containing 'files' or 'issues'")

    findings: list[Finding] = []
    seen_unused_files: set[str] = set()
    raw_files = data.get("files")
    if isinstance(raw_files, list):
        for fpath in raw_files:
            if isinstance(fpath, str) and fpath.strip():
                norm_f = normalize_finding_path(fpath, root=ctx.root, check_cwd=ctx.check_cwd)
                if norm_f not in seen_unused_files:
                    seen_unused_files.add(norm_f)
                    findings.append(
                        Finding(
                            check_id=ctx.check_id,
                            tool=ctx.tool,
                            severity="warning",
                            path=norm_f,
                            rule="files",
                            message="Unused file",
                            line=1,
                            col=1,
                        )
                    )

    raw_issues = data.get("issues")
    if isinstance(raw_issues, list):
        for issue in raw_issues:
            if not isinstance(issue, dict):
                continue
            issue_file = issue.get("file")
            norm_path = normalize_finding_path(
                issue_file if isinstance(issue_file, str) else ".",
                root=ctx.root,
                check_cwd=ctx.check_cwd,
            )

            # Knip v6 reports unused files under issues[*].files (list of {name} or bool)
            issue_files = issue.get("files")
            if issue_files is True or (isinstance(issue_files, list) and len(issue_files) > 0):
                if isinstance(issue_files, list):
                    file_targets = [
                        normalize_finding_path(
                            el["name"] if isinstance(el, dict) and isinstance(el.get("name"), str) else norm_path,
                            root=ctx.root,
                            check_cwd=ctx.check_cwd,
                        )
                        for el in issue_files
                    ]
                else:
                    file_targets = [norm_path]
                for target_f in file_targets:
                    if target_f not in seen_unused_files:
                        seen_unused_files.add(target_f)
                        findings.append(
                            Finding(
                                check_id=ctx.check_id,
                                tool=ctx.tool,
                                severity="warning",
                                path=target_f,
                                rule="files",
                                message="Unused file",
                                line=1,
                                col=1,
                            )
                        )

            for cat in _KNIP_ARRAY_CATEGORIES:
                entries = issue.get(cat)
                if not isinstance(entries, list):
                    continue
                sev: Severity = "error" if cat == "unresolved" else "warning"
                for sym in entries:
                    if isinstance(sym, str):
                        name = sym
                        line = None
                        col = None
                    elif isinstance(sym, dict):
                        name = str(sym.get("name") or sym.get("symbol") or "")
                        line = _opt_pos_int(sym.get("line"))
                        col = _opt_pos_int(sym.get("col"))
                    else:
                        continue
                    extra = {"symbol": name} if name else {}
                    findings.append(
                        Finding(
                            check_id=ctx.check_id,
                            tool=ctx.tool,
                            severity=sev,
                            path=norm_path,
                            rule=cat,
                            message=f"{cat}: {name}" if name else cat,
                            line=line,
                            col=col,
                            extra=extra,
                        )
                    )

            for member_cat in ("enumMembers", "classMembers"):
                members = issue.get(member_cat)
                if isinstance(members, list):
                    for sym in members:
                        if not isinstance(sym, dict):
                            continue
                        parent = str(sym.get("parentSymbol") or "")
                        name = str(sym.get("name") or sym.get("symbol") or "")
                        label = f"{parent}.{name}" if parent and name else (name or parent)
                        findings.append(
                            Finding(
                                check_id=ctx.check_id,
                                tool=ctx.tool,
                                severity="warning",
                                path=norm_path,
                                rule=member_cat,
                                message=f"{member_cat}: {label}" if label else member_cat,
                                line=_opt_pos_int(sym.get("line")),
                                col=_opt_pos_int(sym.get("col")),
                                extra={"symbol": label} if label else {},
                            )
                        )
                elif isinstance(members, dict):
                    for parent, sub_list in members.items():
                        if not isinstance(sub_list, list):
                            continue
                        for sym in sub_list:
                            if not isinstance(sym, dict):
                                continue
                            name = str(sym.get("name") or sym.get("symbol") or "")
                            label = f"{parent}.{name}" if name else str(parent)
                            findings.append(
                                Finding(
                                    check_id=ctx.check_id,
                                    tool=ctx.tool,
                                    severity="warning",
                                    path=norm_path,
                                    rule=member_cat,
                                    message=f"{member_cat}: {label}",
                                    line=_opt_pos_int(sym.get("line")),
                                    col=_opt_pos_int(sym.get("col")),
                                    extra={"symbol": label},
                                )
                            )

            duplicates = issue.get("duplicates")
            if isinstance(duplicates, list):
                for group in duplicates:
                    if not isinstance(group, list) or not group:
                        continue
                    names = [
                        str(entry.get("name") or entry.get("symbol") or "")
                        for entry in group
                        if isinstance(entry, dict)
                    ]
                    first = group[0] if isinstance(group[0], dict) else {}
                    label = ", ".join(n for n in names if n) or "duplicate exports"
                    findings.append(
                        Finding(
                            check_id=ctx.check_id,
                            tool=ctx.tool,
                            severity="warning",
                            path=norm_path,
                            rule="duplicates",
                            message=f"Duplicate exports: {label}",
                            line=_opt_pos_int(first.get("line")),
                            col=_opt_pos_int(first.get("col")),
                        )
                    )
    return findings


# ---------------------------------------------------------------------------
# 7. cargo-json (cargo clippy / cargo check --message-format=json)
# ---------------------------------------------------------------------------


def convert_cargo_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        return []

    findings: list[Finding] = []
    seen_keys: set[tuple[str, int | None, int | None, int | None, int | None, str, Severity, str]] = set()
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ConverterError(f"cargo-json invalid NDJSON line: {exc}") from exc
        if not isinstance(obj, dict):
            raise ConverterError("cargo-json NDJSON line must be an object")
        if obj.get("reason") != "compiler-message":
            continue

        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        level = str(msg.get("level") or "")
        if level in {"note", "help", "failure-note"}:
            continue

        rendered_msg = str(msg.get("message") or "").strip()
        code_obj = msg.get("code")
        code_str = (
            code_obj.get("code") if isinstance(code_obj, dict) and isinstance(code_obj.get("code"), str) else None
        )
        spans = msg.get("spans") if isinstance(msg.get("spans"), list) else []

        if not spans and code_str is None and _CARGO_SUMMARY_RE.match(rendered_msg):
            continue

        if level in {"error", "error: internal compiler error"}:
            severity: Severity = "error"
        elif level == "warning":
            severity = "warning"
        else:
            severity = "info"

        rule = code_str or ("compile-error" if severity == "error" else "compiler-warning")

        primary_span: dict[str, Any] | None = None
        for sp in spans:
            if isinstance(sp, dict) and sp.get("is_primary"):
                primary_span = sp
                break
        if primary_span is None and spans and isinstance(spans[0], dict):
            primary_span = spans[0]

        if primary_span is not None:
            raw_file = primary_span.get("file_name")
            span_base = ctx.check_cwd
            if (
                isinstance(raw_file, str)
                and not Path(raw_file).is_absolute()
                and ctx.check_cwd.resolve() != ctx.root.resolve()
                and not (ctx.check_cwd / raw_file).exists()
                and (ctx.root / raw_file).exists()
            ):
                span_base = ctx.root
            if isinstance(raw_file, str) and not _is_within_root(raw_file, root=ctx.root, check_cwd=span_base):
                continue
            path = normalize_finding_path(
                raw_file if isinstance(raw_file, str) else "Cargo.toml",
                root=ctx.root,
                check_cwd=span_base,
            )
            line_num = _opt_pos_int(primary_span.get("line_start"))
            col_num = _opt_pos_int(primary_span.get("column_start"))
            end_line = _opt_pos_int(primary_span.get("line_end"))
            end_col = _opt_pos_int(primary_span.get("column_end"))
        else:
            if severity != "error":
                continue
            path = normalize_finding_path("Cargo.toml", root=ctx.root, check_cwd=ctx.check_cwd)
            line_num = None
            col_num = None
            end_line = None
            end_col = None

        msg_text = rendered_msg or rule
        dedup_key = (path, line_num, col_num, end_line, end_col, rule, severity, msg_text)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=severity,
                path=path,
                rule=rule,
                message=msg_text,
                line=line_num,
                col=col_num,
                end_line=end_line,
                end_col=end_col,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 8. sarif (minimal SARIF v2.1.0 subset)
# ---------------------------------------------------------------------------


def _map_sarif_level(raw: Any) -> Severity:
    val = str(raw).lower() if raw is not None else ""
    if val == "error":
        return "error"
    if val in {"note", "none"}:
        return "info"
    return "warning"


def _index_sarif_rule_levels(run: dict[str, Any]) -> dict[str, str]:
    levels: dict[str, str] = {}
    tool = run.get("tool")
    if not isinstance(tool, dict):
        return levels

    components: list[dict[str, Any]] = []
    driver = tool.get("driver")
    if isinstance(driver, dict):
        components.append(driver)
    extensions = tool.get("extensions")
    if isinstance(extensions, list):
        components.extend(ext for ext in extensions if isinstance(ext, dict))

    for comp in components:
        rules = comp.get("rules")
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rid = rule.get("id")
            default_cfg = rule.get("defaultConfiguration")
            if isinstance(rid, str) and isinstance(default_cfg, dict) and isinstance(default_cfg.get("level"), str):
                levels[rid] = default_cfg["level"]
    return levels


def convert_sarif(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("sarif received empty stdout (expected SARIF JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"sarif invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise ConverterError("sarif expected JSON object with 'runs' array")

    findings: list[Finding] = []
    seen_sarif: set[tuple[str, int | None, int | None, str, Severity, str]] = set()
    for run in data["runs"]:
        if not isinstance(run, dict):
            continue
        invocations = run.get("invocations")
        if isinstance(invocations, list):
            for inv in invocations:
                if isinstance(inv, dict) and inv.get("executionSuccessful") is False:
                    raise ConverterError("sarif invocation reported executionSuccessful=false")
        rule_levels = _index_sarif_rule_levels(run)
        results = run.get("results")
        if not isinstance(results, list):
            continue

        for res in results:
            if not isinstance(res, dict):
                continue
            kind = res.get("kind")
            if kind is not None and kind != "fail":
                continue
            suppressions = res.get("suppressions")
            if isinstance(suppressions, list) and any(
                isinstance(s, dict) and s.get("status") in (None, "accepted") for s in suppressions
            ):
                continue

            rule_id = res.get("ruleId")
            rule = rule_id if isinstance(rule_id, str) and rule_id else "sarif"
            raw_level = res.get("level") or rule_levels.get(rule)
            if raw_level is not None:
                severity = _map_sarif_level(raw_level)
            elif ctx.default_severity is not None:
                severity = ctx.default_severity
            else:
                severity = "warning"

            msg_obj = res.get("message")
            message = ""
            if isinstance(msg_obj, dict):
                message = str(msg_obj.get("text") or msg_obj.get("markdown") or "").strip()
            if not message:
                message = rule

            path = "."
            line: int | None = None
            col: int | None = None
            end_line: int | None = None
            end_col: int | None = None

            locations = res.get("locations")
            if isinstance(locations, list) and locations and isinstance(locations[0], dict):
                phys = locations[0].get("physicalLocation")
                if isinstance(phys, dict):
                    art = phys.get("artifactLocation")
                    if isinstance(art, dict) and isinstance(art.get("uri"), str):
                        uri = art["uri"]
                        decoded_uri = uri if uri.startswith("file://") else unquote(uri)
                        path = normalize_finding_path(decoded_uri, root=ctx.root, check_cwd=ctx.check_cwd)
                    region = phys.get("region")
                    if isinstance(region, dict):
                        line = _opt_pos_int(region.get("startLine"))
                        col = _opt_pos_int(region.get("startColumn"))
                        end_line = _opt_pos_int(region.get("endLine"))
                        end_col = _opt_pos_int(region.get("endColumn"))

            dedup_key = (path, line, col, rule, severity, message)
            if dedup_key in seen_sarif:
                continue
            seen_sarif.add(dedup_key)

            findings.append(
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity=severity,
                    path=path,
                    rule=rule,
                    message=message,
                    line=line,
                    col=col,
                    end_line=end_line,
                    end_col=end_col,
                )
            )
    return findings


# ---------------------------------------------------------------------------
# 9. format-files (oxfmt --list-different ., cargo fmt -- --check -l)
# ---------------------------------------------------------------------------


def convert_format_files(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        return []
    root_resolved = ctx.root.resolve()
    cwd_resolved = ctx.check_cwd.resolve()
    findings: list[Finding] = []
    seen: set[str] = set()
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        p = Path(line.replace("\\", "/"))
        resolved = p.resolve() if p.is_absolute() else (cwd_resolved / p).resolve()
        if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
            raise ConverterError(f"format-files output line is not an existing repository file: {line[:120]}")
        norm = normalize_finding_path(line, root=ctx.root, check_cwd=ctx.check_cwd)
        if norm in seen:
            continue
        seen.add(norm)
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity="warning",
                path=norm,
                rule="format",
                message="File would be reformatted",
                line=1,
                col=1,
                fixable=True,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 10. tsc-text (tsc --noEmit --pretty false)
# ---------------------------------------------------------------------------

_TSC_LOC_RE = re.compile(
    r"^(?P<path>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s+(?P<sev>error|warning)\s+(?P<code>TS\d+):\s+(?P<msg>\S.*)$"
)
_TSC_GLOBAL_RE = re.compile(r"^(?P<sev>error|warning)\s+(?P<code>TS\d+):\s+(?P<msg>\S.*)$")


def convert_tsc_text(raw_output: str, stderr_output: str, ctx: ConverterContext) -> list[Finding]:
    combined = raw_output if raw_output.strip() else stderr_output
    if not combined.strip():
        return []
    findings: list[Finding] = []
    for raw_line in combined.splitlines():
        line = raw_line.rstrip()
        if not line or line.startswith((" ", "\t")):
            continue
        m_loc = _TSC_LOC_RE.match(line)
        if m_loc:
            sev: Severity = "error" if m_loc.group("sev") == "error" else "warning"
            findings.append(
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity=sev,
                    path=normalize_finding_path(m_loc.group("path"), root=ctx.root, check_cwd=ctx.check_cwd),
                    rule=m_loc.group("code"),
                    message=m_loc.group("msg").strip(),
                    line=int(m_loc.group("line")),
                    col=int(m_loc.group("col")),
                )
            )
            continue
        m_glob = _TSC_GLOBAL_RE.match(line)
        if m_glob:
            sev = "error" if m_glob.group("sev") == "error" else "warning"
            findings.append(
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity=sev,
                    path=normalize_finding_path("tsconfig.json", root=ctx.root, check_cwd=ctx.check_cwd),
                    rule=m_glob.group("code"),
                    message=m_glob.group("msg").strip(),
                )
            )
    return findings


# ---------------------------------------------------------------------------
# 11. deptry-json (deptry . --json-output {output_file})
# ---------------------------------------------------------------------------


def convert_deptry_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("deptry-json received empty output (expected JSON array)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"deptry-json invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ConverterError(f"deptry-json expected JSON array, got {type(data).__name__}")

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            raise ConverterError("deptry-json item must be a JSON object")
        err = item.get("error")
        loc = item.get("location")
        if not isinstance(err, dict) or not isinstance(loc, dict):
            raise ConverterError("deptry-json item missing 'error' or 'location'")
        code = str(err.get("code") or "DEP")
        message = str(err.get("message") or code).strip()
        raw_file = loc.get("file")
        if not isinstance(raw_file, str) or not raw_file.strip():
            raise ConverterError("deptry-json item missing location.file")
        sev: Severity = "error" if code in {"DEP001", "DEP003"} else "warning"
        extra: dict[str, Any] = {}
        if isinstance(item.get("module"), str):
            extra["symbol"] = item["module"]
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=sev,
                path=normalize_finding_path(raw_file, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=code,
                message=message,
                line=_opt_pos_int(loc.get("line")),
                col=_opt_pos_int(loc.get("column")),
                extra=extra,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 12. cargo-shear-json (cargo-shear --format=json .)
# ---------------------------------------------------------------------------


def _offset_to_line_col(
    file_path: Path,
    offset: int,
    *,
    root_resolved: Path,
    cache: dict[Path, bytes | None],
) -> tuple[int | None, int | None]:
    if offset < 0:
        return None, None
    try:
        resolved = file_path.resolve()
    except OSError:
        return None, None
    if not resolved.is_relative_to(root_resolved):
        return None, None

    if resolved not in cache:
        try:
            st = resolved.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_SOURCE_FILE_BYTES:
                cache[resolved] = None
            else:
                cache[resolved] = resolved.read_bytes()
        except OSError:
            cache[resolved] = None

    raw = cache[resolved]
    if raw is None:
        return None, None
    prefix = raw[:offset]
    line = prefix.count(b"\n") + 1
    last_nl = prefix.rfind(b"\n")
    col = (len(prefix) - last_nl) if last_nl >= 0 else (len(prefix) + 1)
    return line, col


def convert_cargo_shear_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("cargo-shear-json received empty stdout (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"cargo-shear-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ConverterError("cargo-shear-json expected JSON object with 'findings' list")

    root_resolved = ctx.root.resolve()
    file_cache: dict[Path, bytes | None] = {}
    findings: list[Finding] = []
    for item in data["findings"]:
        if not isinstance(item, dict):
            continue
        raw_file = item.get("file") if isinstance(item.get("file"), str) else "Cargo.toml"
        rule = str(item.get("code") or "unused_dependency")
        message = str(item.get("message") or rule).strip()
        sev = _map_generic_severity(item.get("severity"), default="warning")
        line: int | None = None
        col: int | None = None
        loc = item.get("location")
        if isinstance(loc, dict) and isinstance(loc.get("offset"), int) and not isinstance(loc.get("offset"), bool):
            target = Path(raw_file) if Path(raw_file).is_absolute() else (ctx.check_cwd / raw_file)
            line, col = _offset_to_line_col(target, loc["offset"], root_resolved=root_resolved, cache=file_cache)
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=sev,
                path=normalize_finding_path(raw_file, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message,
                line=line,
                col=col,
                fixable=item.get("fixable") is True,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 13. actionlint-json (actionlint -format '{{json .}}')
# ---------------------------------------------------------------------------


def convert_actionlint_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        return []
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"actionlint-json invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ConverterError(f"actionlint-json expected JSON array, got {type(data).__name__}")

    findings: list[Finding] = []
    for item in data:
        if not isinstance(item, dict):
            raise ConverterError("actionlint-json item must be a JSON object")
        filepath = item.get("filepath")
        message = item.get("message")
        if not isinstance(filepath, str) or not isinstance(message, str):
            raise ConverterError("actionlint-json item missing 'filepath' or 'message'")
        kind = item.get("kind")
        rule = kind if isinstance(kind, str) and kind else "actionlint"
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity="error",
                path=normalize_finding_path(filepath, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message.strip(),
                line=_opt_pos_int(item.get("line")),
                col=_opt_pos_int(item.get("column")),
                end_col=_opt_pos_int(item.get("end_column")),
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 14. shellcheck-json (shellcheck --format=json1 ...)
# ---------------------------------------------------------------------------


def convert_shellcheck_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("shellcheck-json received empty stdout (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"shellcheck-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("comments"), list):
        raise ConverterError("shellcheck-json expected JSON object with 'comments' list")

    findings: list[Finding] = []
    for item in data["comments"]:
        if not isinstance(item, dict):
            continue
        raw_file = item.get("file")
        message = item.get("message")
        if not isinstance(raw_file, str) or not isinstance(message, str):
            continue
        level = str(item.get("level") or "warning").lower()
        sev: Severity = "error" if level == "error" else ("warning" if level == "warning" else "info")
        code = item.get("code")
        rule = f"SC{code}" if isinstance(code, int) and not isinstance(code, bool) else "shellcheck"
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=sev,
                path=normalize_finding_path(raw_file, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message.strip(),
                line=_opt_pos_int(item.get("line")),
                col=_opt_pos_int(item.get("column")),
                end_line=_opt_pos_int(item.get("endLine")),
                end_col=_opt_pos_int(item.get("endColumn")),
                fixable=item.get("fix") is not None,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 15. typos-json (typos --format json .)
# ---------------------------------------------------------------------------


def convert_typos_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        return []
    findings: list[Finding] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ConverterError(f"typos-json invalid NDJSON line: {exc}") from exc
        if not isinstance(obj, dict):
            raise ConverterError("typos-json NDJSON line must be a JSON object")
        if obj.get("type") != "typo":
            continue
        raw_path = obj.get("path")
        typo = obj.get("typo")
        if not isinstance(raw_path, str) or not isinstance(typo, str):
            continue
        corrections = [str(c) for c in obj.get("corrections", [])] if isinstance(obj.get("corrections"), list) else []
        corr_str = ", ".join(f"`{c}`" for c in corrections)
        message = f"`{typo}` should be {corr_str}" if corr_str else f"possible typo `{typo}`"
        byte_offset = obj.get("byte_offset")
        col = (
            (byte_offset + 1)
            if isinstance(byte_offset, int) and not isinstance(byte_offset, bool) and byte_offset >= 0
            else None
        )
        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity="warning",
                path=normalize_finding_path(raw_path, root=ctx.root, check_cwd=ctx.check_cwd),
                rule="typo",
                message=message,
                line=_opt_pos_int(obj.get("line_num")),
                col=col,
                fixable=len(corrections) == 1,
                extra={"typo": typo, "corrections": corrections},
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 16. lychee-json (lychee --offline --format json --no-progress .)
# ---------------------------------------------------------------------------


def convert_lychee_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("lychee-json received empty stdout (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"lychee-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or "error_map" not in data:
        raise ConverterError("lychee-json expected JSON object containing 'error_map'")

    findings: list[Finding] = []
    for map_key, rule, sev in (("error_map", "broken-link", "error"), ("timeout_map", "link-timeout", "warning")):
        mapping = data.get(map_key)
        if not isinstance(mapping, dict):
            continue
        sev_typed: Severity = "error" if sev == "error" else "warning"
        for src_file, entries in mapping.items():
            if not isinstance(src_file, str) or not isinstance(entries, list):
                continue
            norm_path = normalize_finding_path(src_file, root=ctx.root, check_cwd=ctx.check_cwd)
            for item in entries:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "")
                status_obj = item.get("status")
                status_text = (
                    str(status_obj.get("text") or status_obj.get("details") or "")
                    if isinstance(status_obj, dict)
                    else ""
                )
                span = item.get("span") if isinstance(item.get("span"), dict) else {}
                message = f"{url}: {status_text}".strip(": ") if (url or status_text) else rule
                findings.append(
                    Finding(
                        check_id=ctx.check_id,
                        tool=ctx.tool,
                        severity=sev_typed,
                        path=norm_path,
                        rule=rule,
                        message=message,
                        line=_opt_pos_int(span.get("line")),
                        col=_opt_pos_int(span.get("column")),
                    )
                )
    return findings


# ---------------------------------------------------------------------------
# 17. taplo-text (taplo lint / taplo fmt --check)
# ---------------------------------------------------------------------------

_TAPLO_LOC_RE = re.compile(r"┌─\s+(?P<path>.+?):(?P<line>\d+):(?P<col>\d+)\s*$")
_TAPLO_INVALID_RE = re.compile(
    r'ERROR\s+taplo:lint_files:\s+invalid file\s+error=(?P<err>.+?)\s+path="(?P<path>[^"]+)"'
)
_TAPLO_FMT_RE = re.compile(r'ERROR\s+taplo:format_files:\s+the file is not properly formatted\s+path="(?P<path>[^"]+)"')


def convert_taplo_text(raw_output: str, stderr_output: str, ctx: ConverterContext) -> list[Finding]:
    combined = "\n".join(part for part in (raw_output, stderr_output) if part.strip())
    if not combined.strip():
        return []

    findings: list[Finding] = []
    seen_paths: set[str] = set()
    last_err_header = "invalid TOML"

    for raw_line in combined.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("error:"):
            last_err_header = stripped.removeprefix("error:").strip() or "invalid TOML"
            continue

        m_loc = _TAPLO_LOC_RE.search(raw_line)
        if m_loc:
            norm = normalize_finding_path(m_loc.group("path"), root=ctx.root, check_cwd=ctx.check_cwd)
            seen_paths.add(norm)
            findings.append(
                Finding(
                    check_id=ctx.check_id,
                    tool=ctx.tool,
                    severity="error",
                    path=norm,
                    rule="toml-syntax",
                    message=last_err_header,
                    line=int(m_loc.group("line")),
                    col=int(m_loc.group("col")),
                )
            )
            continue

        m_fmt = _TAPLO_FMT_RE.search(raw_line)
        if m_fmt:
            norm = normalize_finding_path(m_fmt.group("path"), root=ctx.root, check_cwd=ctx.check_cwd)
            if norm not in seen_paths:
                seen_paths.add(norm)
                findings.append(
                    Finding(
                        check_id=ctx.check_id,
                        tool=ctx.tool,
                        severity="warning",
                        path=norm,
                        rule="toml-format",
                        message="TOML file is not properly formatted",
                        line=1,
                        col=1,
                        fixable=True,
                    )
                )
            continue

        m_inv = _TAPLO_INVALID_RE.search(raw_line)
        if m_inv:
            norm = normalize_finding_path(m_inv.group("path"), root=ctx.root, check_cwd=ctx.check_cwd)
            if norm not in seen_paths:
                seen_paths.add(norm)
                findings.append(
                    Finding(
                        check_id=ctx.check_id,
                        tool=ctx.tool,
                        severity="error",
                        path=norm,
                        rule="toml-lint",
                        message=m_inv.group("err").strip(),
                        line=1,
                        col=1,
                    )
                )
    return findings


# ---------------------------------------------------------------------------
# 18. oxlint-json (oxlint --format json .)
# ---------------------------------------------------------------------------


def convert_oxlint_json(raw_output: str, _stderr: str, ctx: ConverterContext) -> list[Finding]:
    if not raw_output.strip():
        raise ConverterError("oxlint-json received empty stdout (expected JSON object)")
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError as exc:
        raise ConverterError(f"oxlint-json invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("diagnostics"), list):
        raise ConverterError("oxlint-json expected JSON object with 'diagnostics' array")

    findings: list[Finding] = []
    for item in data["diagnostics"]:
        if not isinstance(item, dict):
            raise ConverterError("oxlint-json diagnostic must be a JSON object")
        filename = item.get("filename")
        message = item.get("message")
        if not isinstance(filename, str) or not isinstance(message, str):
            raise ConverterError("oxlint-json diagnostic missing string 'filename' or 'message'")

        raw_sev = str(item.get("severity") or "warning").lower()
        if raw_sev == "error":
            sev: Severity = "error"
        elif raw_sev in {"advice", "info", "note"}:
            sev = "info"
        else:
            sev = "warning"

        code = item.get("code")
        rule = code if isinstance(code, str) and code else "oxlint"

        line: int | None = None
        col: int | None = None
        labels = item.get("labels")
        if isinstance(labels, list):
            for lbl in labels:
                if isinstance(lbl, dict) and isinstance(lbl.get("span"), dict):
                    span = lbl["span"]
                    line = _opt_pos_int(span.get("line"))
                    col = _opt_pos_int(span.get("column"))
                    if line is not None:
                        break

        extra: dict[str, Any] = {}
        if isinstance(item.get("url"), str) and item["url"]:
            extra["url"] = item["url"]
        if isinstance(item.get("help"), str) and item["help"]:
            extra["help"] = item["help"]

        findings.append(
            Finding(
                check_id=ctx.check_id,
                tool=ctx.tool,
                severity=sev,
                path=normalize_finding_path(filename, root=ctx.root, check_cwd=ctx.check_cwd),
                rule=rule,
                message=message.strip(),
                line=line,
                col=col,
                extra=extra,
            )
        )
    return findings


CONVERTERS: dict[str, ConverterFn] = {
    "ruff-json": convert_ruff_json,
    "ruff-format": convert_ruff_format,
    "gitlab-codequality": convert_gitlab_codequality,
    "oxlint-json": convert_oxlint_json,
    "vulture-text": convert_vulture_text,
    "skylos-json": convert_skylos_json,
    "knip-json": convert_knip_json,
    "cargo-json": convert_cargo_json,
    "sarif": convert_sarif,
    "format-files": convert_format_files,
    "tsc-text": convert_tsc_text,
    "deptry-json": convert_deptry_json,
    "cargo-shear-json": convert_cargo_shear_json,
    "actionlint-json": convert_actionlint_json,
    "shellcheck-json": convert_shellcheck_json,
    "typos-json": convert_typos_json,
    "lychee-json": convert_lychee_json,
    "taplo-text": convert_taplo_text,
}


def convert_output(
    converter_name: str,
    raw_output: str,
    stderr_output: str,
    ctx: ConverterContext,
) -> list[Finding]:
    """Dispatch raw tool output to the named converter."""
    fn = CONVERTERS.get(converter_name)
    if fn is None:
        raise ConverterError(f"Unknown converter: {converter_name!r}")
    return fn(raw_output, stderr_output, ctx)
