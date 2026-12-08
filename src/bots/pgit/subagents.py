"""Subscription-authenticated 3-CLI (`agy` / `claude` / `codex`) sub-agent runner with model & effort dialect translation (stdlib only)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bots.pgit.config import EffortLevel, LLMSpec, ProviderChoice, ProviderName
from bots.pgit.gh_ops import CISnapshot, GitHubReviewSnapshot
from bots.pgit.git_worktree import DiffContext

SubprocessRunner = Callable[[Sequence[str], Path, float], tuple[int, str, str]]
LLMExecutor = Callable[[LLMSpec, str, Path, bool, float], str]

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_SLUG_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,80}$")


class SubagentError(RuntimeError):
    """Raised when no subscription CLI is available or a sub-agent execution fails."""


@dataclass(frozen=True)
class LocalFinding:
    """Single code review issue identified by the local Sub-Agent reviewer."""

    severity: Literal["P0", "P1", "P2"]
    file: str
    line: int | None
    title: str
    detail: str

    def is_blocking(self) -> bool:
        return self.severity in ("P0", "P1")


@dataclass(frozen=True)
class LocalReviewResult:
    """Structured result of local subscription-CLI code review."""

    verdict: Literal["approve", "findings"]
    summary: str
    findings: tuple[LocalFinding, ...]

    def blocking_findings(self) -> tuple[LocalFinding, ...]:
        return tuple(f for f in self.findings if f.is_blocking())


@dataclass(frozen=True)
class PRContent:
    """Generated Pull Request title and Markdown body."""

    title: str
    body: str


@dataclass(frozen=True)
class FixerOutput:
    """Summary and commit message returned by the isolated-worktree Fixer Sub-Agent."""

    summary: str
    commit_message: str


def _default_subprocess_runner(cmd: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    res = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return res.returncode, res.stdout, res.stderr


def detect_available_providers() -> dict[ProviderName, str | None]:
    """Return discovered binary paths for `agy`, `claude`, and `codex` on `PATH`."""
    return {
        "codex": shutil.which("codex"),
        "agy": shutil.which("agy"),
        "claude": shutil.which("claude"),
    }


def resolve_provider(
    choice: ProviderChoice,
    *,
    caller_provider: ProviderName | None = None,
    available: Mapping[ProviderName, str | None] | None = None,
) -> ProviderName:
    """Resolve `ProviderChoice` (`auto` / `inherit` / explicit) to an installed `ProviderName`."""
    avail = detect_available_providers() if available is None else available
    if choice in ("agy", "claude", "codex"):
        typed: ProviderName = "agy" if choice == "agy" else ("claude" if choice == "claude" else "codex")
        if avail.get(typed) is None:
            raise SubagentError(f"Configured CLI provider '{typed}' was not found on PATH")
        return typed

    if choice == "inherit" and caller_provider is not None and avail.get(caller_provider) is not None:
        return caller_provider

    for candidate in ("codex", "agy", "claude"):
        typed_cand: ProviderName = "codex" if candidate == "codex" else ("agy" if candidate == "agy" else "claude")
        if avail.get(typed_cand) is not None:
            return typed_cand

    raise SubagentError("No subscription AI CLI found on PATH (expected one of: codex, agy, claude)")


def discover_agy_models(
    agy_bin: str = "agy",
    *,
    runner: SubprocessRunner | None = None,
) -> tuple[str, ...]:
    """Query `agy models` dynamically so new model generations require zero code updates."""
    exe = shutil.which(agy_bin) or agy_bin
    run_fn = runner or _default_subprocess_runner
    try:
        rc, out, _ = run_fn([exe, "models"], Path.cwd(), 10.0)
    except (OSError, subprocess.SubprocessError):
        return ()
    if rc != 0 or not out.strip():
        return ()

    slugs: list[str] = []
    for raw_line in out.splitlines():
        cleaned = raw_line.strip().lstrip("*-• ").strip()
        if not cleaned or cleaned.lower().startswith(("available", "model", "---", "===")):
            continue
        first_tok = cleaned.split()[0].strip(",:()[]")
        if _SLUG_TOKEN_RE.match(first_tok) and ("-" in first_tok or "." in first_tok):
            if first_tok not in slugs:
                slugs.append(first_tok)
    return tuple(slugs)


def resolve_model_name(
    provider: ProviderName,
    raw_model: str | None,
    *,
    effort: EffortLevel | None = None,
    agy_models: Sequence[str] = (),
) -> str | None:
    """Resolve optional short family name (e.g. `carbon`, `neon`, `hydrogen` on `agy`) or pass through verbatim."""
    if raw_model is None or not raw_model.strip():
        return None
    target = raw_model.strip()
    if provider != "agy" or not agy_models:
        return target
    for slug in agy_models:
        if slug.lower() == target.lower():
            return slug
    needle = target.lower()
    matches = [slug for slug in agy_models if needle in slug.lower()]
    if not matches:
        return target
    if effort is not None:
        eff_suffix = f"-{_map_agy_effort(effort)}"
        for slug in matches:
            if slug.lower().endswith(eff_suffix):
                return slug
    for preferred_suffix in ("-high", "-medium", "-low"):
        for slug in matches:
            if slug.lower().endswith(preferred_suffix):
                return slug
    return matches[0]


def _map_agy_effort(effort: EffortLevel) -> str:
    if effort in ("none", "minimal"):
        return "low"
    return effort


def _map_codex_effort(effort: EffortLevel) -> str:
    if effort == "max":
        return "xhigh"
    return effort


def _map_claude_effort(effort: EffortLevel) -> str:
    if effort in ("none", "minimal"):
        return "low"
    return effort


def build_subagent_command(
    spec: LLMSpec,
    *,
    resolved_provider: ProviderName,
    resolved_model: str | None,
    prompt: str,
    writable: bool = False,
    binary: str | None = None,
) -> list[str]:
    """Translate `(provider, model, effort, writable)` into exact non-interactive CLI flags."""
    exe = binary or resolved_provider

    if resolved_provider == "agy":
        cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--disable-slash-commands"]
        if writable:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--mode", "plan"])
        if resolved_model:
            cmd.extend(["--model", resolved_model])
        if spec.effort is not None:
            cmd.extend(["--effort", _map_agy_effort(spec.effort)])
        cmd.extend(spec.extra_args)
        return cmd

    if resolved_provider == "codex":
        sandbox = "workspace-write" if writable else "read-only"
        cmd = [exe, "exec", "--sandbox", sandbox, "--json"]
        if resolved_model:
            cmd.extend(["-m", resolved_model])
        if spec.effort is not None:
            codex_eff = _map_codex_effort(spec.effort)
            cmd.extend(["-c", f'model_reasoning_effort="{codex_eff}"'])
        cmd.extend(spec.extra_args)
        cmd.append(prompt)
        return cmd

    perm_mode = "bypassPermissions" if writable else "plan"
    cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--verbose", "--permission-mode", perm_mode]
    if resolved_model:
        cmd.extend(["--model", resolved_model])
    if spec.effort is not None:
        cmd.extend(["--effort", _map_claude_effort(spec.effort)])
    cmd.extend(spec.extra_args)
    return cmd


def extract_agent_text(provider: ProviderName, raw_stdout: str) -> str:
    """Extract assistant final text from `codex` / `claude` / `agy` JSON or stream-JSONL output."""
    stripped = raw_stdout.strip()
    if not stripped:
        return ""

    if provider == "codex":
        messages: list[str] = []
        for line in stripped.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "item.completed":
                item = ev.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    txt = item.get("text")
                    if isinstance(txt, str) and txt.strip():
                        messages.append(txt.strip())
        return "\n\n".join(messages) if messages else stripped

    if provider == "claude":
        result_txt = ""
        chunks: list[str] = []
        for line in stripped.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "result" and isinstance(ev.get("result"), str):
                result_txt = str(ev["result"]).strip()
            elif ev.get("type") == "assistant":
                msg = ev.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                            chunks.append(str(blk["text"]).strip())
        if result_txt:
            return result_txt
        return "\n\n".join(c for c in chunks if c) if chunks else stripped

    # agy
    deltas: list[str] = []
    final_resp: str = ""
    for line in stripped.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_kind = ev.get("event") or ev.get("type")
        if ev_kind == "result":
            for key in ("response", "result", "text", "output"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    final_resp = str(val).strip()
                    break
        elif ev_kind in ("response_delta", "message_delta", "text_delta"):
            delta = ev.get("text_delta") or ev.get("delta") or ev.get("text")
            if isinstance(delta, str):
                deltas.append(delta)
    if final_resp:
        return final_resp
    return "".join(deltas).strip() if deltas else stripped


def extract_json_object(text: str) -> dict[str, object] | None:
    """Extract the first JSON object from a fenced block or balanced braces inside `text`."""
    m = _JSON_FENCE_RE.search(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return {str(k): v for k, v in obj.items()}
        except ValueError:
            pass

    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : idx + 1]
                    try:
                        obj = json.loads(candidate)
                        if isinstance(obj, dict):
                            return {str(k): v for k, v in obj.items()}
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


def create_default_llm_executor(
    *,
    caller_provider: ProviderName | None = None,
    subprocess_runner: SubprocessRunner | None = None,
) -> LLMExecutor:
    """Create a cached `LLMExecutor` that resolves providers and `agy models` aliases on demand."""
    run_fn = subprocess_runner or _default_subprocess_runner
    avail = detect_available_providers()
    agy_cache: tuple[str, ...] | None = None

    def _execute(spec: LLMSpec, prompt: str, cwd: Path, writable: bool, timeout: float) -> str:
        nonlocal agy_cache
        provider = resolve_provider(spec.provider, caller_provider=caller_provider, available=avail)
        binary = avail.get(provider) or provider
        if provider == "agy" and spec.model is not None and agy_cache is None:
            agy_cache = discover_agy_models(binary, runner=run_fn)
        resolved_model = resolve_model_name(provider, spec.model, effort=spec.effort, agy_models=agy_cache or ())
        cmd = build_subagent_command(
            spec,
            resolved_provider=provider,
            resolved_model=resolved_model,
            prompt=prompt,
            writable=writable,
            binary=binary,
        )
        try:
            rc, out, err = run_fn(cmd, cwd, timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SubagentError(f"{provider} sub-agent execution failed: {exc}") from exc
        if rc != 0:
            raise SubagentError(f"{provider} sub-agent exited with code {rc}: {err.strip() or out.strip()[:200]}")
        return extract_agent_text(provider, out)

    return _execute


def run_local_review(
    diff_ctx: DiffContext,
    *,
    branch: str,
    spec: LLMSpec,
    cwd: Path,
    timeout: float,
    executor: LLMExecutor,
) -> LocalReviewResult:
    """Run local read-only code review on `diff_ctx` (`base_ref...head_sha`)."""
    if not diff_ctx.diff_patch.strip():
        return LocalReviewResult(verdict="approve", summary="変更差分なし", findings=())

    prompt = (
        "You are `pgit-agent`, a strict code reviewer inspecting a pushed Git branch diff.\n"
        "Focus ONLY on concrete bugs, regressions, security issues, data-loss risks, or broken types.\n"
        "Classify severity as:\n"
        "- P0: Definite crash, security vulnerability, or data corruption\n"
        "- P1: Likely logic bug, race condition, or broken contract\n"
        "- P2: Non-blocking nit or minor improvement\n\n"
        "Reply ONLY with a JSON object matching this exact schema:\n"
        '{"verdict": "approve" | "findings", "summary": "1-2 sentence Japanese summary", '
        '"findings": [{"severity": "P0"|"P1"|"P2", "file": "path", "line": 10, "title": "short", "detail": "why"}]}\n'
        'Set "verdict" to "findings" ONLY when there is at least one P0 or P1 issue.\n\n'
        f"Branch: {branch} @ {diff_ctx.head_sha[:12]} (base: {diff_ctx.base_ref})\n"
        f"Commits:\n{diff_ctx.commit_log}\n\n"
        f"Diff Stat:\n{diff_ctx.diff_stat}\n\n"
        f"Diff:\n{diff_ctx.diff_patch}\n"
    )
    raw = executor(spec, prompt, cwd, False, timeout)
    parsed = extract_json_object(raw)
    if parsed is None:
        raise SubagentError("Local review sub-agent returned non-JSON output")

    findings: list[LocalFinding] = []
    raw_list = parsed.get("findings")
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            sev_raw = str(item.get("severity") or "P2").strip().upper()
            sev: Literal["P0", "P1", "P2"] = "P0" if sev_raw == "P0" else ("P1" if sev_raw == "P1" else "P2")
            line_val = item.get("line")
            findings.append(
                LocalFinding(
                    severity=sev,
                    file=str(item.get("file") or ""),
                    line=int(line_val) if isinstance(line_val, int) else None,
                    title=str(item.get("title") or "指摘事項"),
                    detail=str(item.get("detail") or ""),
                )
            )

    has_blocking = any(f.is_blocking() for f in findings)
    verdict_raw = str(parsed.get("verdict") or "").strip().lower()
    verdict: Literal["approve", "findings"] = (
        "findings" if (has_blocking or verdict_raw == "findings" and findings) else "approve"
    )
    summary = str(parsed.get("summary") or "ローカルレビュー完了").strip()
    return LocalReviewResult(verdict=verdict, summary=summary, findings=tuple(findings))


def fallback_pr_content(diff_ctx: DiffContext, *, branch: str, ci_summary: str, review_summary: str) -> PRContent:
    """Deterministic fallback PR title & body when LLM generation is skipped or unavailable."""
    first_commit = diff_ctx.commit_log.splitlines()[0].strip() if diff_ctx.commit_log.strip() else ""
    if " " in first_commit and len(first_commit.split(" ", 1)[0]) >= 7:
        title = first_commit.split(" ", 1)[1].strip()
    else:
        title = first_commit or f"Update {branch}"

    files_md = "\n".join(f"- `{f}`" for f in diff_ctx.changed_files[:25]) or "- (no file changes)"
    body = (
        f"## 概要\n\n`{branch}` (`{diff_ctx.head_sha[:7]}`) の変更をまとめた PR です。\n\n"
        f"## コミット履歴\n\n```text\n{diff_ctx.commit_log or diff_ctx.head_sha[:7]}\n```\n\n"
        f"## 主な変更ファイル\n\n{files_md}\n\n"
        f"## 検証・レビュー状態 (`pgit-agent`)\n\n"
        f"- **CI**: {ci_summary}\n"
        f"- **Review**: {review_summary}\n"
    )
    return PRContent(title=title[:120], body=body)


def run_pr_writer(
    diff_ctx: DiffContext,
    *,
    branch: str,
    ci_summary: str,
    review_summary: str,
    spec: LLMSpec,
    cwd: Path,
    timeout: float,
    executor: LLMExecutor | None,
) -> PRContent:
    """Generate a concise Japanese PR title & Markdown body from commit history, diff, and CI/review outcomes."""
    fallback = fallback_pr_content(diff_ctx, branch=branch, ci_summary=ci_summary, review_summary=review_summary)
    if executor is None:
        return fallback

    prompt = (
        "You are `pgit-agent`, preparing a clear, reviewer-friendly GitHub Pull Request in Japanese.\n"
        "Return ONLY a JSON object with keys:\n"
        '{"title": "concise PR title (keep conventional commit prefix if commits use it)", '
        '"body": "GitHub Markdown body with sections: ## 概要, ## 主な変更点, ## 検証結果"}\n\n'
        f"Branch: {branch} (base: {diff_ctx.base_ref}, head: {diff_ctx.head_sha[:7]})\n"
        f"CI Status: {ci_summary}\n"
        f"Review Summary: {review_summary}\n"
        f"Commits:\n{diff_ctx.commit_log}\n\n"
        f"Diff Stat:\n{diff_ctx.diff_stat}\n\n"
        f"Diff:\n{diff_ctx.diff_patch[:24_000]}\n"
    )
    try:
        raw = executor(spec, prompt, cwd, False, timeout)
    except SubagentError:
        return fallback

    parsed = extract_json_object(raw)
    if parsed is None:
        return fallback
    title = str(parsed.get("title") or "").strip() or fallback.title
    body = str(parsed.get("body") or "").strip() or fallback.body
    return PRContent(title=title[:120], body=body)


def build_raw_failure_digest(
    *,
    ci_snapshot: CISnapshot,
    gh_reviews: GitHubReviewSnapshot,
    local_review: LocalReviewResult | None,
) -> str:
    """Build a structured factual digest of CI failures and review findings."""
    sections: list[str] = []

    failed_ci = ci_snapshot.failed_checks()
    if failed_ci:
        lines = ["### CI 失敗ジョブ"]
        for chk in failed_ci:
            url_part = f" ({chk.url})" if chk.url else ""
            lines.append(f"- **{chk.name}**: `{chk.state}`{url_part}")
            if chk.log_excerpt:
                lines.append(f"```text\n{chk.log_excerpt}\n```")
        sections.append("\n".join(lines))

    gh_items = gh_reviews.actionable_items()
    if gh_items:
        lines = ["### GitHub レビュー指摘 (CodeRabbit / Codex / Reviewer)"]
        for it in gh_items[:15]:
            loc = f" (`{it.path}:{it.line}`)" if it.path and it.line else (f" (`{it.path}`)" if it.path else "")
            lines.append(f"- **@{it.author}** [{it.state}]{loc}:\n  {it.body[:600]}")
        sections.append("\n".join(lines))

    if local_review is not None and local_review.blocking_findings():
        lines = ["### ローカル Sub-Agent レビュー指摘"]
        for fd in local_review.blocking_findings():
            loc = f"`{fd.file}:{fd.line}`" if fd.file and fd.line else (f"`{fd.file}`" if fd.file else "")
            lines.append(f"- **[{fd.severity}] {fd.title}** {loc}: {fd.detail}")
        sections.append("\n".join(lines))

    return "\n\n".join(sections) if sections else "要対応の項目はありません。"


def run_feedback_summarizer(
    *,
    branch: str,
    sha: str,
    ci_snapshot: CISnapshot,
    gh_reviews: GitHubReviewSnapshot,
    local_review: LocalReviewResult | None,
    spec: LLMSpec,
    cwd: Path,
    timeout: float,
    executor: LLMExecutor | None,
) -> str:
    """Compress CI logs & review bot comments into a high-signal Japanese summary for the Caller Agent."""
    raw_digest = build_raw_failure_digest(
        ci_snapshot=ci_snapshot,
        gh_reviews=gh_reviews,
        local_review=local_review,
    )
    if executor is None:
        return raw_digest

    prompt = (
        "You are `pgit-agent`, reporting post-push CI / code review results back to the original coding Agent.\n"
        "Summarize the actionable root causes and exact file/line fixes needed in concise Japanese Markdown (<= 25 lines).\n"
        "Ignore noise or purely stylistic praise.\n\n"
        f"Branch: {branch} @ {sha[:7]}\n\n"
        f"Collected Facts:\n{raw_digest}\n"
    )
    try:
        summarized = executor(spec, prompt, cwd, False, timeout).strip()
        return summarized if summarized else raw_digest
    except SubagentError:
        return raw_digest


def run_worktree_fixer(
    *,
    wt_path: Path,
    branch: str,
    sha: str,
    diff_ctx: DiffContext,
    failure_digest: str,
    spec: LLMSpec,
    timeout: float,
    executor: LLMExecutor,
) -> FixerOutput:
    """Run writable Fixer Sub-Agent inside isolated `wt_path` to resolve CI failures / review findings."""
    prompt = (
        "You are `pgit-agent` running inside an ISOLATED temporary Git worktree.\n"
        "Fix the reported CI failure(s) and/or blocking code review issues by editing files in the current directory.\n"
        "Rules:\n"
        "1. Do NOT run `git commit` or `git push` yourself; only edit files (and run fast local checks if helpful).\n"
        "2. Keep changes minimal, focused, and faithful to the repository's existing style.\n"
        "3. At the end, output a JSON object:\n"
        '{"summary": "Japanese explanation of root cause and fix", '
        '"commit_message": "fix: concise conventional commit message"}\n\n'
        f"Branch: {branch} @ {sha[:7]}\n"
        f"Recent commits:\n{diff_ctx.commit_log}\n\n"
        f"Issues to fix:\n{failure_digest}\n"
    )
    raw = executor(spec, prompt, wt_path, True, timeout)
    parsed = extract_json_object(raw)
    if parsed is not None:
        summary = str(parsed.get("summary") or "").strip() or "隔離 Worktree で修正案を作成しました。"
        commit_msg = str(parsed.get("commit_message") or "").strip() or f"fix({branch}): resolve post-push issues"
        return FixerOutput(summary=summary, commit_message=commit_msg[:120])
    return FixerOutput(
        summary=raw.strip()[:500] or "隔離 Worktree で修正案を作成しました。",
        commit_message=f"fix: resolve post-push CI/review issues on {branch}"[:120],
    )
