"""Data models for normalized Agent Vlog timelines."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ProviderKind = Literal["agy", "claude", "codex", "demo", "unknown"]

EventKind = Literal[
    "user",
    "think",
    "read",
    "edit",
    "command",
    "skill",
    "subagent",
    "test_pass",
    "test_fail",
    "error",
    "reply",
]

EffectType = Literal[
    "none",
    "skill_burst",
    "subagent_summon",
    "error_shake",
    "victory_confetti",
    "warp_think",
    "combo_spark",
]


@dataclass
class VlogEvent:
    """Single normalized event on the Agent Vlog replay timeline."""

    id: int
    t_offset: float  # Seconds elapsed since session start
    duration: float  # Real-world duration in seconds
    actor: str  # "MAIN" or sub-agent label (e.g., "SUB:Researcher")
    is_subagent: bool
    kind: EventKind
    effect: EffectType
    title: str
    caption: str  # Vlog narrator subtitle
    tool_name: str = ""
    target: str = ""  # File path, command, skill name, or role
    detail: str = ""  # Diff, stdout, thinking summary, or reply excerpt
    status: Literal["ok", "warn", "error", "running"] = "ok"
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    timestamp_iso: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "t_offset": self.t_offset,
            "duration": self.duration,
            "actor": self.actor,
            "is_subagent": self.is_subagent,
            "kind": self.kind,
            "effect": self.effect,
            "title": self.title,
            "caption": self.caption,
            "tool_name": self.tool_name,
            "target": self.target,
            "detail": self.detail,
            "status": self.status,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "timestamp_iso": self.timestamp_iso,
        }


@dataclass
class VlogStats:
    """Summary statistics computed for a Vlog timeline."""

    total_real_seconds: float = 0.0
    thinking_seconds: float = 0.0
    tool_seconds: float = 0.0
    event_count: int = 0
    tool_calls: int = 0
    subagent_spawns: int = 0
    skill_triggers: int = 0
    edits: int = 0
    reads: int = 0
    commands: int = 0
    errors: int = 0
    test_passes: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    max_combo: int = 0
    models: list[str] = field(default_factory=list)
    skills_used: list[str] = field(default_factory=list)
    subagent_actors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "total_real_seconds": self.total_real_seconds,
            "thinking_seconds": self.thinking_seconds,
            "tool_seconds": self.tool_seconds,
            "event_count": self.event_count,
            "tool_calls": self.tool_calls,
            "subagent_spawns": self.subagent_spawns,
            "skill_triggers": self.skill_triggers,
            "edits": self.edits,
            "reads": self.reads,
            "commands": self.commands,
            "errors": self.errors,
            "test_passes": self.test_passes,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_cache_read_tokens": self.total_cache_read_tokens,
            "max_combo": self.max_combo,
            "models": list(self.models),
            "skills_used": list(self.skills_used),
            "subagent_actors": list(self.subagent_actors),
        }


@dataclass
class VlogTimeline:
    """Complete normalized Vlog replay payload."""

    title: str
    provider: ProviderKind
    source_path: str
    started_at: str
    default_speed: float = 10.0
    events: list[VlogEvent] = field(default_factory=list)
    stats: VlogStats = field(default_factory=VlogStats)

    def to_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
            "provider": self.provider,
            "source_path": self.source_path,
            "started_at": self.started_at,
            "default_speed": self.default_speed,
            "events": [ev.to_dict() for ev in self.events],
            "stats": self.stats.to_dict(),
        }
