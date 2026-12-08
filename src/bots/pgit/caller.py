"""Caller Agent session identification and safe 2-tier feedback delivery (`--resume` vs `Inbox`, stdlib only)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bots.pgit.config import CallerReturnMode, ProviderName
from bots.pgit.state import InboxKind, InboxMessage, PGitStateStore

DeliveryMethod = Literal["resumed_caller", "inbox_only"]
ResumeRunner = Callable[[Sequence[str], Path, float], tuple[int, str, str]]


@dataclass(frozen=True)
class CallerIdentity:
    """Captured identity of the AI CLI session that invoked `pgit push`."""

    provider: ProviderName | None
    session_id: str
    cli_pid: int | None
    transcript_path: Path | None
    cwd: Path


@dataclass(frozen=True)
class CallerDeliveryResult:
    """Outcome of delivering feedback from `pgit-agent` back to the caller Agent."""

    inbox_message: InboxMessage
    method: DeliveryMethod
    detail: str
    error: str | None = None


def is_pid_alive(pid: int | None) -> bool:
    """Return True if `pid` exists and is not a zombie process."""
    if pid is None or pid <= 1:
        return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        try:
            content = stat_file.read_text(encoding="utf-8", errors="replace")
            rparen = content.rfind(")")
            if rparen != -1:
                after = content[rparen + 1 :].strip().split()
                if after and after[0] == "Z":
                    return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def parse_explicit_caller(raw: str) -> tuple[ProviderName, str]:
    """Parse `<provider>:<session_id>` (e.g. `agy:b83febf0-...`)."""
    provider_raw, sep, session_id = raw.strip().partition(":")
    prov_norm = provider_raw.strip().lower()
    sid = session_id.strip()
    if not sep or prov_norm not in ("agy", "claude", "codex") or not sid:
        raise ValueError(f"Expected '<agy|claude|codex>:<session_id>', got {raw!r}")
    typed_prov: ProviderName = "agy" if prov_norm == "agy" else ("claude" if prov_norm == "claude" else "codex")
    return typed_prov, sid


def _classify_process_name(tokens: Sequence[str]) -> ProviderName | None:
    for tok in tokens:
        base = Path(tok).name.lower()
        if base in ("agy", "antigravity-cli"):
            return "agy"
        if base in ("claude", "claude-code"):
            return "claude"
        if base == "codex":
            return "codex"
    return None


def _read_proc_parent_and_tokens(pid: int) -> tuple[int, list[str]] | None:
    proc_dir = Path(f"/proc/{pid}")
    if proc_dir.is_dir():
        try:
            stat_txt = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen == -1:
                return None
            comm = stat_txt[stat_txt.find("(") + 1 : rparen]
            fields = stat_txt[rparen + 1 :].strip().split()
            ppid = int(fields[1]) if len(fields) >= 2 else 0
            raw_cmd = (proc_dir / "cmdline").read_bytes()
            args = [seg.decode("utf-8", errors="replace") for seg in raw_cmd.split(b"\x00") if seg]
            return ppid, [comm, *args]
        except (OSError, ValueError):
            return None

    ps_bin = shutil.which("ps")
    if not ps_bin:
        return None
    try:
        res = subprocess.run(
            [ps_bin, "-o", "ppid=,comm=,args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        line = res.stdout.strip()
        if res.returncode != 0 or not line:
            return None
        parts = line.split()
        return int(parts[0]), parts[1:]
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _detect_ancestor_cli_process(start_pid: int | None = None) -> tuple[ProviderName | None, int | None]:
    pid = os.getppid() if start_pid is None else start_pid
    visited: set[int] = set()
    for _ in range(16):
        if pid <= 1 or pid in visited:
            break
        visited.add(pid)
        info = _read_proc_parent_and_tokens(pid)
        if info is None:
            break
        ppid, tokens = info
        matched = _classify_process_name(tokens)
        if matched is not None:
            return matched, pid
        pid = ppid
    return None, None


def _discover_claude_session(cwd: Path, home: Path) -> tuple[str, Path | None]:
    # Claude Code encodes `/home/user/repo` -> `-home-user-repo` under `~/.claude/projects/`
    projects_dir = home / ".claude" / "projects"
    if not projects_dir.is_dir():
        return "", None
    resolved_str = str(cwd.resolve())
    encoded_candidates = {
        resolved_str.replace("/", "-").replace("_", "-"),
        resolved_str.replace("/", "-"),
    }
    candidates: list[tuple[float, Path]] = []
    for proj in projects_dir.iterdir():
        if not proj.is_dir():
            continue
        if proj.name in encoded_candidates or proj.name.endswith(f"-{cwd.name}"):
            for jf in proj.glob("*.jsonl"):
                try:
                    candidates.append((jf.stat().st_mtime, jf))
                except OSError:
                    continue
    if not candidates:
        return "", None
    candidates.sort(key=lambda item: item[0], reverse=True)
    newest = candidates[0][1]
    return newest.stem, newest


def _discover_codex_session(cwd: Path, home: Path) -> tuple[str, Path | None]:
    sessions_dir = home / ".codex" / "sessions"
    if not sessions_dir.is_dir():
        return "", None
    recent_files: list[tuple[float, Path]] = []
    for jf in sessions_dir.rglob("*.jsonl"):
        try:
            recent_files.append((jf.stat().st_mtime, jf))
        except OSError:
            continue
    recent_files.sort(key=lambda item: item[0], reverse=True)
    target_cwd = str(cwd.resolve())
    for _, jf in recent_files[:25]:
        try:
            with jf.open("r", encoding="utf-8", errors="replace") as fh:
                head_lines = [fh.readline() for _ in range(8)]
        except OSError:
            continue
        blob = "\n".join(head_lines)
        if target_cwd not in blob:
            continue
        for line in head_lines:
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                payload = obj.get("payload")
                for candidate in (
                    obj.get("id"),
                    obj.get("thread_id"),
                    obj.get("session_id"),
                    payload.get("id") if isinstance(payload, dict) else None,
                ):
                    if isinstance(candidate, str) and candidate.strip():
                        return str(candidate).strip(), jf
        return jf.stem, jf
    return "", None


def _discover_agy_session(cwd: Path, home: Path) -> tuple[str, Path | None]:
    brain_dir = home / ".gemini" / "antigravity-cli" / "brain"
    if not brain_dir.is_dir():
        return "", None
    recent_logs: list[tuple[float, str, Path]] = []
    for conv_dir in brain_dir.iterdir():
        if not conv_dir.is_dir():
            continue
        log_file = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        if log_file.is_file():
            try:
                recent_logs.append((log_file.stat().st_mtime, conv_dir.name, log_file))
            except OSError:
                continue
    recent_logs.sort(key=lambda item: item[0], reverse=True)
    target_cwd = str(cwd.resolve())
    for _, conv_id, log_file in recent_logs[:15]:
        try:
            chunk = log_file.read_bytes()[:65536].decode("utf-8", errors="replace")
        except OSError:
            continue
        if target_cwd in chunk:
            return conv_id, log_file
    return "", None


def detect_caller_identity(
    cwd: Path,
    *,
    explicit: str | None = None,
    environ: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> CallerIdentity:
    """Identify the calling AI CLI session (`provider`, `session_id`, `cli_pid`, `transcript_path`)."""
    env_map = os.environ if environ is None else environ
    resolved_cwd = cwd.expanduser().resolve()
    home = (home_dir or Path.home()).expanduser().resolve()
    ancestor_prov, ancestor_pid = _detect_ancestor_cli_process()

    raw_explicit = explicit or env_map.get("PEANUTS_CALLER_AGENT", "").strip()
    if raw_explicit:
        prov, sid = parse_explicit_caller(raw_explicit)
        return CallerIdentity(
            provider=prov,
            session_id=sid,
            cli_pid=ancestor_pid if ancestor_prov == prov else None,
            transcript_path=None,
            cwd=resolved_cwd,
        )

    for env_key, env_prov in (
        ("AGY_CONVERSATION_ID", "agy"),
        ("CLAUDE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
    ):
        val = env_map.get(env_key, "").strip()
        if val:
            typed: ProviderName = "agy" if env_prov == "agy" else ("claude" if env_prov == "claude" else "codex")
            return CallerIdentity(
                provider=typed,
                session_id=val,
                cli_pid=ancestor_pid if ancestor_prov in (typed, None) else None,
                transcript_path=None,
                cwd=resolved_cwd,
            )

    provider = ancestor_prov
    if provider is None and env_map.get("CODEX_SANDBOX"):
        provider = "codex"

    session_id = ""
    transcript: Path | None = None
    if provider == "claude":
        session_id, transcript = _discover_claude_session(resolved_cwd, home)
    elif provider == "codex":
        session_id, transcript = _discover_codex_session(resolved_cwd, home)
    elif provider == "agy":
        session_id, transcript = _discover_agy_session(resolved_cwd, home)

    return CallerIdentity(
        provider=provider,
        session_id=session_id,
        cli_pid=ancestor_pid,
        transcript_path=transcript,
        cwd=resolved_cwd,
    )


def build_caller_resume_command(
    provider: ProviderName,
    session_id: str,
    prompt: str,
    *,
    binary: str | None = None,
) -> list[str]:
    """Build non-interactive `--resume` CLI args for waking an exited caller Agent session."""
    exe = binary or provider
    if provider == "agy":
        return [
            exe,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--resume",
            session_id,
        ]
    if provider == "claude":
        return [
            exe,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--resume",
            session_id,
        ]
    return [exe, "exec", "--json", "resume", session_id, prompt]


def _default_resume_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    res = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return res.returncode, res.stdout, res.stderr


def deliver_to_caller(
    store: PGitStateStore,
    *,
    run_id: str,
    caller_provider: ProviderName | None,
    caller_session_id: str,
    caller_pid: int | None,
    repo_root: Path,
    branch: str,
    sha: str,
    kind: InboxKind,
    title: str,
    body_markdown: str,
    patch_path: str | None = None,
    pr_url: str | None = None,
    mode: CallerReturnMode = "auto",
    resume_timeout_seconds: float = 300.0,
    resume_runner: ResumeRunner | None = None,
) -> CallerDeliveryResult:
    """Safely deliver summarized feedback to the calling Agent (`--resume` if idle/exited, else `Inbox`)."""
    msg = store.enqueue_inbox(
        run_id=run_id,
        caller_provider=caller_provider or "",
        caller_session_id=caller_session_id,
        repo_root=repo_root,
        branch=branch,
        sha=sha,
        kind=kind,
        title=title,
        body_markdown=body_markdown,
        patch_path=patch_path,
        pr_url=pr_url,
    )

    if kind == "completed" or mode == "inbox":
        return CallerDeliveryResult(
            inbox_message=msg,
            method="inbox_only",
            detail="stored in caller inbox",
        )

    if caller_provider is None or not caller_session_id:
        return CallerDeliveryResult(
            inbox_message=msg,
            method="inbox_only",
            detail="stored in inbox (caller session_id unknown)",
        )

    if mode == "auto" and (caller_pid is None or is_pid_alive(caller_pid)):
        reason = "caller PID unknown" if caller_pid is None else f"caller TUI pid {caller_pid} still active"
        return CallerDeliveryResult(
            inbox_message=msg,
            method="inbox_only",
            detail=f"stored in inbox ({reason}; avoiding concurrent resume)",
        )

    binary = shutil.which(caller_provider)
    if binary is None and resume_runner is None:
        return CallerDeliveryResult(
            inbox_message=msg,
            method="inbox_only",
            detail=f"stored in inbox ('{caller_provider}' binary not on PATH)",
        )

    prompt = f"[pgit-agent feedback for {branch} @ {sha[:7]}]\n# {title}\n\n{body_markdown}"
    cmd = build_caller_resume_command(caller_provider, caller_session_id, prompt, binary=binary or caller_provider)
    runner = resume_runner or _default_resume_runner
    try:
        rc, _, stderr = runner(cmd, repo_root, resume_timeout_seconds)
    except (OSError, subprocess.SubprocessError) as exc:
        return CallerDeliveryResult(
            inbox_message=msg,
            method="inbox_only",
            detail="resume failed; message preserved in inbox",
            error=str(exc),
        )

    if rc == 0:
        store.mark_inbox_consumed(msg.msg_id)
        return CallerDeliveryResult(
            inbox_message=msg,
            method="resumed_caller",
            detail=f"resumed {caller_provider}:{caller_session_id}",
        )
    return CallerDeliveryResult(
        inbox_message=msg,
        method="inbox_only",
        detail=f"resume exited {rc}; message preserved in inbox",
        error=stderr.strip() or f"exit {rc}",
    )


def handle_stop_hook(
    raw_stdin: str,
    store: PGitStateStore,
    *,
    provider_hint: Literal["auto", "agy", "claude", "codex"] = "auto",
) -> dict[str, object]:
    """Handle `pgit hook stop` across `agy` / `claude` / `codex` without risking infinite loops."""
    text = raw_stdin.strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}

    # Loop-prevention guard across all 3 CLIs
    if bool(payload.get("continuationActive")) or bool(payload.get("stop_hook_active")):
        return {}
    event_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
    if event_name == "SubagentStop" or payload.get("isSubagent") is True or payload.get("is_subagent") is True:
        return {}

    if provider_hint != "auto":
        provider: ProviderName = provider_hint
    elif any(k in payload for k in ("continuationActive", "conversationId", "transcriptPath", "terminationReason")):
        provider = "agy"
    elif "codex" in str(payload.get("transcript_path", "")).lower():
        provider = "codex"
    else:
        provider = "claude"

    if provider == "agy":
        term = str(payload.get("terminationReason") or "")
        if term and term != "NO_TOOL_CALL":
            return {}
        if payload.get("fullyIdle") is False:
            return {}

    session_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    raw_cwd = payload.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd.strip():
        ws = payload.get("workspacePaths")
        raw_cwd = ws[0] if isinstance(ws, list) and ws and isinstance(ws[0], str) else ""
    cwd_path = Path(raw_cwd).expanduser().resolve() if isinstance(raw_cwd, str) and raw_cwd.strip() else None

    messages: list[InboxMessage] = []
    if session_id:
        messages = store.list_inbox(
            caller_session_id=session_id,
            kinds=("action_needed", "patch_ready"),
            unconsumed_only=True,
            consume=True,
        )
    if not messages and cwd_path is not None:
        messages = store.list_inbox(
            repo_root=cwd_path,
            unaddressed_only=bool(session_id),
            kinds=("action_needed", "patch_ready"),
            unconsumed_only=True,
            consume=True,
        )
    if not messages:
        return {}

    blocks: list[str] = ["[pgit-agent] 裏で監視していた push ジョブから要対応のフィードバックが届いています:"]
    for m in messages:
        header = f"## {m.title} (`{m.branch}` @ `{m.sha[:7]}`, run `{m.run_id}`)"
        extra = f"\n提案パッチ: `pgit agent apply {m.run_id}` (`{m.patch_path}`)" if m.patch_path else ""
        blocks.append(f"{header}\n{m.body_markdown}{extra}")
    prompt = "\n\n".join(blocks)

    if provider == "agy":
        return {"decision": "continue", "reason": prompt}
    return {"decision": "block", "reason": prompt}
