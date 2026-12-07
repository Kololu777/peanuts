"""Trigger condition evaluator and prompt renderer for `hooks.report_hook`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hooks.report_hook.config import PromptConfig, TriggerConfig
from hooks.report_hook.metrics import TurnMetrics

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def build_artifact_target_path(
    artifacts_dir: Path,
    *,
    cwd: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Build a deterministic single-file HTML report path under `artifacts_dir`."""
    ts = (now.astimezone() if now is not None else datetime.now().astimezone()).strftime("%Y%m%d-%H%M%S")
    raw_project = cwd.name if (cwd is not None and cwd.name) else "work"
    slug = _SLUG_RE.sub("-", raw_project.lower()).strip("-") or "work"
    return artifacts_dir / f"{ts}-{slug}-report.html"


def build_session_start_message(artifacts_dir: Path) -> str:
    """Return a concise, React/Web-safe SessionStart rule pointing standalone HTML artifacts to `artifacts_dir`."""
    target = str(artifacts_dir)
    return (
        "[Artifacts Output Rule]\n"
        "- 対象: ユーザー向けの読み物・視覚資料（作業報告書、設計図解、仕組み解説、比較レビュー）を HTML で作るときのみ適用。\n"
        f"- 保存先: 外部 CDN 依存なしの単一自己完結 HTML として `{target}/YYYYMMDD-HHMMSS-<project>-<slug>.html` に直接保存し、保存パスを返答する。\n"
        "- 非対象（絶対に適用しない）: リポジトリのアプリコード（React/Next/Vite/public/index.html 等）、テスト用 HTML、ユーザーが保存先パスを明示したファイル。"
    )


@dataclass(frozen=True)
class EvaluationResult:
    """Outcome of evaluating `TurnMetrics` against `TriggerConfig`."""

    should_fire: bool
    matched_rules: tuple[str, ...]
    unmatched_rules: tuple[str, ...]
    metrics: TurnMetrics
    reason_text: str = ""


class _SafeFormatDict(dict[str, object]):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_prompt(
    prompt_cfg: PromptConfig,
    metrics: TurnMetrics,
    matched_rules: tuple[str, ...],
    *,
    artifacts_dir: Path | None = None,
    artifact_path: Path | None = None,
) -> str:
    """Render the trigger prompt guiding the agent to the configured skill and optional artifact path."""
    values = _SafeFormatDict(
        {
            "skill_name": prompt_cfg.skill_name,
            "summary": metrics.format_summary(),
            "matched_rules": ", ".join(matched_rules) if matched_rules else "manual",
            "duration_seconds": int(round(metrics.duration_seconds)),
            "tool_calls": metrics.tool_calls,
            "assistant_turns": metrics.assistant_turns,
            "changed_files": metrics.changed_files,
            "changed_lines": metrics.changed_lines,
            "artifacts_dir": str(artifacts_dir) if artifacts_dir is not None else "",
            "artifact_path": str(artifact_path) if artifact_path is not None else "",
        }
    )
    rendered = prompt_cfg.template.format_map(values)
    if artifact_path is not None and "{artifact_path}" not in prompt_cfg.template:
        rendered = (
            f"{rendered.rstrip()}\n"
            f"出力先ファイル（外部 CDN 依存なしの単一自己完結 HTML として直接保存）: `{artifact_path}`"
        )
    return rendered


def evaluate_trigger(
    trigger: TriggerConfig,
    prompt_cfg: PromptConfig,
    metrics: TurnMetrics,
    *,
    artifacts_dir: Path | None = None,
    artifact_path: Path | None = None,
) -> EvaluationResult:
    """Evaluate whether the current turn meets the configured trigger thresholds."""
    matched: list[str] = []
    unmatched: list[str] = []

    checks: list[tuple[str, float | int, float | int, str]] = [
        ("duration", metrics.duration_seconds, trigger.min_duration_seconds, "s"),
        ("tool_calls", metrics.tool_calls, trigger.min_tool_calls, ""),
        ("assistant_turns", metrics.assistant_turns, trigger.min_assistant_turns, ""),
        ("changed_files", metrics.changed_files, trigger.min_changed_files, ""),
        ("changed_lines", metrics.changed_lines, trigger.min_changed_lines, ""),
    ]

    active_count = 0
    for name, actual, threshold, unit in checks:
        if threshold <= 0:
            continue
        active_count += 1
        actual_display = int(round(actual)) if unit == "s" else actual
        threshold_display = int(round(threshold)) if unit == "s" else threshold
        if actual >= threshold:
            matched.append(f"{name}={actual_display}{unit}>={threshold_display}{unit}")
        else:
            unmatched.append(f"{name}={actual_display}{unit}<{threshold_display}{unit}")

    if active_count == 0:
        should_fire = False
    elif trigger.mode == "any":
        should_fire = len(matched) > 0
    else:
        should_fire = len(matched) == active_count

    if trigger.require_changes and metrics.changed_files == 0 and metrics.changed_lines == 0:
        should_fire = False
        unmatched.append("require_changes=0<1")

    matched_tuple = tuple(matched)
    unmatched_tuple = tuple(unmatched)
    reason_text = (
        render_prompt(
            prompt_cfg,
            metrics,
            matched_tuple,
            artifacts_dir=artifacts_dir,
            artifact_path=artifact_path,
        )
        if should_fire
        else ""
    )

    return EvaluationResult(
        should_fire=should_fire,
        matched_rules=matched_tuple,
        unmatched_rules=unmatched_tuple,
        metrics=metrics,
        reason_text=reason_text,
    )
