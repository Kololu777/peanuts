"""Board configuration, starter presets and atomic initialization."""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from canban.backend.errors import ConfigError, StageNotFoundError

PresetName = Literal["review", "design"]
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]*")
_CATEGORIES = {"backlog", "waiting", "active", "done", "cancelled"}


@dataclass(frozen=True)
class BoardConfig:
    id: str = "default"
    title: str = "Peanuts Canban"
    card_prefix: str = "CAN"
    allow_any_transition: bool = True


@dataclass(frozen=True)
class StageConfig:
    id: str
    label: str
    category: str
    color: str = "#64748b"
    wip_limit: int = 0
    transitions: tuple[str, ...] = ()
    renamed_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class UIConfig:
    theme: str = "dark"
    code_theme: str = "github-dark"
    diff_mode: str = "split"
    custom_plugin: str = ""
    detail_iframe_url: str = ""


@dataclass(frozen=True)
class CanbanConfig:
    schema_version: int
    board: BoardConfig
    stages: tuple[StageConfig, ...]
    ui: UIConfig

    def stage(self, stage_id: str) -> StageConfig:
        for stage in self.stages:
            if stage.id == stage_id:
                return stage
        raise StageNotFoundError(f"Unknown stage {stage_id!r}", stage_id=stage_id)


def _table(raw: Any, name: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be a TOML table")
    unknown = raw.keys() - allowed
    if unknown:
        raise ConfigError(f"Unknown keys in {name}: {', '.join(sorted(unknown))}")
    return raw


def _section(raw: Any, cls: type[BoardConfig | StageConfig | UIConfig]) -> dict[str, Any]:
    data = _table(raw, cls.__name__, {f.name for f in fields(cls)})
    for key, value in data.items():
        if key in ("transitions", "renamed_from"):
            if not isinstance(value, list) or not all(isinstance(v, str) and _SLUG.fullmatch(v) for v in value):
                raise ConfigError(f"{key} must be an array of stage IDs")
            data[key] = tuple(value)
        elif key == "wip_limit":
            if type(value) is not int or value < 0:
                raise ConfigError("wip_limit must be a non-negative integer")
        elif key == "allow_any_transition":
            if not isinstance(value, bool):
                raise ConfigError(f"{key} must be a boolean")
        elif not isinstance(value, str):
            raise ConfigError(f"{key} must be a string")
    return data


def load_config(path: Path) -> CanbanConfig:
    """Load a canban.toml file and validate all stage references."""
    try:
        with path.open("rb") as source:
            raw = tomllib.load(source)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from exc

    _table(raw, "root", {"schema_version", "board", "stages", "ui"})
    version = raw.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ConfigError("schema_version must be 1")
    board = BoardConfig(**_section(raw.get("board", {}), BoardConfig))
    if not board.card_prefix.strip():
        raise ConfigError("card_prefix must be non-empty")
    ui = UIConfig(**_section(raw.get("ui", {}), UIConfig))
    if ui.theme not in {"dark", "light", "system"} or ui.diff_mode not in {"split", "unified"}:
        raise ConfigError("Unknown UI theme or diff_mode")

    items = raw.get("stages")
    if not isinstance(items, list) or not items:
        raise ConfigError("At least one [[stages]] table is required")
    stages: list[StageConfig] = []
    ids: set[str] = set()
    aliases: set[str] = set()
    for item in items:
        data = _section(item, StageConfig)
        if not {"id", "label", "category"} <= data.keys():
            raise ConfigError("Each stage requires id, label and category")
        stage = StageConfig(**data)
        if not _SLUG.fullmatch(stage.id) or stage.id in ids:
            raise ConfigError(f"Invalid or duplicate stage ID {stage.id!r}")
        if stage.category not in _CATEGORIES:
            raise ConfigError(f"Unknown stage category {stage.category!r}")
        for alias in stage.renamed_from:
            if alias in aliases:
                raise ConfigError(f"Duplicate renamed_from ID {alias!r}")
            aliases.add(alias)
        ids.add(stage.id)
        stages.append(stage)
    if ids & aliases:
        raise ConfigError("renamed_from collides with an active stage ID")
    for stage in stages:
        if not board.allow_any_transition and set(stage.transitions) - ids:
            raise ConfigError(f"Unknown transition target for {stage.id!r}")
    return CanbanConfig(version, board, tuple(stages), ui)


_PRESETS = {
    "review": (("in_progress", "作業中"), ("review", "レビュー")),
    "design": (("consulting", "相談中"), ("designing", "設計中"), ("implementing", "実装")),
}


def render_preset_toml(preset: PresetName = "review", board_id: str | None = None, title: str | None = None) -> str:
    if preset not in _PRESETS:
        raise ConfigError(f"Unknown preset {preset!r}")
    lines = [
        "schema_version = 1",
        "",
        "[board]",
        f"id = {json.dumps(board_id if board_id is not None else 'default', ensure_ascii=False)}",
        f"title = {json.dumps(title if title is not None else 'Peanuts Canban', ensure_ascii=False)}",
        'card_prefix = "CAN"',
        "allow_any_transition = true",
    ]
    stages = (("waiting", "待ち"), *_PRESETS[preset], ("done", "完了"))
    for i, (stage_id, label) in enumerate(stages):
        category = {"waiting": "backlog", "done": "done"}.get(stage_id, "active")
        targets = [stages[i + 1][0]] if i + 1 < len(stages) else []
        lines.extend(
            [
                "",
                "[[stages]]",
                f'id = "{stage_id}"',
                f'label = "{label}"',
                f'category = "{category}"',
                "wip_limit = 0",
                f"transitions = {json.dumps(targets)}",
            ]
        )
    lines.extend(
        [
            "",
            "[ui]",
            'theme = "dark"',
            'code_theme = "github-dark"',
            'diff_mode = "split"',
            'custom_plugin = ""',
            'detail_iframe_url = ""',
            "",
        ]
    )
    return "\n".join(lines)


def init_save_path(
    save_path: Path, *, preset: PresetName = "review", overwrite_config: bool = False
) -> tuple[CanbanConfig, Path, Path]:
    from canban.backend.store import CanbanStore

    save_path.mkdir(parents=True, exist_ok=True)
    path = save_path / "canban.toml"
    if overwrite_config or not path.exists():
        content = render_preset_toml(preset)
        tmp = NamedTemporaryFile(dir=save_path, delete=False)
        tmp_path = Path(tmp.name)
        try:
            with tmp:
                tmp.write(content.encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            if overwrite_config:
                os.replace(tmp_path, path)
            else:
                # A concurrent init may already have published its complete file.
                try:
                    os.link(tmp_path, path)
                except FileExistsError:
                    pass
        finally:
            tmp_path.unlink(missing_ok=True)
    with CanbanStore(save_path) as store:
        return store.config, path, store.db_path
