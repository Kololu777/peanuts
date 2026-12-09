"""Transcript parsers (AGY / Claude Code / Codex) and normalized Vlog timeline builder (stdlib only)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from toys.vlog.models import EffectType, EventKind, ProviderKind, VlogEvent, VlogStats, VlogTimeline
from toys.vlog.sanitize import clean_text, shorten_path

_SKILL_PATH_RE = re.compile(r"(?:^|[/\\])skills[/\\]([^/\\]+)[/\\]SKILL\.md$", re.IGNORECASE)
_ANY_SKILL_MD_RE = re.compile(r"([^/\\]+)[/\\]SKILL\.md$", re.IGNORECASE)
_EXIT_CODE_RE = re.compile(r"(?:Command exited with code|Exit code:?|exit status)\s+(-?\d+)", re.IGNORECASE)
_CREATED_AT_RE = re.compile(r"^Created At:\s*(.+)$", re.MULTILINE)
_COMPLETED_AT_RE = re.compile(r"^Completed At:\s*(.+)$", re.MULTILINE)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|vitest|jest|mocha|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|bun\s+test|unittest|ruff|mypy|ty\s+check|tsc|eslint|oxlint)\b",
    re.IGNORECASE,
)
_USER_REQUEST_TAG_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

_SUBAGENT_TOOLS = frozenset(
    {
        "invoke_subagent",
        "agent",
        "task",
        "swarm",
        "run_workflow",
        "spawn_agent",
        "delegate",
    }
)
_SKILL_TOOLS = frozenset({"skill", "use_skill", "load_skill", "invoke_skill"})
_EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "edit",
        "write",
        "multiedit",
        "multi_edit",
        "notebookedit",
        "apply_patch",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_READ_TOOLS = frozenset(
    {
        "read_file",
        "read",
        "grep",
        "glob",
        "ls",
        "list_dir",
        "find_by_name",
        "grep_search",
        "search_web",
        "websearch",
        "webfetch",
        "view_file",
    }
)
_CMD_TOOLS = frozenset({"run_command", "bash", "shell", "local_shell_call", "exec_command"})


@dataclass
class _RawEvent:
    ts: datetime | None
    duration: float
    actor: str
    is_subagent: bool
    kind: EventKind
    effect: EffectType
    title: str
    caption: str
    tool_name: str = ""
    target: str = ""
    detail: str = ""
    status: str = "ok"
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0


def _parse_ts(raw: object) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            val = float(raw) / 1000.0 if raw > 1e12 else float(raw)
            return datetime.fromtimestamp(val, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            return None
    return None


def _extract_ts(entry: dict[str, object]) -> datetime | None:
    for key in ("created_at", "timestamp", "createdAt", "ts"):
        if key in entry:
            dt = _parse_ts(entry[key])
            if dt is not None:
                return dt
    payload = entry.get("payload")
    if isinstance(payload, dict):
        for key in ("created_at", "timestamp", "ts"):
            if key in payload:
                dt = _parse_ts(payload[key])
                if dt is not None:
                    return dt
    return None


def _unwrap_arg(raw: object) -> object:
    """Unwrap JSON-encoded strings inside AGY transcript tool_calls args."""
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


def _unwrap_args_dict(raw: object) -> dict[str, object]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): _unwrap_arg(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            return {"raw": raw}
    if isinstance(raw, dict):
        return {str(k): _unwrap_arg(v) for k, v in raw.items()}
    return {}


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _detect_provider(entries: list[dict[str, object]], path: Path) -> ProviderKind:
    lower_path = str(path).lower()
    if "antigravity" in lower_path or path.name in ("transcript.jsonl", "transcript_full.jsonl"):
        for entry in entries[:25]:
            if entry.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC"):
                return "agy"
    for entry in entries[:40]:
        etype = entry.get("type")
        if etype in ("USER_INPUT", "PLANNER_RESPONSE"):
            return "agy"
        if etype in ("event_msg", "response_item", "session_meta"):
            return "codex"
        if etype in ("user", "assistant", "system", "progress") and (
            "message" in entry or "sessionId" in entry or "uuid" in entry
        ):
            return "claude"
    if "claude" in lower_path:
        return "claude"
    if "codex" in lower_path:
        return "codex"
    return "unknown"


def _extract_skill_name(tool_name: str, args: dict[str, object]) -> str | None:
    lower = tool_name.lower()
    if lower in _SKILL_TOOLS:
        for key in ("skill", "name", "skill_name", "command"):
            val = _as_str(args.get(key)).strip()
            if val:
                return val
        return "custom-skill"
    if lower in _READ_TOOLS:
        for key in ("Path", "path", "file_path", "TargetFile", "filename"):
            val = _as_str(args.get(key)).strip()
            if not val:
                continue
            m = _SKILL_PATH_RE.search(val)
            if m:
                return str(m.group(1))
            m2 = _ANY_SKILL_MD_RE.search(val)
            if m2:
                return str(m2.group(1))
    return None


def _build_edit_diff(args: dict[str, object], *, redact: bool) -> str:
    old = _as_str(args.get("Target") or args.get("old_string") or args.get("TargetContent"))
    new = _as_str(args.get("Replacement") or args.get("new_string") or args.get("ReplacementContent"))
    if old or new:
        lines: list[str] = []
        for line in clean_text(old, redact=redact, max_chars=700).splitlines()[:18]:
            lines.append(f"- {line}")
        for line in clean_text(new, redact=redact, max_chars=700).splitlines()[:22]:
            lines.append(f"+ {line}")
        return "\n".join(lines)
    edits = args.get("Edits") or args.get("edits")
    if isinstance(edits, list) and edits:
        chunks: list[str] = []
        for idx, item in enumerate(edits[:3], start=1):
            if not isinstance(item, dict):
                continue
            e_old = _as_str(item.get("Target") or item.get("old_string"))
            e_new = _as_str(item.get("Replacement") or item.get("new_string"))
            chunks.append(f"@@ edit #{idx} @@")
            for line in clean_text(e_old, redact=redact, max_chars=240).splitlines()[:6]:
                chunks.append(f"- {line}")
            for line in clean_text(e_new, redact=redact, max_chars=240).splitlines()[:8]:
                chunks.append(f"+ {line}")
        if chunks:
            return "\n".join(chunks)
    content = _as_str(args.get("Content") or args.get("content") or args.get("CodeContent"))
    if content:
        lines = [f"+ {line}" for line in clean_text(content, redact=redact, max_chars=900).splitlines()[:24]]
        return "\n".join(lines)
    patch = _as_str(args.get("patch") or args.get("input"))
    if patch:
        return clean_text(patch, redact=redact, max_chars=900)
    return ""


def _classify_tool_call(
    tool_name: str,
    args: dict[str, object],
    *,
    actor: str,
    is_subagent: bool,
    redact: bool,
) -> tuple[EventKind, EffectType, str, str, str, str]:
    """Return (kind, effect, title, caption, target, detail)."""
    lower = tool_name.lower()
    prefix = f"[{actor}] " if is_subagent else ""

    # 1. Skill activation
    skill_name = _extract_skill_name(tool_name, args)
    if skill_name is not None:
        title = f"SKILL: {skill_name}"
        caption = f"{prefix}必殺スキル『{skill_name}』発動！！手順書を脳内にインストール中…"
        detail = clean_text(json.dumps(args, ensure_ascii=False, indent=2), redact=redact, max_chars=600)
        return ("skill", "skill_burst", title, caption, skill_name, detail)

    # 2. Sub-agent / Swarm summon
    if lower in _SUBAGENT_TOOLS:
        role = (
            _as_str(args.get("Role"))
            or _as_str(args.get("name"))
            or _as_str(args.get("subagent_type"))
            or _as_str(args.get("description"))
            or _as_str(args.get("TypeName"))
            or "Sub-Agent"
        )
        role_clean = clean_text(role, redact=redact, max_chars=60)
        prompt = (
            _as_str(args.get("Prompt"))
            or _as_str(args.get("prompt"))
            or _as_str(args.get("brief"))
            or _as_str(args.get("Description"))
        )
        detail = clean_text(prompt, redact=redact, max_chars=900)
        title = f"SUMMON: {role_clean}"
        caption = f"{prefix}ここでまさかの Sub-Agent『{role_clean}』を召喚！！並列処理フェーズ突入！"
        return ("subagent", "subagent_summon", title, caption, role_clean, detail)

    # 3. Edit / Write
    if lower in _EDIT_TOOLS:
        raw_path = (
            _as_str(args.get("Path"))
            or _as_str(args.get("file_path"))
            or _as_str(args.get("path"))
            or _as_str(args.get("TargetFile"))
            or "file"
        )
        short = shorten_path(raw_path, redact=redact)
        diff = _build_edit_diff(args, redact=redact)
        title = f"EDIT: {Path(short).name or short}"
        caption = f"{prefix}`{short}` を爆速で書き換え中…キーボードが火を吹いている！"
        return ("edit", "combo_spark", title, caption, short, diff)

    # 4. Command execution
    if lower in _CMD_TOOLS:
        cmd = (
            _as_str(args.get("CommandLine"))
            or _as_str(args.get("command"))
            or _as_str(args.get("cmd"))
            or _as_str(args.get("input"))
            or ""
        )
        cmd_clean = clean_text(cmd, redact=redact, max_chars=220)
        summary = clean_text(_as_str(args.get("toolSummary") or args.get("description")), redact=redact, max_chars=80)
        title = summary or (f"$ {cmd_clean[:44]}" if cmd_clean else f"RUN: {tool_name}")
        if _TEST_CMD_RE.search(cmd_clean):
            caption = f"{prefix}運命のチェック実行中… `{cmd_clean[:70]}`"
        else:
            caption = f"{prefix}ターミナル叩いて状況確認: `{cmd_clean[:70]}`"
        return ("command", "combo_spark", title, caption, cmd_clean, f"$ {cmd_clean}")

    # 5. Read / Search
    if lower in _READ_TOOLS:
        target_raw = (
            _as_str(args.get("Path"))
            or _as_str(args.get("file_path"))
            or _as_str(args.get("path"))
            or _as_str(args.get("pattern"))
            or _as_str(args.get("query"))
            or _as_str(args.get("url"))
            or tool_name
        )
        short = (
            shorten_path(target_raw, redact=redact)
            if ("/" in target_raw or "\\" in target_raw)
            else clean_text(target_raw, redact=redact, max_chars=90)
        )
        title = f"SCAN: {short[:48]}"
        caption = f"{prefix}`{short}` を超高速スキャン中…"
        detail = clean_text(json.dumps(args, ensure_ascii=False, indent=2), redact=redact, max_chars=500)
        return ("read", "none", title, caption, short, detail)

    # 6. Generic tool
    target_fallback = clean_text(tool_name, redact=redact, max_chars=60)
    detail = clean_text(json.dumps(args, ensure_ascii=False, indent=2), redact=redact, max_chars=500)
    return (
        "command",
        "none",
        f"TOOL: {target_fallback}",
        f"{prefix}`{target_fallback}` を実行中…",
        target_fallback,
        detail,
    )


def _apply_tool_result(event: _RawEvent, result_text: str, *, is_error: bool = False, redact: bool = True) -> None:
    """Enrich an existing tool call event with exit code, pass/fail status, and output excerpt."""
    cleaned = clean_text(result_text, redact=redact, max_chars=1200)
    exit_code: int | None = None
    m_exit = _EXIT_CODE_RE.search(result_text)
    if m_exit:
        try:
            exit_code = int(m_exit.group(1))
        except ValueError:
            exit_code = None

    # Parse AGY Created At / Completed At inside GENERIC result text for exact duration.
    m_start = _CREATED_AT_RE.search(result_text)
    m_end = _COMPLETED_AT_RE.search(result_text)
    if m_start and m_end:
        t0 = _parse_ts(m_start.group(1))
        t1 = _parse_ts(m_end.group(1))
        if t0 is not None and t1 is not None and t1 >= t0:
            event.duration = max(event.duration, (t1 - t0).total_seconds())

    failed = is_error or (exit_code is not None and exit_code != 0)
    lower_out = cleaned.lower()
    if not failed and event.kind == "command" and _TEST_CMD_RE.search(event.target):
        if " failed" in lower_out and "0 failed" not in lower_out:
            failed = True
        elif "error:" in lower_out and "0 errors" not in lower_out:
            failed = True

    if event.kind == "command":
        if _TEST_CMD_RE.search(event.target):
            if failed:
                event.kind = "test_fail"
                event.effect = "error_shake"
                event.status = "error"
                event.caption = f"テスト真っ赤！！（exit={exit_code if exit_code is not None else 'ERR'}）パイセン、即座に原因究明へ…"
            else:
                event.kind = "test_pass"
                event.effect = "victory_confetti"
                event.status = "ok"
                event.caption = "ALL GREEN!! チェック全通過！脳汁ドバドバタイム突入！！"
        elif failed:
            event.kind = "error"
            event.effect = "error_shake"
            event.status = "error"
            event.caption = f"おっとエラー発生！（exit={exit_code if exit_code is not None else 'ERR'}）軌道修正だ！"

    if cleaned:
        if event.detail and not event.detail.endswith(cleaned):
            event.detail = f"{event.detail}\n---\n{cleaned}"[:1800]
        else:
            event.detail = cleaned


def _extract_user_text(raw: str, *, redact: bool) -> str:
    m = _USER_REQUEST_TAG_RE.search(raw)
    body = m.group(1) if m else raw
    return clean_text(body, redact=redact, max_chars=800)


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def _parse_agy_entries(
    entries: list[dict[str, object]],
    *,
    actor: str,
    is_subagent: bool,
    redact: bool,
) -> tuple[list[_RawEvent], list[tuple[str, str]]]:
    """Parse AGY transcript JSONL entries. Returns (events, discovered_subagent_ids)."""
    events: list[_RawEvent] = []
    pending_tools: list[_RawEvent] = []
    discovered_subagents: list[tuple[str, str]] = []
    last_ts: datetime | None = None

    for entry in entries:
        ts = _extract_ts(entry)
        etype = _as_str(entry.get("type"))
        delta = (ts - last_ts).total_seconds() if (ts is not None and last_ts is not None and ts >= last_ts) else 0.0

        if etype == "USER_INPUT":
            source = _as_str(entry.get("source"))
            if source in ("", "USER_EXPLICIT", "USER"):
                text = _extract_user_text(_as_str(entry.get("content")), redact=redact)
                if text:
                    events.append(
                        _RawEvent(
                            ts=ts,
                            duration=1.0,
                            actor="USER" if not is_subagent else actor,
                            is_subagent=is_subagent,
                            kind="user",
                            effect="none",
                            title="USER MISSION" if not is_subagent else f"BRIEF -> {actor}",
                            caption=f"司令を受信: 「{text[:64]}{'…' if len(text) > 64 else ''}」",
                            detail=text,
                        )
                    )
        elif etype == "PLANNER_RESPONSE":
            model = _as_str(entry.get("model"))
            in_tok = _as_int(entry.get("input_tokens"))
            out_tok = _as_int(entry.get("output_tokens"))
            cache_tok = _as_int(entry.get("cache_read_tokens"))
            thinking = clean_text(_as_str(entry.get("thinking")), redact=redact, max_chars=900)
            tool_calls = entry.get("tool_calls")
            content = clean_text(_as_str(entry.get("content")), redact=redact, max_chars=1200)

            think_dur = max(delta, 1.0)
            if thinking or delta >= 3.0:
                caption = (
                    f"パイセン、{int(round(think_dur))}秒の長考モード突入…"
                    if think_dur >= 8.0
                    else "作戦を高速組み立て中…"
                )
                events.append(
                    _RawEvent(
                        ts=last_ts if (last_ts is not None and delta >= 2.0) else ts,
                        duration=think_dur,
                        actor=actor,
                        is_subagent=is_subagent,
                        kind="think",
                        effect="warp_think" if think_dur >= 6.0 else "none",
                        title=f"THINKING ({int(round(think_dur))}s)",
                        caption=caption,
                        detail=thinking
                        or f"(思考テキスト省略 / 約 {int(round(think_dur))} 秒思考, output={out_tok} tok)",
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cache_read_tokens=cache_tok,
                    )
                )
                # Avoid double-counting tokens on subsequent tool events from same step
                in_tok = out_tok = cache_tok = 0

            if isinstance(tool_calls, list) and tool_calls:
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = _as_str(tc.get("name")) or "tool"
                    targs = _unwrap_args_dict(tc.get("args"))
                    kind, effect, title, caption, target, detail = _classify_tool_call(
                        tname, targs, actor=actor, is_subagent=is_subagent, redact=redact
                    )
                    ev = _RawEvent(
                        ts=ts,
                        duration=1.0,
                        actor=actor,
                        is_subagent=is_subagent,
                        kind=kind,
                        effect=effect,
                        title=title,
                        caption=caption,
                        tool_name=tname,
                        target=target,
                        detail=detail,
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cache_read_tokens=cache_tok,
                    )
                    in_tok = out_tok = cache_tok = 0
                    events.append(ev)
                    pending_tools.append(ev)

            if content:
                events.append(
                    _RawEvent(
                        ts=ts,
                        duration=max(1.5, min(delta, 10.0)),
                        actor=actor,
                        is_subagent=is_subagent,
                        kind="reply",
                        effect="none",
                        title="AGENT REPLY" if not is_subagent else f"{actor} REPORT",
                        caption="パイセン、鮮やかなアンサーを出力！" if not is_subagent else f"{actor} が成果を報告！",
                        detail=content,
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cache_read_tokens=cache_tok,
                    )
                )

        elif etype == "GENERIC":
            result_text = _as_str(entry.get("content"))
            if pending_tools:
                ev = pending_tools.pop(0)
                if ts is not None and ev.ts is not None and ts >= ev.ts:
                    ev.duration = max(ev.duration, (ts - ev.ts).total_seconds())
                _apply_tool_result(ev, result_text, redact=redact)
                if ev.kind == "subagent":
                    for uid in _UUID_RE.findall(result_text):
                        discovered_subagents.append((uid, ev.target or "Sub-Agent"))

        if ts is not None:
            last_ts = ts

    return events, discovered_subagents


def _parse_claude_entries(
    entries: list[dict[str, object]],
    *,
    actor: str,
    is_subagent: bool,
    redact: bool,
) -> list[_RawEvent]:
    events: list[_RawEvent] = []
    tool_by_id: dict[str, _RawEvent] = {}
    last_ts: datetime | None = None

    for entry in entries:
        ts = _extract_ts(entry)
        etype = _as_str(entry.get("type"))
        delta = (ts - last_ts).total_seconds() if (ts is not None and last_ts is not None and ts >= last_ts) else 0.0

        if etype == "user":
            if entry.get("isMeta") is True:
                if ts is not None:
                    last_ts = ts
                continue
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else entry.get("content")
            if isinstance(content, list):
                user_texts: list[str] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_result":
                        tid = _as_str(block.get("tool_use_id"))
                        raw_res = block.get("content")
                        if isinstance(raw_res, list):
                            parts = [_as_str(x.get("text")) for x in raw_res if isinstance(x, dict)]
                            res_text = "\n".join(p for p in parts if p)
                        else:
                            res_text = _as_str(raw_res)
                        ev = tool_by_id.get(tid)
                        if ev is not None:
                            if ts is not None and ev.ts is not None and ts >= ev.ts:
                                ev.duration = max(ev.duration, (ts - ev.ts).total_seconds())
                            _apply_tool_result(
                                ev,
                                res_text,
                                is_error=bool(block.get("is_error", False)),
                                redact=redact,
                            )
                    elif btype == "text":
                        t = _as_str(block.get("text"))
                        if t:
                            user_texts.append(t)
                if user_texts:
                    joined = _extract_user_text("\n".join(user_texts), redact=redact)
                    if joined:
                        events.append(
                            _RawEvent(
                                ts=ts,
                                duration=1.0,
                                actor="USER" if not is_subagent else actor,
                                is_subagent=is_subagent,
                                kind="user",
                                effect="none",
                                title="USER MISSION" if not is_subagent else f"BRIEF -> {actor}",
                                caption=f"司令を受信: 「{joined[:64]}{'…' if len(joined) > 64 else ''}」",
                                detail=joined,
                            )
                        )
            elif isinstance(content, str):
                cleaned = _extract_user_text(content, redact=redact)
                if cleaned:
                    events.append(
                        _RawEvent(
                            ts=ts,
                            duration=1.0,
                            actor="USER" if not is_subagent else actor,
                            is_subagent=is_subagent,
                            kind="user",
                            effect="none",
                            title="USER MISSION" if not is_subagent else f"BRIEF -> {actor}",
                            caption=f"司令を受信: 「{cleaned[:64]}{'…' if len(cleaned) > 64 else ''}」",
                            detail=cleaned,
                        )
                    )

        elif etype == "assistant":
            message = entry.get("message")
            if not isinstance(message, dict):
                if ts is not None:
                    last_ts = ts
                continue
            model = _as_str(message.get("model"))
            usage = message.get("usage")
            in_tok = _as_int(usage.get("input_tokens")) if isinstance(usage, dict) else 0
            out_tok = _as_int(usage.get("output_tokens")) if isinstance(usage, dict) else 0
            cache_tok = _as_int(usage.get("cache_read_input_tokens")) if isinstance(usage, dict) else 0
            blocks = message.get("content")
            if not isinstance(blocks, list):
                if ts is not None:
                    last_ts = ts
                continue

            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = _as_str(block.get("type"))
                if btype == "thinking":
                    think_text = clean_text(_as_str(block.get("thinking")), redact=redact, max_chars=900)
                    think_dur = max(delta, 1.5)
                    events.append(
                        _RawEvent(
                            ts=last_ts if (last_ts is not None and delta >= 2.0) else ts,
                            duration=think_dur,
                            actor=actor,
                            is_subagent=is_subagent,
                            kind="think",
                            effect="warp_think" if think_dur >= 6.0 else "none",
                            title=f"THINKING ({int(round(think_dur))}s)",
                            caption=f"パイセン、{int(round(think_dur))}秒の長考中…"
                            if think_dur >= 8.0
                            else "思考を巡らせ中…",
                            detail=think_text
                            or f"(思考テキスト省略 / 暗号化署名のみ・約 {int(round(think_dur))} 秒思考)",
                            model=model,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cache_read_tokens=cache_tok,
                        )
                    )
                    in_tok = out_tok = cache_tok = 0
                elif btype == "tool_use":
                    tname = _as_str(block.get("name")) or "tool"
                    targs = _unwrap_args_dict(block.get("input"))
                    tid = _as_str(block.get("id"))
                    kind, effect, title, caption, target, detail = _classify_tool_call(
                        tname, targs, actor=actor, is_subagent=is_subagent, redact=redact
                    )
                    ev = _RawEvent(
                        ts=ts,
                        duration=1.0,
                        actor=actor,
                        is_subagent=is_subagent,
                        kind=kind,
                        effect=effect,
                        title=title,
                        caption=caption,
                        tool_name=tname,
                        target=target,
                        detail=detail,
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cache_read_tokens=cache_tok,
                    )
                    in_tok = out_tok = cache_tok = 0
                    events.append(ev)
                    if tid:
                        tool_by_id[tid] = ev
                elif btype == "text":
                    reply_text = clean_text(_as_str(block.get("text")), redact=redact, max_chars=1200)
                    if reply_text:
                        events.append(
                            _RawEvent(
                                ts=ts,
                                duration=max(1.5, min(delta, 8.0)),
                                actor=actor,
                                is_subagent=is_subagent,
                                kind="reply",
                                effect="none",
                                title="AGENT REPLY" if not is_subagent else f"{actor} REPORT",
                                caption="パイセン、キレッキレの返答！"
                                if not is_subagent
                                else f"{actor} が報告を返却！",
                                detail=reply_text,
                                model=model,
                                input_tokens=in_tok,
                                output_tokens=out_tok,
                                cache_read_tokens=cache_tok,
                            )
                        )
                        in_tok = out_tok = cache_tok = 0

        if ts is not None:
            last_ts = ts

    return events


def _parse_codex_entries(
    entries: list[dict[str, object]],
    *,
    actor: str,
    is_subagent: bool,
    redact: bool,
) -> list[_RawEvent]:
    events: list[_RawEvent] = []
    call_by_id: dict[str, _RawEvent] = {}
    last_ts: datetime | None = None
    model = ""

    for entry in entries:
        ts = _extract_ts(entry)
        etype = _as_str(entry.get("type"))
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            if ts is not None:
                last_ts = ts
            continue
        ptype = _as_str(payload.get("type"))
        delta = (ts - last_ts).total_seconds() if (ts is not None and last_ts is not None and ts >= last_ts) else 0.0

        if etype == "session_meta":
            model = _as_str(payload.get("model")) or model
        elif etype == "event_msg":
            if ptype == "user_message":
                msg = clean_text(_as_str(payload.get("message") or payload.get("text")), redact=redact, max_chars=800)
                if msg:
                    events.append(
                        _RawEvent(
                            ts=ts,
                            duration=1.0,
                            actor="USER",
                            is_subagent=is_subagent,
                            kind="user",
                            effect="none",
                            title="USER MISSION",
                            caption=f"司令を受信: 「{msg[:64]}{'…' if len(msg) > 64 else ''}」",
                            detail=msg,
                        )
                    )
            elif ptype == "agent_reasoning":
                text = clean_text(_as_str(payload.get("text")), redact=redact, max_chars=900)
                think_dur = max(delta, 1.5)
                events.append(
                    _RawEvent(
                        ts=ts,
                        duration=think_dur,
                        actor=actor,
                        is_subagent=is_subagent,
                        kind="think",
                        effect="warp_think" if think_dur >= 6.0 else "none",
                        title=f"REASONING ({int(round(think_dur))}s)",
                        caption=f"Codex パイセン、{int(round(think_dur))}秒熟考中…",
                        detail=text or "(推論テキスト省略)",
                        model=model,
                    )
                )
            elif ptype == "agent_message":
                msg = clean_text(_as_str(payload.get("message") or payload.get("text")), redact=redact, max_chars=1200)
                if msg:
                    events.append(
                        _RawEvent(
                            ts=ts,
                            duration=1.5,
                            actor=actor,
                            is_subagent=is_subagent,
                            kind="reply",
                            effect="none",
                            title="AGENT REPLY",
                            caption="Codex パイセン、回答を出力！",
                            detail=msg,
                            model=model,
                        )
                    )
        elif etype == "response_item":
            if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                tname = _as_str(payload.get("name")) or ("bash" if ptype == "local_shell_call" else ptype)
                targs = _unwrap_args_dict(payload.get("arguments") or payload.get("input") or payload.get("action"))
                cid = _as_str(payload.get("call_id") or payload.get("id"))
                kind, effect, title, caption, target, detail = _classify_tool_call(
                    tname, targs, actor=actor, is_subagent=is_subagent, redact=redact
                )
                ev = _RawEvent(
                    ts=ts,
                    duration=1.0,
                    actor=actor,
                    is_subagent=is_subagent,
                    kind=kind,
                    effect=effect,
                    title=title,
                    caption=caption,
                    tool_name=tname,
                    target=target,
                    detail=detail,
                    model=model,
                )
                events.append(ev)
                if cid:
                    call_by_id[cid] = ev
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = _as_str(payload.get("call_id") or payload.get("id"))
                out = _as_str(payload.get("output"))
                ev = call_by_id.get(cid)
                if ev is not None:
                    if ts is not None and ev.ts is not None and ts >= ev.ts:
                        ev.duration = max(ev.duration, (ts - ev.ts).total_seconds())
                    _apply_tool_result(ev, out, redact=redact)

        if ts is not None:
            last_ts = ts

    return events


def _finalize_timeline(
    raw_events: list[_RawEvent],
    *,
    title: str,
    provider: ProviderKind,
    source_path: str,
    default_speed: float,
) -> VlogTimeline:
    if not raw_events:
        return VlogTimeline(
            title=title,
            provider=provider,
            source_path=source_path,
            started_at="",
            default_speed=default_speed,
        )

    # Sort events chronologically while keeping original order for ties / missing timestamps.
    first_ts = next((e.ts for e in raw_events if e.ts is not None), None)
    indexed = list(enumerate(raw_events))
    if first_ts is not None:
        indexed.sort(key=lambda pair: (pair[1].ts or first_ts, pair[0]))

    base_ts = next((e.ts for _, e in indexed if e.ts is not None), None)
    started_at = base_ts.isoformat() if base_ts is not None else ""

    events: list[VlogEvent] = []
    stats = VlogStats()
    models_seen: set[str] = set()
    skills_seen: list[str] = []
    subagents_seen: list[str] = []
    combo = 0
    synthetic_offset = 0.0

    for idx, (_, raw) in enumerate(indexed, start=1):
        if base_ts is not None and raw.ts is not None:
            t_offset = max(0.0, (raw.ts - base_ts).total_seconds())
        else:
            t_offset = synthetic_offset
        duration = max(0.4, round(raw.duration, 2))
        synthetic_offset = max(synthetic_offset + duration, t_offset + duration)

        status_val: str = raw.status if raw.status in ("ok", "warn", "error", "running") else "ok"
        ev = VlogEvent(
            id=idx,
            t_offset=round(t_offset, 2),
            duration=duration,
            actor=raw.actor,
            is_subagent=raw.is_subagent,
            kind=raw.kind,
            effect=raw.effect,
            title=raw.title,
            caption=raw.caption,
            tool_name=raw.tool_name,
            target=raw.target,
            detail=raw.detail,
            status="error" if status_val == "error" else ("warn" if status_val == "warn" else "ok"),
            model=raw.model,
            input_tokens=raw.input_tokens,
            output_tokens=raw.output_tokens,
            cache_read_tokens=raw.cache_read_tokens,
            timestamp_iso=raw.ts.isoformat() if raw.ts is not None else "",
        )
        events.append(ev)

        stats.event_count += 1
        stats.total_input_tokens += ev.input_tokens
        stats.total_output_tokens += ev.output_tokens
        stats.total_cache_read_tokens += ev.cache_read_tokens
        if ev.model:
            models_seen.add(ev.model)
        if ev.is_subagent and ev.actor not in subagents_seen:
            subagents_seen.append(ev.actor)

        if ev.kind == "think":
            stats.thinking_seconds += ev.duration
        elif ev.kind in ("read", "edit", "command", "skill", "subagent", "test_pass", "test_fail", "error"):
            stats.tool_calls += 1
            stats.tool_seconds += ev.duration

        if ev.kind == "subagent":
            stats.subagent_spawns += 1
            if ev.target and ev.target not in subagents_seen:
                subagents_seen.append(ev.target)
        elif ev.kind == "skill":
            stats.skill_triggers += 1
            if ev.target and ev.target not in skills_seen:
                skills_seen.append(ev.target)
        elif ev.kind == "edit":
            stats.edits += 1
        elif ev.kind == "read":
            stats.reads += 1
        elif ev.kind == "command":
            stats.commands += 1
        elif ev.kind == "test_pass":
            stats.commands += 1
            stats.test_passes += 1
        elif ev.kind in ("test_fail", "error"):
            stats.commands += 1
            stats.errors += 1

        if ev.kind in ("test_fail", "error"):
            combo = 0
        elif ev.kind in ("read", "edit", "command", "skill", "subagent", "test_pass"):
            combo += 1
            stats.max_combo = max(stats.max_combo, combo)

    end_offset = max((e.t_offset + e.duration for e in events), default=0.0)
    stats.total_real_seconds = round(end_offset, 1)
    stats.thinking_seconds = round(stats.thinking_seconds, 1)
    stats.tool_seconds = round(stats.tool_seconds, 1)
    stats.models = sorted(models_seen)
    stats.skills_used = skills_seen
    stats.subagent_actors = subagents_seen

    return VlogTimeline(
        title=title,
        provider=provider,
        source_path=source_path,
        started_at=started_at,
        default_speed=default_speed,
        events=events,
        stats=stats,
    )


def parse_transcript_file(
    path: Path,
    *,
    provider: ProviderKind | None = None,
    title: str | None = None,
    default_speed: float = 10.0,
    redact: bool = True,
    include_subagents: bool = True,
) -> VlogTimeline:
    """Parse an AGY, Claude Code, or Codex transcript JSONL into a normalized VlogTimeline."""
    resolved_path = path.expanduser().resolve()
    entries = _read_jsonl(resolved_path)
    detected = (
        provider if (provider is not None and provider != "unknown") else _detect_provider(entries, resolved_path)
    )

    raw_events: list[_RawEvent] = []
    if detected == "agy":
        main_events, subagent_refs = _parse_agy_entries(entries, actor="MAIN", is_subagent=False, redact=redact)
        raw_events.extend(main_events)
        if include_subagents and subagent_refs:
            # Locate sibling brain/<sub-id>/.system_generated/logs/transcript.jsonl if accessible.
            brain_root = resolved_path.parent.parent.parent.parent
            seen_ids: set[str] = set()
            for uid, role in subagent_refs:
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)
                candidate = brain_root / uid / ".system_generated" / "logs" / "transcript.jsonl"
                if candidate.is_file() and candidate != resolved_path:
                    sub_entries = _read_jsonl(candidate)
                    sub_events, _ = _parse_agy_entries(
                        sub_entries,
                        actor=f"SUB:{role[:18]}",
                        is_subagent=True,
                        redact=redact,
                    )
                    raw_events.extend(sub_events)
    elif detected == "claude":
        raw_events.extend(_parse_claude_entries(entries, actor="MAIN", is_subagent=False, redact=redact))
        if include_subagents:
            sub_dir = resolved_path.with_suffix("") / "subagents"
            if not sub_dir.is_dir():
                sub_dir = resolved_path.parent / "subagents"
            if sub_dir.is_dir():
                for sub_file in sorted(sub_dir.glob("*.jsonl"))[:12]:
                    if sub_file == resolved_path:
                        continue
                    sub_entries = _read_jsonl(sub_file)
                    sub_label = f"SUB:{sub_file.stem[-8:]}"
                    raw_events.extend(
                        _parse_claude_entries(sub_entries, actor=sub_label, is_subagent=True, redact=redact)
                    )
    elif detected == "codex":
        raw_events.extend(_parse_codex_entries(entries, actor="MAIN", is_subagent=False, redact=redact))
    else:
        # Fallback: try Claude parser then AGY parser
        raw_events.extend(_parse_claude_entries(entries, actor="MAIN", is_subagent=False, redact=redact))
        if not raw_events:
            agy_evs, _ = _parse_agy_entries(entries, actor="MAIN", is_subagent=False, redact=redact)
            raw_events.extend(agy_evs)

    resolved_title = title or f"Agent パイセン Vlog ({detected.upper()} / {resolved_path.stem[:24]})"
    source_display = shorten_path(str(resolved_path), redact=redact)
    return _finalize_timeline(
        raw_events,
        title=resolved_title,
        provider=detected,
        source_path=source_display,
        default_speed=default_speed,
    )


def discover_latest_transcript(provider: str = "auto") -> Path | None:
    """Find the most recently modified transcript JSONL across agy / claude / codex."""
    home = Path.home()
    candidates: list[Path] = []

    def _collect(root: Path, pattern: str, *, skip_subagents: bool = False) -> None:
        if not root.is_dir():
            return
        try:
            for item in root.glob(pattern):
                if not item.is_file():
                    continue
                if skip_subagents and "subagents" in item.parts:
                    continue
                candidates.append(item)
        except OSError:
            return

    if provider in ("auto", "agy"):
        _collect(home / ".gemini" / "antigravity-cli" / "brain", "*/.system_generated/logs/transcript.jsonl")
    if provider in ("auto", "claude"):
        _collect(home / ".claude" / "projects", "*/*.jsonl", skip_subagents=True)
    if provider in ("auto", "codex"):
        _collect(home / ".codex" / "sessions", "*/*/*/*.jsonl")

    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def build_demo_timeline(*, default_speed: float = 10.0) -> VlogTimeline:
    """Build a dramatic sample timeline showcasing every dopamine Vlog effect."""
    base = datetime(2026, 12, 9, 5, 0, 0, tzinfo=UTC)

    def _at(sec: float) -> datetime:
        return base + timedelta(seconds=sec)

    raw_events: list[_RawEvent] = [
        _RawEvent(
            ts=_at(0),
            duration=2.0,
            actor="USER",
            is_subagent=False,
            kind="user",
            effect="none",
            title="USER MISSION",
            caption="司令を受信: 「本番の謎メモリリーク直して、ついでにテスト全緑にして！」",
            detail="本番の非同期ワーカーが深夜に OOM で落ちてるっぽい。原因特定して修正＋回帰テストまでお願い！",
        ),
        _RawEvent(
            ts=_at(2),
            duration=14.0,
            actor="MAIN",
            is_subagent=False,
            kind="think",
            effect="warp_think",
            title="THINKING (14s)",
            caption="パイセン、14秒の長考モード突入…まずは全体構造とプロファイル戦略を練っている！",
            detail="1. ワーカーのタスクキューとキャッシュ保持箇所を調査\n2. Sub-agent に並列でログ調査とコード監査を投げる\n3. 再現テストを書いて確実に潰す",
            model="claude-opus-4-6",
            input_tokens=18400,
            output_tokens=420,
            cache_read_tokens=12000,
        ),
        _RawEvent(
            ts=_at(16),
            duration=2.0,
            actor="MAIN",
            is_subagent=False,
            kind="skill",
            effect="skill_burst",
            title="SKILL: memory-profiler",
            caption="必殺スキル『memory-profiler』発動！！手順書を脳内にインストール中…",
            tool_name="Skill",
            target="memory-profiler",
            detail="# Skill: memory-profiler\n- Inspect unbounded dict/list caches\n- Verify asyncio.Task reference cycles\n- Run tracemalloc regression harness",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(19),
            duration=3.0,
            actor="MAIN",
            is_subagent=False,
            kind="read",
            effect="none",
            title="SCAN: .../worker/pool.py",
            caption="`.../worker/pool.py` を超高速スキャン中…怪しい臭いを嗅ぎつけたか！？",
            tool_name="read_file",
            target="src/worker/pool.py",
            detail="class WorkerPool:\n    _completed_history: dict[str, bytes] = {}  # <-- 永遠に増えるやつ発見！",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(23),
            duration=18.0,
            actor="MAIN",
            is_subagent=False,
            kind="subagent",
            effect="subagent_summon",
            title="SUMMON: Log Detective",
            caption="ここでまさかの Sub-Agent『Log Detective』を召喚！！並列処理フェーズ突入！",
            tool_name="invoke_subagent",
            target="Log Detective",
            detail="直近 24h のワーカー統計ログから OOM 直前のオブジェクト増加傾向を抽出して報告せよ。",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(25),
            duration=16.0,
            actor="MAIN",
            is_subagent=False,
            kind="subagent",
            effect="subagent_summon",
            title="SUMMON: Test Architect",
            caption="さらに 2 体目！Sub-Agent『Test Architect』同時召喚！！二正面作戦だ！！",
            tool_name="invoke_subagent",
            target="Test Architect",
            detail="tracemalloc を使って 10,000 ジョブ投入後のメモリ上限を検証する回帰テストを設計せよ。",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(28),
            duration=4.5,
            actor="SUB:Log Detective",
            is_subagent=True,
            kind="read",
            effect="none",
            title="SCAN: heap_snapshot.json",
            caption="[SUB:Log Detective] ヒープダンプを爆速解析中…犯人の指紋が出た！",
            tool_name="read_file",
            target="logs/heap_snapshot.json",
            detail="Top allocator: pool.py:84 _completed_history (+812 MiB / 6h)",
            model="gemini-3-flash",
            input_tokens=6200,
            output_tokens=210,
        ),
        _RawEvent(
            ts=_at(33),
            duration=5.0,
            actor="SUB:Test Architect",
            is_subagent=True,
            kind="edit",
            effect="combo_spark",
            title="EDIT: test_pool_memory.py",
            caption="[SUB:Test Architect] 回帰テスト `tests/test_pool_memory.py` を爆速錬成！",
            tool_name="write_file",
            target="tests/test_pool_memory.py",
            detail="+ def test_completed_history_is_bounded():\n+     pool = WorkerPool(max_history=256)\n+     for i in range(5000):\n+         pool.record_result(f'job-{i}', b'x' * 1024)\n+     assert len(pool._completed_history) <= 256",
            model="claude-sonnet-4-6",
            input_tokens=8400,
            output_tokens=510,
        ),
        _RawEvent(
            ts=_at(41),
            duration=3.5,
            actor="MAIN",
            is_subagent=False,
            kind="test_fail",
            effect="error_shake",
            title="$ uv run pytest tests/test_pool_memory.py",
            caption="テスト真っ赤！！（exit=1）再現成功！これで犯人は完全にロックオンした！！",
            tool_name="run_command",
            target="uv run pytest tests/test_pool_memory.py",
            detail="$ uv run pytest tests/test_pool_memory.py\nFAILED tests/test_pool_memory.py::test_completed_history_is_bounded\nAssertionError: assert 5000 <= 256",
            status="error",
        ),
        _RawEvent(
            ts=_at(46),
            duration=26.0,
            actor="MAIN",
            is_subagent=False,
            kind="think",
            effect="warp_think",
            title="THINKING (26s)",
            caption="パイセン、26秒のガチ長考！LRU 上限＋TTL 掃除でエッジケースまで完全封印する構え…",
            detail="OrderedDict ベースのリングバッファに差し替え。スレッドセーフかつ O(1) で古いエントリを evict する。",
            model="claude-opus-4-6",
            input_tokens=24100,
            output_tokens=780,
            cache_read_tokens=19000,
        ),
        _RawEvent(
            ts=_at(73),
            duration=4.0,
            actor="MAIN",
            is_subagent=False,
            kind="edit",
            effect="combo_spark",
            title="EDIT: pool.py",
            caption="`src/worker/pool.py` を外科手術並みの精度で書き換え中！！",
            tool_name="edit_file",
            target="src/worker/pool.py",
            detail="- self._completed_history: dict[str, bytes] = {}\n+ self._completed_history: OrderedDict[str, bytes] = OrderedDict()\n+ while len(self._completed_history) > self._max_history:\n+     self._completed_history.popitem(last=False)",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(79),
            duration=2.5,
            actor="MAIN",
            is_subagent=False,
            kind="skill",
            effect="skill_burst",
            title="SKILL: peanuts-sweeper",
            caption="仕上げの必殺スキル『peanuts-sweeper』発動！！型＆lintを一網打尽に！！",
            tool_name="Skill",
            target="peanuts-sweeper",
            detail="Running unified lint + typecheck + format check across modified targets...",
            model="claude-opus-4-6",
        ),
        _RawEvent(
            ts=_at(83),
            duration=6.0,
            actor="MAIN",
            is_subagent=False,
            kind="test_pass",
            effect="victory_confetti",
            title="$ uv run pytest -q && uv run ruff check",
            caption="ALL GREEN!! 全 148 テスト一発通過！脳汁ドバドバ勝利確定タイム！！",
            tool_name="run_command",
            target="uv run pytest -q && uv run ruff check",
            detail="$ uv run pytest -q && uv run ruff check\n148 passed in 3.82s\nAll checks passed!",
            status="ok",
        ),
        _RawEvent(
            ts=_at(91),
            duration=3.0,
            actor="MAIN",
            is_subagent=False,
            kind="reply",
            effect="none",
            title="AGENT REPLY",
            caption="パイセン、華麗にミッション完遂！本日も定時退社確定です！",
            detail="原因は `WorkerPool._completed_history` が無制限に結果バイト列を保持していたことでした。\n`OrderedDict` による上限 eviction に修正し、5,000 ジョブ投入の回帰テストを含む全 148 テスト＆lint の通過を確認済みです。",
            model="claude-opus-4-6",
            input_tokens=26200,
            output_tokens=310,
            cache_read_tokens=23500,
        ),
    ]

    return _finalize_timeline(
        raw_events,
        title="Agent パイセン密着 Vlog 24時 (DEMO: 深夜のOOM討伐編)",
        provider="demo",
        source_path="demo://oom-hunt",
        default_speed=default_speed,
    )
