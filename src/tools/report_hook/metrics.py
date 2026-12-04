"""Collect turn metrics from transcript JSONL files and git working tree diffs."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_MAX_UNTRACKED_BYTES = 512 * 1024  # 512 KiB safety cap when counting untracked lines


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


def _parse_numstat_lines(stdout: str, exclude_paths: tuple[str, ...], ignored_paths: set[str]) -> int:
    total = 0
    for line in stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, rel_path = parts
        normalized = rel_path.replace("\\", "/").lstrip("./")
        if normalized in ignored_paths or _is_excluded(normalized, exclude_paths):
            continue
        if added_raw.isdigit():
            total += int(added_raw)
        if deleted_raw.isdigit():
            total += int(deleted_raw)
    return total


def collect_git_metrics(
    cwd: Path | None,
    *,
    exclude_paths: tuple[str, ...] = (),
    respect_gitignore: bool = True,
    include_untracked: bool = True,
    timeout: float = 3.0,
) -> tuple[int, int, bool]:
    """Return `(changed_files, changed_lines, git_available)` for the git repository at `cwd`."""
    if cwd is None or not cwd.is_dir():
        return 0, 0, False

    inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd, timeout)
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return 0, 0, False

    top_proc = _run_git(["rev-parse", "--show-toplevel"], cwd, timeout)
    repo_root = (
        Path(top_proc.stdout.strip()) if (top_proc and top_proc.returncode == 0 and top_proc.stdout.strip()) else cwd
    )

    status_args = ["status", "--porcelain=v1", "--untracked-files=all" if include_untracked else "--untracked-files=no"]
    if not respect_gitignore and include_untracked:
        status_args.append("--ignored=matching")
    status_proc = _run_git(status_args, repo_root, timeout)
    if status_proc is None or status_proc.returncode != 0:
        return 0, 0, True

    candidate_files: list[tuple[str, str]] = []
    for line in status_proc.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path_part = line[3:].strip()
        # Handle renames: "old -> new"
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
    untracked_files: list[str] = []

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
                    untracked_files.append(rel_child)
            continue
        if path_part in ignored_paths or _is_excluded(path_part, exclude_paths):
            continue
        changed_file_set.add(path_part)
        if code in ("??", "!!"):
            untracked_files.append(path_part)

    # Check if HEAD exists so we avoid double-counting staged + unstaged edits
    has_head = _run_git(["rev-parse", "--verify", "HEAD"], repo_root, timeout)
    changed_lines = 0
    if has_head is not None and has_head.returncode == 0:
        diff_proc = _run_git(["diff", "HEAD", "--numstat"], repo_root, timeout)
        if diff_proc is not None and diff_proc.returncode == 0:
            changed_lines += _parse_numstat_lines(diff_proc.stdout, exclude_paths, ignored_paths)
    else:
        for diff_args in (["diff", "--numstat"], ["diff", "--cached", "--numstat"]):
            diff_proc = _run_git(diff_args, repo_root, timeout)
            if diff_proc is not None and diff_proc.returncode == 0:
                changed_lines += _parse_numstat_lines(diff_proc.stdout, exclude_paths, ignored_paths)

    if include_untracked:
        for rel in untracked_files:
            changed_lines += _count_text_file_lines(repo_root / rel)

    return len(changed_file_set), changed_lines, True


def collect_turn_metrics(
    *,
    transcript_path: Path | None,
    cwd: Path | None,
    exclude_paths: tuple[str, ...] = (),
    respect_gitignore: bool = True,
    include_untracked: bool = True,
    now: datetime | None = None,
) -> TurnMetrics:
    """Collect all turn metrics from transcript and git working tree."""
    duration_seconds, tool_calls, assistant_turns, transcript_found = parse_transcript_metrics(
        transcript_path,
        now=now,
    )
    changed_files, changed_lines, git_available = collect_git_metrics(
        cwd,
        exclude_paths=exclude_paths,
        respect_gitignore=respect_gitignore,
        include_untracked=include_untracked,
    )
    return TurnMetrics(
        duration_seconds=duration_seconds,
        tool_calls=tool_calls,
        assistant_turns=assistant_turns,
        changed_files=changed_files,
        changed_lines=changed_lines,
        transcript_found=transcript_found,
        git_available=git_available,
    )
