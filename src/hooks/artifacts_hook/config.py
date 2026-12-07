"""TOML configuration loader for `hooks.artifacts_hook` (stdlib only)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ARTIFACTS_DIR = "~/.local/share/peanuts-artifacts/artifacts"

_VALID_TOP_KEYS = frozenset({"enabled", "dir", "template", "artifacts"})
_VALID_NESTED_KEYS = frozenset({"enabled", "dir", "template"})


class ConfigError(ValueError):
    """Raised when an `artifacts.toml` configuration file is invalid."""


def _resolve_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded


@dataclass(frozen=True)
class ArtifactsHookConfig:
    """Configuration for `hooks.artifacts_hook`."""

    enabled: bool = True
    dir: Path | None = None
    template: str | None = None
    source_path: Path | None = None


def build_default_message(artifacts_dir: Path) -> str:
    """Return a concise, React/Web-safe SessionStart rule pointing standalone HTML artifacts to `artifacts_dir`."""
    target = str(artifacts_dir)
    return (
        "[Artifacts Output Rule]\n"
        "- 対象: ユーザー向けの読み物・視覚資料（作業報告書、設計図解、仕組み解説、比較レビュー）を HTML で作るときのみ適用。\n"
        f"- 保存先: 外部 CDN 依存なしの単一自己完結 HTML として `{target}/YYYYMMDD-HHMMSS-<project>-<slug>.html` に直接保存し、保存パスを返答する。\n"
        "- 非対象（絶対に適用しない）: リポジトリのアプリコード（React/Next/Vite/public/index.html 等）、テスト用 HTML、ユーザーが保存先パスを明示したファイル。"
    )


def render_message(cfg: ArtifactsHookConfig) -> str | None:
    """Render the SessionStart message, or `None` when disabled or `dir` is unset."""
    if not cfg.enabled or cfg.dir is None:
        return None
    if cfg.template is not None:
        return cfg.template.replace("{artifacts_dir}", str(cfg.dir))
    return build_default_message(cfg.dir)


def parse_config_dict(
    data: dict[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> ArtifactsHookConfig:
    """Validate a raw parsed TOML dict into an `ArtifactsHookConfig`."""
    unknown_top = set(data.keys()) - _VALID_TOP_KEYS
    if unknown_top:
        raise ConfigError(f"Unknown keys in artifacts config: {sorted(unknown_top)}")

    source: dict[str, object]
    if "artifacts" in data:
        nested = data["artifacts"]
        if not isinstance(nested, dict):
            raise ConfigError("'artifacts' must be a table ([artifacts])")
        unknown_nested = set(nested.keys()) - _VALID_NESTED_KEYS
        if unknown_nested:
            raise ConfigError(f"[artifacts] has unknown keys: {sorted(unknown_nested)}")
        source = {**nested}
        if "enabled" in data and "enabled" not in source:
            source["enabled"] = data["enabled"]
    else:
        source = data

    raw_enabled = source.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raise ConfigError("'enabled' must be a boolean")

    raw_dir = source.get("dir", "")
    if raw_dir is None:
        raw_dir = ""
    if not isinstance(raw_dir, str):
        raise ConfigError("'dir' must be a string")
    artifacts_dir = _resolve_path(raw_dir.strip(), base_dir) if raw_dir.strip() else None

    raw_template = source.get("template")
    if raw_template is not None:
        if not isinstance(raw_template, str) or not raw_template.strip():
            raise ConfigError("'template' must be a non-empty string when provided")
        template: str | None = raw_template
    else:
        template = None

    return ArtifactsHookConfig(
        enabled=raw_enabled,
        dir=artifacts_dir,
        template=template,
        source_path=source_path,
    )


def load_config(path: Path) -> ArtifactsHookConfig:
    """Load and validate an `artifacts.toml` file from disk."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ConfigError(f"Artifacts config file not found: {resolved}")
    try:
        data = tomllib.loads(resolved.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse artifacts config {resolved}: {exc}") from exc
    return parse_config_dict(data, base_dir=resolved.parent, source_path=resolved)
