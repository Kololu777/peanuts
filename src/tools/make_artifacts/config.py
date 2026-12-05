"""Configuration and path resolution for the standalone make-artifacts tool (stdlib only)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ARTIFACTS_DIR = "~/.local/share/peanuts-artifacts"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_SITE_TITLE = "Peanuts Artifacts"

ENV_ARTIFACTS_DIR = "PEANUTS_ARTIFACTS_DIR"
ENV_ARTIFACTS_CONFIG = "PEANUTS_ARTIFACTS_CONFIG"
ENV_ARTIFACTS_URL = "PEANUTS_ARTIFACTS_URL"


class ArtifactsConfigError(ValueError):
    """Raised when make-artifacts configuration or arguments are invalid."""


@dataclass(frozen=True)
class ArtifactsConfig:
    """Resolved settings for the centralized artifacts store and viewer."""

    artifacts_dir: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    public_url: str | None = None
    site_title: str = DEFAULT_SITE_TITLE
    default_project: str | None = None
    source_path: Path | None = None

    @property
    def base_url(self) -> str:
        """Return the base URL used to link to the viewer and direct HTML files."""
        if self.public_url:
            return self.public_url.rstrip("/")
        display_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{display_host}:{self.port}"

    def viewer_url(self, artifact_id: str | None = None) -> str:
        """Return the gallery/viewer URL, optionally focusing a specific artifact."""
        if artifact_id:
            return f"{self.base_url}/#artifact={artifact_id}"
        return f"{self.base_url}/"

    def direct_url(self, artifact_id: str) -> str:
        """Return the standalone direct HTML URL for an artifact (ideal for Scope/browser)."""
        return f"{self.base_url}/artifacts/{artifact_id}.html"


def contract_home_path(path: Path) -> str:
    """Display a path with `~` when located inside the current user's home directory."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        return str(resolved)
    return "~" if str(rel) == "." else f"~/{rel.as_posix()}"


def _expand_path(raw: str, base_dir: Path | None) -> Path:
    expanded = Path(raw).expanduser()
    if base_dir is not None and not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded.resolve()


def load_toml_config(path: Path) -> dict[str, object]:
    """Load and validate basic structure of a make-artifacts TOML config file."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ArtifactsConfigError(f"Config file not found: {resolved}")
    try:
        raw_text = resolved.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ArtifactsConfigError(f"Failed to read config {resolved}: {exc}") from exc
    if not isinstance(data, dict):
        raise ArtifactsConfigError(f"Config root must be a TOML table: {resolved}")
    return {str(k): v for k, v in data.items()}


def resolve_config(
    *,
    artifacts_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
    public_url: str | None = None,
    site_title: str | None = None,
) -> ArtifactsConfig:
    """Resolve configuration from CLI args > env vars > optional TOML config > defaults."""
    raw_cfg_path = config_path or os.environ.get(ENV_ARTIFACTS_CONFIG)
    cfg_file: Path | None = None
    toml_data: dict[str, object] = {}

    if raw_cfg_path:
        cfg_file = Path(raw_cfg_path).expanduser().resolve()
        toml_data = load_toml_config(cfg_file)

    base_dir = cfg_file.parent if cfg_file is not None else None

    # artifacts_dir precedence: CLI arg > env var > TOML > default
    raw_dir: str | Path | None = artifacts_dir
    if raw_dir is None:
        env_dir = os.environ.get(ENV_ARTIFACTS_DIR)
        if env_dir and env_dir.strip():
            raw_dir = env_dir.strip()
    if raw_dir is None:
        toml_dir = toml_data.get("artifacts_dir")
        if isinstance(toml_dir, str) and toml_dir.strip():
            raw_dir = toml_dir.strip()
    if raw_dir is None:
        raw_dir = DEFAULT_ARTIFACTS_DIR

    resolved_dir = _expand_path(
        str(raw_dir), base_dir if artifacts_dir is None and not os.environ.get(ENV_ARTIFACTS_DIR) else None
    )

    # server table in TOML
    server_tbl = toml_data.get("server")
    server_dict: dict[str, object] = server_tbl if isinstance(server_tbl, dict) else {}

    resolved_host = host
    if resolved_host is None:
        toml_host = server_dict.get("host")
        resolved_host = toml_host.strip() if isinstance(toml_host, str) and toml_host.strip() else DEFAULT_HOST

    resolved_port = port
    if resolved_port is None:
        toml_port = server_dict.get("port")
        if isinstance(toml_port, int) and not isinstance(toml_port, bool):
            resolved_port = toml_port
        else:
            resolved_port = DEFAULT_PORT
    if not (1 <= resolved_port <= 65535):
        raise ArtifactsConfigError(f"Port must be between 1 and 65535, got {resolved_port}")

    resolved_public_url = public_url
    if resolved_public_url is None:
        env_url = os.environ.get(ENV_ARTIFACTS_URL)
        if env_url and env_url.strip():
            resolved_public_url = env_url.strip()
    if resolved_public_url is None:
        toml_url = server_dict.get("public_url")
        if isinstance(toml_url, str) and toml_url.strip():
            resolved_public_url = toml_url.strip()

    resolved_title = site_title
    if resolved_title is None:
        toml_title = toml_data.get("site_title")
        resolved_title = (
            toml_title.strip() if isinstance(toml_title, str) and toml_title.strip() else DEFAULT_SITE_TITLE
        )

    toml_default_project = toml_data.get("default_project")
    default_project = (
        toml_default_project.strip() if isinstance(toml_default_project, str) and toml_default_project.strip() else None
    )

    return ArtifactsConfig(
        artifacts_dir=resolved_dir,
        host=resolved_host,
        port=resolved_port,
        public_url=resolved_public_url.rstrip("/") if resolved_public_url else None,
        site_title=resolved_title,
        default_project=default_project,
        source_path=cfg_file,
    )


def render_example_toml(cfg: ArtifactsConfig) -> str:
    """Render a starter TOML config file."""
    dir_display = contract_home_path(cfg.artifacts_dir)
    public_url_line = (
        f'public_url = "{cfg.public_url}"' if cfg.public_url else '# public_url = "https://artifacts.example.com"'
    )
    return (
        "# Peanuts standalone make-artifacts configuration\n"
        "# Viewer:  peanuts-tool-make-artifacts serve\n"
        "# Guide:   peanuts-tool-make-artifacts guide\n\n"
        f'artifacts_dir = "{dir_display}"\n'
        f'site_title = "{cfg.site_title}"\n'
        '# default_project = "my-workspace"\n\n'
        "[server]\n"
        f'host = "{cfg.host}"\n'
        f"port = {cfg.port}\n"
        f"{public_url_line}\n"
    )
