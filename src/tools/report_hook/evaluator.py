"""Trigger condition evaluator and prompt renderer for `tools.report_hook`."""

from __future__ import annotations

from dataclasses import dataclass

from tools.report_hook.config import PromptConfig, TriggerConfig
from tools.report_hook.metrics import TurnMetrics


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
) -> str:
    """Render the trigger prompt guiding the agent to the configured skill."""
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
        }
    )
    return prompt_cfg.template.format_map(values)


def evaluate_trigger(
    trigger: TriggerConfig,
    prompt_cfg: PromptConfig,
    metrics: TurnMetrics,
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

    matched_tuple = tuple(matched)
    unmatched_tuple = tuple(unmatched)
    reason_text = render_prompt(prompt_cfg, metrics, matched_tuple) if should_fire else ""

    return EvaluationResult(
        should_fire=should_fire,
        matched_rules=matched_tuple,
        unmatched_rules=unmatched_tuple,
        metrics=metrics,
        reason_text=reason_text,
    )
