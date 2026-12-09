"""Tests for TOML configuration loading and strict validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from bots.rss.config import ConfigError, load_config, parse_config_dict

EXAMPLE_TOML = Path(__file__).resolve().parents[3] / "src" / "bots" / "rss" / "rss.example.toml"


def test_example_toml_loads_cleanly() -> None:
    cfg = load_config(EXAMPLE_TOML)
    assert cfg.timezone_name == "Asia/Tokyo"
    assert cfg.initial_mode == "seed"
    assert len(cfg.sources) == 3
    assert cfg.sources[0].type == "feed"
    assert cfg.sources[1].type == "cloud_watch"
    assert cfg.sources[1].provider == "claude_cloud"
    assert cfg.sources[2].provider == "codex_cloud"


def test_rejects_unknown_keys() -> None:
    with pytest.raises(ConfigError, match="Unknown top-level"):
        parse_config_dict({"bogus": 1})

    with pytest.raises(ConfigError, match="unknown key"):
        parse_config_dict(
            {
                "sources": [
                    {"name": "s1", "type": "feed", "url": "https://example.com/rss", "extra_field": True},
                ]
            }
        )


def test_rejects_shell_string_in_command_output() -> None:
    with pytest.raises(ConfigError, match="array of strings"):
        parse_config_dict(
            {
                "outputs": [
                    {"name": "bad-cmd", "type": "command", "command": "echo unsafe"},
                ]
            }
        )


def test_cloud_provider_validation() -> None:
    # codex_cloud requires env_id
    with pytest.raises(ConfigError, match="env_id"):
        parse_config_dict(
            {
                "sources": [
                    {
                        "name": "c1",
                        "type": "cloud_watch",
                        "provider": "codex_cloud",
                        "targets": ["https://example.com"],
                    }
                ]
            }
        )

    # claude_cloud requires github_repo or result_feed_url
    with pytest.raises(ConfigError, match="github_repo"):
        parse_config_dict(
            {
                "sources": [
                    {
                        "name": "c2",
                        "type": "cloud_watch",
                        "provider": "claude_cloud",
                    }
                ]
            }
        )

    # output_file path traversal rejected
    with pytest.raises(ConfigError, match="traverse"):
        parse_config_dict(
            {
                "sources": [
                    {
                        "name": "c3",
                        "type": "cloud_watch",
                        "provider": "github_pr",
                        "github_repo": "alice/feeds",
                        "output_file": "../evil.json",
                    }
                ]
            }
        )
