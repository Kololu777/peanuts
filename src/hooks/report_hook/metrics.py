"""Collect turn metrics from transcript JSONL files and git working tree diffs."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

_MAX_UNTRACKED_BYTES = 512 * 1024  # 512 KiB safety cap when counting untracked lines
_AGENT_MESSAGE_RE = re.compile(r"\[Message\]\s+[^\n]*\bsender=")


@dataclass(frozen=True)
class TurnMetrics:
    """Measured scale of the current agent turn."""

    duration_seconds: float = 0.0
    tool_calls: int = 0
    assistant_turns: int = 0
    changed_files: int = 0
    changed_lines: int = 0
    transcript_found: bool = False
    git_available: bool = False
    turn_fingerprint: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "duration_seconds": round(self.duration_seconds, 1),
            "tool_calls": self.tool_calls,
            "assistant_turns": self.assistant_turns,
            "changed_files": self.changed_files,
            "changed_lines": self.changed_lines,
            "transcript_found": self.transcript_found,
            "git_available": self.git_available,
        }

    def format_summary(self) -> str:
        return (
            f"duration={int(round(self.duration_seconds))}s, "
            f"tool_calls={self.tool_calls}, "
            f"assistant_turns={self.assistant_turns}, "
            f"changed_files={self.changed_files}, "
            f"changed_lines={self.changed_lines}"
        )


def _parse_timestamp(raw: object) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            # Handle millisecond timestamps gracefully
            ts = float(raw) / 1000.0 if raw > 1e12 else float(raw)
            return datetime.fromtimestamp(ts, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except ValueError:
            return None
    return None


def _extract_timestamp(entry: dict[str, object]) -> datetime | None:
    for key in ("created_at", "timestamp", "createdAt", "ts"):
        if key in entry:
            dt = _parse_timestamp(entry[key])
            if dt is not None:
                return dt
    payload = entry.get("payload")
    if isinstance(payload, dict):
        for key in ("created_at", "timestamp", "ts"):
            if key in payload:
                dt = _parse_timestamp(payload[key])
                if dt is not None:
                    return dt
    return None


def _is_tool_result_only_content(content: object) -> bool:
    if not isinstance(content, list) or not content:
        return False
    saw_block = False
    for item in content:
        if not isinstance(item, dict):
            return False
        saw_block = True
        if item.get("type") != "tool_result":
            return False
    return saw_block


def _is_user_turn_start(entry: dict[str, object]) -> bool:
    """Detect whether a transcript JSONL line starts a new human user turn."""
    entry_type = entry.get("type")

    # 1. Antigravity (agy) transcript.jsonl
    if entry_type == "USER_INPUT":
        source = entry.get("source")
        return source in (None, "USER_EXPLICIT", "USER")

    # 2. Claude Code transcript.jsonl
    if entry_type == "user":
        if entry.get("isMeta") is True:
            return False
        message = entry.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if _is_tool_result_only_content(content):
                return False
            return True
        if _is_tool_result_only_content(entry.get("content")):
            return False
        return True

    # 3. Codex CLI rollout/transcript JSONL
    if entry_type == "event_msg":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "user_message":
            return True

    if entry_type == "response_item":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "user":
            if _is_tool_result_only_content(payload.get("content")):
                return False
            return True

    # Generic fallback
    if entry.get("role") == "user" and not _is_tool_result_only_content(entry.get("content")):
        return True

    return False


def _count_tool_calls_in_entry(entry: dict[str, object]) -> int:
    """Count tool invocations represented by a single transcript JSONL entry."""
    count = 0

    # Antigravity (agy): PLANNER_RESPONSE with `tool_calls: [...]`
    raw_tool_calls = entry.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        count += len(raw_tool_calls)

    # Claude Code: assistant message.content blocks with type == "tool_use"
    message = entry.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    count += 1
        msg_tc = message.get("tool_calls")
        if isinstance(msg_tc, list):
            count += len(msg_tc)

    # Top-level content blocks
    top_content = entry.get("content")
    if isinstance(top_content, list):
        for block in top_content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                count += 1

    # Codex CLI: response_item with function_call / custom_tool_call / local_shell_call
    entry_type = entry.get("type")
    if entry_type == "response_item":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") in (
            "function_call",
            "custom_tool_call",
            "local_shell_call",
            "web_search_call",
        ):
            count += 1
    elif entry_type in ("function_call", "custom_tool_call", "local_shell_call", "tool_use"):
        count += 1

    return count


def _is_assistant_turn(entry: dict[str, object]) -> bool:
    entry_type = entry.get("type")
    if entry_type == "PLANNER_RESPONSE":
        return True
    if entry_type == "assistant":
        return True
    if entry_type == "response_item":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "assistant":
            return True
    if entry_type == "event_msg":
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "agent_message":
            return True
    if entry.get("role") == "assistant":
        return True
    return False


def _unwrap_arg(raw: object) -> object:
    """Unwrap JSON-encoded strings emitted inside AGY transcript tool_calls args."""
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if len(stripped) >= 2 and (
        (stripped[0] == '"' and stripped[-1] == '"')
        or (stripped[0] == "{" and stripped[-1] == "}")
        or (stripped[0] == "[" and stripped[-1] == "]")
    ):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return raw
    return raw


def _diff_line_count(old_text: str, new_text: str) -> int:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    total = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace":
            total += (i2 - i1) + (j2 - j1)
        elif tag == "delete":
            total += i2 - i1
        elif tag == "insert":
            total += j2 - j1
    return total


def _normalize_rel_path(raw_path: str, cwd: Path | None) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cwd is not None:
        try:
            p = Path(cleaned)
            if p.is_absolute():
                rel = p.resolve().relative_to(cwd.resolve()).as_posix()
                return rel
        except (OSError, ValueError):
            pass
    return cleaned.lstrip("./")


def _record_tool_edit(
    tool_name: str,
    args_obj: object,
    *,
    cwd: Path | None,
    exclude_paths: tuple[str, ...],
    edited_files: set[str],
) -> int:
    """Extract edited file path(s) and changed line count from one tool call."""
    args = _unwrap_arg(args_obj)
    name_lower = tool_name.lower()

    # Codex apply_patch (raw patch string or dict containing input/patch)
    if name_lower == "apply_patch":
        patch_text = ""
        if isinstance(args, str):
            patch_text = args
        elif isinstance(args, dict):
            for key in ("input", "patch", "text", "raw"):
                val = _unwrap_arg(args.get(key))
                if isinstance(val, str) and val.strip():
                    patch_text = val
                    break
        if not patch_text:
            return 0
        lines_changed = 0
        current_excluded = False
        for line in patch_text.splitlines():
            for prefix in ("*** Update File: ", "*** Add File: ", "*** Delete File: "):
                if line.startswith(prefix):
                    rel = _normalize_rel_path(line[len(prefix) :], cwd)
                    current_excluded = bool(rel and matches_exclude_patterns(rel, exclude_paths))
                    if rel and not current_excluded:
                        edited_files.add(rel)
                    break
            else:
                if current_excluded:
                    continue
                if (line.startswith("+") and not line.startswith("+++")) or (
                    line.startswith("-") and not line.startswith("---")
                ):
                    lines_changed += 1
        return lines_changed

    if not isinstance(args, dict):
        return 0

    def _get_str(*keys: str) -> str:
        for k in keys:
            if k in args:
                val = _unwrap_arg(args[k])
                if isinstance(val, str):
                    return val
        return ""

    # Full file write (AGY write_file, Claude Write)
    if name_lower in ("write_file", "write", "write_to_file"):
        raw_p = _get_str("Path", "file_path", "TargetFile", "path")
        rel = _normalize_rel_path(raw_p, cwd)
        if not rel or matches_exclude_patterns(rel, exclude_paths):
            return 0
        edited_files.add(rel)
        content = _get_str("Content", "content", "CodeContent")
        return len(content.splitlines())

    # Single replacement edit (AGY edit_file / replace_file_content, Claude Edit)
    if name_lower in ("edit_file", "edit", "replace_file_content"):
        raw_p = _get_str("Path", "file_path", "TargetFile", "path")
        rel = _normalize_rel_path(raw_p, cwd)
        if not rel or matches_exclude_patterns(rel, exclude_paths):
            return 0
        edited_files.add(rel)
        old_s = _get_str("Target", "old_string", "TargetContent")
        new_s = _get_str("Replacement", "new_string", "ReplacementContent")
        return max(1, _diff_line_count(old_s, new_s))

    # Multi-edit (Claude MultiEdit, AGY multi_replace_file_content)
    if name_lower in ("multiedit", "multi_replace_file_content"):
        raw_p = _get_str("file_path", "TargetFile", "Path", "path")
        rel = _normalize_rel_path(raw_p, cwd)
        if not rel or matches_exclude_patterns(rel, exclude_paths):
            return 0
        edited_files.add(rel)
        chunks = _unwrap_arg(args.get("edits") or args.get("ReplacementChunks"))
        if not isinstance(chunks, list):
            return 1
        total = 0
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            old_s = str(_unwrap_arg(chunk.get("old_string") or chunk.get("TargetContent") or ""))
            new_s = str(_unwrap_arg(chunk.get("new_string") or chunk.get("ReplacementContent") or ""))
            total += max(1, _diff_line_count(old_s, new_s))
        return max(1, total)

    # Claude NotebookEdit
    if name_lower == "notebookedit":
        raw_p = _get_str("notebook_path", "file_path", "path")
        rel = _normalize_rel_path(raw_p, cwd)
        if not rel or matches_exclude_patterns(rel, exclude_paths):
            return 0
        edited_files.add(rel)
        new_s = _get_str("new_source")
        return max(1, len(new_s.splitlines()))

    return 0


_SHELL_TOOL_NAMES = frozenset(
    {
        "run_command",
        "bash",
        "shell",
        "shell_command",
        "local_shell_call",
        "exec_command",
        "execute_command",
        "terminal",
        "run_shell_command",
    }
)


def parse_transcript_turn_edits(
    transcript_path: Path | None,
    *,
    cwd: Path | None = None,
    exclude_paths: tuple[str, ...] = (),
) -> tuple[int, int, bool]:
    """Return `(changed_files, changed_lines, used_shell_tool)` for the latest human user turn."""
    if transcript_path is None or not transcript_path.is_file():
        return 0, 0, False

    entries: list[dict[str, object]] = []
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    entries.append(parsed)
    except OSError:
        return 0, 0, False

    if not entries:
        return 0, 0, False

    last_user_idx = 0
    for idx, entry in enumerate(entries):
        if _is_user_turn_start(entry):
            last_user_idx = idx

    edited_files: set[str] = set()
    changed_lines = 0
    used_shell_tool = False

    for entry in entries[last_user_idx:]:
        # AGY: tool_calls: [{name, args}]
        raw_tcs = entry.get("tool_calls")
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if isinstance(tc, dict) and isinstance(tc.get("name"), str):
                    tname = tc["name"]
                    if tname.lower() in _SHELL_TOOL_NAMES:
                        used_shell_tool = True
                    changed_lines += _record_tool_edit(
                        tname,
                        tc.get("args"),
                        cwd=cwd,
                        exclude_paths=exclude_paths,
                        edited_files=edited_files,
                    )

        # Claude Code: message.content / content blocks with type == "tool_use"
        for container in (entry.get("message"), entry):
            if not isinstance(container, dict):
                continue
            content = container.get("content")
            if isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_use"
                        and isinstance(block.get("name"), str)
                    ):
                        tname = block["name"]
                        if tname.lower() in _SHELL_TOOL_NAMES:
                            used_shell_tool = True
                        changed_lines += _record_tool_edit(
                            tname,
                            block.get("input"),
                            cwd=cwd,
                            exclude_paths=exclude_paths,
                            edited_files=edited_files,
                        )

        # Codex CLI: response_item with function_call / custom_tool_call / local_shell_call
        if entry.get("type") == "response_item":
            payload = entry.get("payload")
            if isinstance(payload, dict):
                ptype = payload.get("type")
                if ptype == "local_shell_call":
                    used_shell_tool = True
                elif ptype in ("function_call", "custom_tool_call"):
                    tname = payload.get("name")
                    if isinstance(tname, str):
                        if tname.lower() in _SHELL_TOOL_NAMES:
                            used_shell_tool = True
                        raw_arg = payload.get("input") if "input" in payload else payload.get("arguments")
                        changed_lines += _record_tool_edit(
                            tname,
                            raw_arg,
                            cwd=cwd,
                            exclude_paths=exclude_paths,
                            edited_files=edited_files,
                        )

    return len(edited_files), changed_lines, used_shell_tool


def _is_agent_message_turn_start(entry: dict[str, object]) -> bool:
    """Detect an agent-to-agent delegation message (e.g. AGY subagent invocation)."""
    if entry.get("type") != "SYSTEM_MESSAGE":
        return False
    if entry.get("source") not in (None, "SYSTEM"):
        return False
    content = entry.get("content")
    if not isinstance(content, str) or "Stop hook blocked termination:" in content:
        return False
    return _AGENT_MESSAGE_RE.search(content) is not None


def detect_subagent_in_transcript(transcript_path: Path | None) -> bool:
    """Return True if `transcript_path` clearly belongs to a subagent session."""
    if transcript_path is None or not transcript_path.is_file():
        return False

    saw_non_sidechain_user = False
    saw_sidechain = False
    saw_agent_message = False
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                is_sidechain = parsed.get("isSidechain") is True
                if is_sidechain:
                    saw_sidechain = True
                if _is_user_turn_start(parsed) and not is_sidechain:
                    saw_non_sidechain_user = True
                if _is_agent_message_turn_start(parsed):
                    saw_agent_message = True
    except OSError:
        return False

    if saw_non_sidechain_user:
        return False
    return saw_agent_message or saw_sidechain


def extract_turn_fingerprint(transcript_path: Path | None) -> str:
    """Return a stable identifier for the latest turn in `transcript_path`."""
    if transcript_path is None or not transcript_path.is_file():
        return ""
    last_user_idx = -1
    last_user_ts = ""
    last_msg_idx = -1
    last_msg_ts = ""
    first_ts = ""
    entry_count = 0
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    ts = _extract_timestamp(parsed)
                    ts_str = ts.isoformat() if ts is not None else ""
                    if entry_count == 0:
                        first_ts = ts_str
                    if _is_user_turn_start(parsed):
                        last_user_idx = entry_count
                        last_user_ts = ts_str
                    elif _is_agent_message_turn_start(parsed):
                        last_msg_idx = entry_count
                        last_msg_ts = ts_str
                    entry_count += 1
    except OSError:
        return ""
    if last_user_idx >= 0:
        return f"u{last_user_idx}:{last_user_ts}"
    if last_msg_idx >= 0:
        return f"m{last_msg_idx}:{last_msg_ts}"
    if entry_count > 0:
        return f"s0:{first_ts}"
    return ""


def parse_transcript_metrics(
    transcript_path: Path | None,
    *,
    now: datetime | None = None,
) -> tuple[float, int, int, bool]:
    """Return `(duration_seconds, tool_calls, assistant_turns, transcript_found)` for the latest turn."""
    if transcript_path is None or not transcript_path.is_file():
        return 0.0, 0, 0, False

    entries: list[dict[str, object]] = []
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    entries.append(parsed)
    except OSError:
        return 0.0, 0, 0, False

    if not entries:
        return 0.0, 0, 0, True

    # Find the start of the latest human user turn
    last_user_idx = 0
    for idx, entry in enumerate(entries):
        if _is_user_turn_start(entry):
            last_user_idx = idx

    turn_entries = entries[last_user_idx:]

    tool_calls = 0
    assistant_turns = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    for entry in turn_entries:
        tool_calls += _count_tool_calls_in_entry(entry)
        if _is_assistant_turn(entry):
            assistant_turns += 1
        ts = _extract_timestamp(entry)
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

    duration_seconds = 0.0
    if first_ts is not None:
        end_ts = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        if last_ts is not None and last_ts > end_ts:
            end_ts = last_ts
        duration_seconds = max(0.0, (end_ts - first_ts).total_seconds())

    return duration_seconds, tool_calls, assistant_turns, True


def _glob_to_regex(pattern: str) -> str:
    """Convert a glob pattern supporting `*`, `?`, `[...]`, and `**` into a regex fragment."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Handle "**/" as zero-or-more path segments
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                cls = pattern[i + 1 : j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append(f"[{cls}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def matches_exclude_patterns(rel_path: str, patterns: tuple[str, ...]) -> bool:
    """Evaluate `.gitignore` + glob exclude patterns against a repo-relative POSIX path."""
    normalized = rel_path.replace("\\", "/").lstrip("./")
    if not normalized or not patterns:
        return False

    excluded = False
    for raw in patterns:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
            if not line:
                continue

        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
            if not line:
                continue

        anchored = line.startswith("/")
        if anchored:
            line = line.lstrip("/")
            if not line:
                continue

        has_slash = "/" in line
        core = _glob_to_regex(line)
        if dir_only:
            regex = f"^{core}/.+$" if (anchored or has_slash) else f"(?:^|/){core}/.+$"
        else:
            regex = f"^{core}(?:/.*)?$" if (anchored or has_slash) else f"(?:^|/){core}(?:/.*)?$"

        if re.search(regex, normalized) is not None:
            excluded = not negated

    return excluded


def _is_excluded(rel_path: str, patterns: tuple[str, ...]) -> bool:
    return matches_exclude_patterns(rel_path, patterns)


def _git_ignored_paths(repo_root: Path, rel_paths: list[str], timeout: float) -> set[str]:
    """Return the subset of `rel_paths` ignored by `.gitignore` rules via `git check-ignore --no-index`."""
    if not rel_paths:
        return set()
    stdin_bytes = b"\0".join(p.encode("utf-8") for p in rel_paths) + b"\0"
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--no-index", "-z", "--stdin"],
            cwd=repo_root,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    # git check-ignore exits 0 when at least one path is ignored, 1 when none are ignored
    if proc.returncode not in (0, 1) or not proc.stdout:
        return set()
    return {item.decode("utf-8", errors="replace") for item in proc.stdout.split(b"\0") if item}


def _run_git(args: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _count_text_file_lines(path: Path) -> int:
    try:
        if not path.is_file() or path.is_symlink():
            return 0
        size = path.stat().st_size
        if size == 0 or size > _MAX_UNTRACKED_BYTES:
            return 0
        raw = path.read_bytes()
        if b"\x00" in raw:
            return 0
        return len(raw.splitlines())
    except OSError:
        return 0


def _file_content_sha1(path: Path) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return "missing"
        size = path.stat().st_size
        if size > _MAX_UNTRACKED_BYTES:
            return f"large:{size}"
        return hashlib.sha1(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "unreadable"


def _parse_numstat_map(
    stdout: str, exclude_paths: tuple[str, ...], ignored_paths: set[str]
) -> dict[str, tuple[int, int]]:
    stats: dict[str, tuple[int, int]] = {}
    for line in stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, rel_path = parts
        normalized = rel_path.replace("\\", "/").lstrip("./")
        if normalized in ignored_paths or _is_excluded(normalized, exclude_paths):
            continue
        added = int(added_raw) if added_raw.isdigit() else 0
        deleted = int(deleted_raw) if deleted_raw.isdigit() else 0
        prev_a, prev_d = stats.get(normalized, (0, 0))
        stats[normalized] = (prev_a + added, prev_d + deleted)
    return stats


def collect_git_snapshot(
    cwd: Path | None,
    *,
    exclude_paths: tuple[str, ...] = (),
    respect_gitignore: bool = True,
    include_untracked: bool = True,
    timeout: float = 3.0,
) -> tuple[dict[str, dict[str, object]], bool]:
    """Capture a per-file dirty snapshot `{rel_path: {added, deleted, sha1}}` for `cwd`."""
    if cwd is None or not cwd.is_dir():
        return {}, False

    inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd, timeout)
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return {}, False

    top_proc = _run_git(["rev-parse", "--show-toplevel"], cwd, timeout)
    repo_root = (
        Path(top_proc.stdout.strip()) if (top_proc and top_proc.returncode == 0 and top_proc.stdout.strip()) else cwd
    )

    status_args = ["status", "--porcelain=v1", "--untracked-files=all" if include_untracked else "--untracked-files=no"]
    if not respect_gitignore and include_untracked:
        status_args.append("--ignored=matching")
    status_proc = _run_git(status_args, repo_root, timeout)
    if status_proc is None or status_proc.returncode != 0:
        return {}, True

    candidate_files: list[tuple[str, str]] = []
    for line in status_proc.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"').replace("\\", "/").lstrip("./")
        if not path_part:
            continue
        candidate_files.append((code, path_part))

    ignored_paths: set[str] = set()
    if respect_gitignore and candidate_files:
        ignored_paths = _git_ignored_paths(repo_root, [p for _, p in candidate_files], timeout)

    changed_file_set: set[str] = set()
    untracked_set: set[str] = set()

    for code, path_part in candidate_files:
        if code == "!!" and path_part.endswith("/"):
            dir_path = repo_root / path_part.rstrip("/")
            if dir_path.is_dir():
                for child in sorted(dir_path.rglob("*")):
                    if not child.is_file() or child.is_symlink():
                        continue
                    rel_child = child.relative_to(repo_root).as_posix()
                    if rel_child in ignored_paths or _is_excluded(rel_child, exclude_paths):
                        continue
                    changed_file_set.add(rel_child)
                    untracked_set.add(rel_child)
            continue
        if path_part in ignored_paths or _is_excluded(path_part, exclude_paths):
            continue
        changed_file_set.add(path_part)
        if code in ("??", "!!"):
            untracked_set.add(path_part)

    numstat: dict[str, tuple[int, int]] = {}
    has_head = _run_git(["rev-parse", "--verify", "HEAD"], repo_root, timeout)
    if has_head is not None and has_head.returncode == 0:
        diff_proc = _run_git(["diff", "HEAD", "--numstat"], repo_root, timeout)
        if diff_proc is not None and diff_proc.returncode == 0:
            numstat = _parse_numstat_map(diff_proc.stdout, exclude_paths, ignored_paths)
    else:
        for diff_args in (["diff", "--numstat"], ["diff", "--cached", "--numstat"]):
            diff_proc = _run_git(diff_args, repo_root, timeout)
            if diff_proc is not None and diff_proc.returncode == 0:
                for rel, (a, d) in _parse_numstat_map(diff_proc.stdout, exclude_paths, ignored_paths).items():
                    pa, pd = numstat.get(rel, (0, 0))
                    numstat[rel] = (pa + a, pd + d)

    snapshot: dict[str, dict[str, object]] = {}
    for rel in sorted(changed_file_set):
        if rel in untracked_set and include_untracked:
            added = _count_text_file_lines(repo_root / rel)
            deleted = 0
        else:
            added, deleted = numstat.get(rel, (0, 0))
        snapshot[rel] = {
            "added": added,
            "deleted": deleted,
            "sha1": _file_content_sha1(repo_root / rel),
        }

    return snapshot, True


def _stat_int(stat: dict[str, object], key: str) -> int:
    val = stat.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def compute_git_delta(
    current: dict[str, dict[str, object]],
    previous: dict[str, dict[str, object]],
) -> tuple[int, int]:
    """Compute `(changed_files, changed_lines)` added/modified since `previous` snapshot."""
    files = 0
    lines = 0
    for rel, cur in current.items():
        cur_added = _stat_int(cur, "added")
        cur_deleted = _stat_int(cur, "deleted")
        cur_sha = str(cur.get("sha1", ""))

        prev = previous.get(rel)
        if prev is None:
            files += 1
            lines += cur_added + cur_deleted
            continue

        prev_added = _stat_int(prev, "added")
        prev_deleted = _stat_int(prev, "deleted")
        prev_sha = str(prev.get("sha1", ""))

        if cur_sha != prev_sha or cur_added != prev_added or cur_deleted != prev_deleted:
            files += 1
            delta = abs(cur_added - prev_added) + abs(cur_deleted - prev_deleted)
            lines += max(1, delta)

    return files, lines


def collect_git_metrics(
    cwd: Path | None,
    *,
    exclude_paths: tuple[str, ...] = (),
    respect_gitignore: bool = True,
    include_untracked: bool = True,
    timeout: float = 3.0,
) -> tuple[int, int, bool]:
    """Return repo-wide `(changed_files, changed_lines, git_available)` for the git repository at `cwd`."""
    snapshot, git_ok = collect_git_snapshot(
        cwd,
        exclude_paths=exclude_paths,
        respect_gitignore=respect_gitignore,
        include_untracked=include_untracked,
        timeout=timeout,
    )
    if not git_ok:
        return 0, 0, False
    total_lines = 0
    for item in snapshot.values():
        a = item.get("added")
        d = item.get("deleted")
        if isinstance(a, int):
            total_lines += a
        if isinstance(d, int):
            total_lines += d
    return len(snapshot), total_lines, True


def collect_turn_metrics(
    *,
    transcript_path: Path | None,
    cwd: Path | None,
    exclude_paths: tuple[str, ...] = (),
    respect_gitignore: bool = True,
    include_untracked: bool = True,
    diff_scope: Literal["turn", "repo"] = "turn",
    previous_git_snapshot: dict[str, dict[str, object]] | None = None,
    now: datetime | None = None,
) -> tuple[TurnMetrics, dict[str, dict[str, object]]]:
    """Collect turn metrics and the current git snapshot for updating the per-turn baseline."""
    duration_seconds, tool_calls, assistant_turns, transcript_found = parse_transcript_metrics(
        transcript_path,
        now=now,
    )
    turn_fingerprint = extract_turn_fingerprint(transcript_path) if transcript_found else ""
    current_snapshot, git_available = collect_git_snapshot(
        cwd,
        exclude_paths=exclude_paths,
        respect_gitignore=respect_gitignore,
        include_untracked=include_untracked,
    )

    if diff_scope == "repo":
        changed_files = len(current_snapshot)
        changed_lines = sum(_stat_int(v, "added") + _stat_int(v, "deleted") for v in current_snapshot.values())
    else:
        tr_files, tr_lines, used_shell_tool = parse_transcript_turn_edits(
            transcript_path,
            cwd=cwd,
            exclude_paths=exclude_paths,
        )
        # Only consult repo git-delta when a shell command ran in this turn (or no transcript exists);
        # otherwise rely strictly on this turn's transcript edits so parallel agents or human edits
        # in the same repo cannot cause false fires on read-only / zero-tool turns like `ping`.
        if previous_git_snapshot is not None and (used_shell_tool or not transcript_found):
            gd_files, gd_lines = compute_git_delta(current_snapshot, previous_git_snapshot)
            changed_files = max(tr_files, gd_files)
            changed_lines = max(tr_lines, gd_lines)
        else:
            changed_files = tr_files
            changed_lines = tr_lines

    metrics = TurnMetrics(
        duration_seconds=duration_seconds,
        tool_calls=tool_calls,
        assistant_turns=assistant_turns,
        changed_files=changed_files,
        changed_lines=changed_lines,
        transcript_found=transcript_found,
        git_available=git_available,
        turn_fingerprint=turn_fingerprint,
    )
    return metrics, current_snapshot
