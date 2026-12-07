"""Tests for `bots.github_pr.config` TOML loading and validation (HTTP server only)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from bots.github_pr.config import ConfigError, load_config, parse_config_dict

EXAMPLE_TOML = Path(__file__).resolve().parents[3] / "src" / "bots" / "github_pr" / "github-pr.example.toml"


def test_load_example_config_and_uncommented_allowlist() -> None:
    cfg = load_config(EXAMPLE_TOML)
    assert cfg.server is not None and cfg.server.enabled is True
    assert cfg.server.secret == "${GITHUB_WEBHOOK_SECRET}"
    assert cfg.ignore_forks is True
    assert len(cfg.rules) == 3
    assert cfg.rules[0].name == "pr-lifecycle"
    assert cfg.rules[0].repos == ("Kololu777/peanuts",)
    assert cfg.outputs[0].type == "jsonl"
    assert cfg.outputs[0].path == (EXAMPLE_TOML.parent / "outbox" / "pr-events.jsonl").resolve()

    # Uncommenting the global allowlist lines in the example TOML must parse cleanly at top level!
    text = EXAMPLE_TOML.read_text(encoding="utf-8")
    uncommented = (
        text.replace('# allowed_authors = ["Kololu777"]', 'allowed_authors = ["Kololu777"]')
        .replace('# allowed_senders = ["Kololu777"]', 'allowed_senders = ["Kololu777"]')
        .replace(
            '# allowed_author_associations = ["OWNER", "MEMBER", "COLLABORATOR"]',
            'allowed_author_associations = ["OWNER", "MEMBER", "COLLABORATOR"]',
        )
    )
    cfg2 = parse_config_dict(tomllib.loads(uncommented), base_dir=EXAMPLE_TOML.parent)
    assert cfg2.allowed_authors == ("kololu777",)
    assert cfg2.allowed_senders == ("kololu777",)
    assert cfg2.allowed_author_associations == ("OWNER", "MEMBER", "COLLABORATOR")


def test_relay_section_is_explicitly_prohibited() -> None:
    with pytest.raises(ConfigError, match="SSE relay"):
        parse_config_dict(
            {
                "relay": {"enabled": True, "url": "https://smee.io/example-channel"},
                "rules": [{"name": "watch", "repos": ["octocat/*"]}],
            }
        )


def test_requires_enabled_http_server() -> None:
    with pytest.raises(ConfigError, match=r"\[server\] must be configured"):
        parse_config_dict({"rules": [{"name": "r1", "repos": ["a/b"]}]})

    with pytest.raises(ConfigError, match=r"\[server\] must be configured"):
        parse_config_dict({"server": {"enabled": False}})


def test_requires_secret_for_command_rules_and_non_loopback_hosts() -> None:
    with pytest.raises(ConfigError, match=r"\[server\]\.secret is required"):
        parse_config_dict(
            {
                "server": {"enabled": True},
                "rules": [{"name": "r1", "repos": ["a/b"], "command": ["echo", "hi"]}],
            }
        )

    with pytest.raises(ConfigError, match=r"non-loopback"):
        parse_config_dict(
            {
                "server": {"enabled": True, "host": "0.0.0.0"},
                "rules": [{"name": "r1", "repos": ["a/b"]}],
            }
        )

    # Explicit opt-in with allow_unsigned = true works for local routing-only testing (no host command)
    cfg_opt = parse_config_dict(
        {
            "server": {"enabled": True, "allow_unsigned": True},
            "rules": [{"name": "r1", "repos": ["a/b"]}],
        }
    )
    assert cfg_opt.server is not None and cfg_opt.server.allow_unsigned is True

    # F-09: allow_unsigned = true MUST be rejected when any rule executes a host command!
    with pytest.raises(ConfigError, match="allow_unsigned = true is prohibited"):
        parse_config_dict(
            {
                "server": {"enabled": True, "allow_unsigned": True},
                "rules": [{"name": "r1", "repos": ["a/b"], "senders": ["alice"], "command": ["echo", "hi"]}],
            }
        )


def test_rejects_unknown_keys() -> None:
    with pytest.raises(ConfigError, match="Unknown top-level"):
        parse_config_dict({"server": {"enabled": True}, "unknown_key": 1})

    with pytest.raises(ConfigError, match=r"\[server\] has unknown keys"):
        parse_config_dict({"server": {"enabled": True, "bogus": 1}})

    with pytest.raises(ConfigError, match="has unknown keys"):
        parse_config_dict(
            {
                "server": {"enabled": True},
                "rules": [{"name": "r1", "repos": ["a/b"], "bogus": True}],
            }
        )


@pytest.mark.parametrize(
    ("bad_rule", "pattern"),
    [
        ({"name": "../escape", "repos": ["a/b"]}, "must match"),
        ({"name": "r1", "repos": []}, "must not be empty"),
        ({"name": "r1", "repos": ["invalid-no-slash"]}, "owner/repo"),
        ({"name": "r1", "repos": ["a/b/c"]}, "owner/repo"),
        ({"name": "r1", "repos": ["a/b"], "events": ["push"]}, "unsupported GitHub event"),
        ({"name": "r1", "repos": ["a/b"], "concurrency": "invalid"}, "concurrency"),
        ({"name": "r1", "repos": ["a/b"], "timeout_seconds": 0}, "positive number"),
        ({"name": "r1", "repos": ["a/b"], "command": "echo {pr_title}"}, "shell injection risk"),
        ({"name": "r1", "repos": ["a/b"], "author_associations": ["SUPERUSER"]}, "invalid author_associations"),
    ],
)
def test_rule_validation_errors(bad_rule: dict[str, object], pattern: str) -> None:
    with pytest.raises(ConfigError, match=pattern):
        parse_config_dict({"server": {"enabled": True, "secret": "s"}, "rules": [bad_rule]})


def test_shell_command_allows_env_vars_and_array_allows_placeholders() -> None:
    cfg = parse_config_dict(
        {
            "server": {"enabled": True, "secret": "${GITHUB_WEBHOOK_SECRET}"},
            "allowed_authors": ["Kololu777"],
            "allowed_senders": ["Kololu777"],
            "allowed_author_associations": ["owner", "collaborator"],
            "ignore_forks": True,
            "rules": [
                {
                    "name": "array-placeholders",
                    "repos": ["Kololu777/sakuramoti2"],
                    "command": ["echo", "{pr_title}"],
                },
                {
                    "name": "shell-env-only",
                    "repos": ["Kololu777/sakuramoti2"],
                    "senders": ["Kololu777"],
                    "ignore_forks": True,
                    "author_associations": ["OWNER"],
                    "command": 'echo "$GITHUB_PR_TITLE"',
                },
            ],
        }
    )
    assert cfg.allowed_authors == ("kololu777",)
    assert cfg.allowed_senders == ("kololu777",)
    assert cfg.allowed_author_associations == ("OWNER", "COLLABORATOR")
    assert cfg.ignore_forks is True
    assert cfg.rules[1].senders == ("kololu777",)
    assert cfg.rules[1].author_associations == ("OWNER",)
    assert cfg.rules[1].ignore_forks is True


def test_duplicate_rule_name_rejected() -> None:
    with pytest.raises(ConfigError, match="Duplicate rule name"):
        parse_config_dict(
            {
                "server": {"enabled": True},
                "rules": [
                    {"name": "dup", "repos": ["a/b"]},
                    {"name": "dup", "repos": ["c/d"]},
                ],
            }
        )


def test_load_config_resolves_relative_paths(tmp_path: Path) -> None:
    cfg_file = tmp_path / "github-pr.toml"
    cfg_file.write_text(
        """
[server]
enabled = true
secret = "${GITHUB_WEBHOOK_SECRET}"

[[outputs]]
type = "jsonl"
path = "./logs/events.jsonl"

[[rules]]
name = "r1"
repos = ["owner/repo"]
cwd = "./workdir"
command = ["echo", "hi"]
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.outputs[0].path == (tmp_path / "logs" / "events.jsonl").resolve()
    assert cfg.rules[0].cwd == (tmp_path / "workdir").resolve()
