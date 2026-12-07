"""Config validation and fail-closed security policy tests for `skills.local_ci`."""

from __future__ import annotations

import json

import pytest

from skills.local_ci.config import LocalCIConfigError, parse_config_dict
from skills.local_ci.models import (
    GitHubTriggerContext,
    SecurityPolicy,
    evaluate_trigger_security,
)

FULL_SHA = "a" * 40


def _minimal_job() -> dict[str, object]:
    return {"name": "test", "command": ["pytest"]}


def test_parse_valid_docker_config_defaults() -> None:
    cfg = parse_config_dict({"jobs": [_minimal_job()]})
    assert cfg.runner.backend == "docker"
    assert cfg.runner.network == "none"
    assert cfg.runner.read_only_root is True
    assert cfg.security.ignore_forks is True
    assert cfg.security.checkout_mode == "snapshot"
    assert cfg.jobs[0].image == "python:3.12-slim"


def test_rejects_prohibited_backends_act_and_host_and_host_network() -> None:
    with pytest.raises(LocalCIConfigError, match="only permits isolated backends"):
        parse_config_dict({"runner": {"backend": "host"}, "jobs": [_minimal_job()]})

    with pytest.raises(LocalCIConfigError, match="only permits isolated backends"):
        parse_config_dict({"runner": {"backend": "act"}, "jobs": [_minimal_job()]})

    with pytest.raises(LocalCIConfigError, match="only permits isolated backends"):
        parse_config_dict({"jobs": [{"name": "a", "backend": "act", "command": ["true"]}]})

    with pytest.raises(LocalCIConfigError, match="network"):
        parse_config_dict({"runner": {"network": "host"}, "jobs": [_minimal_job()]})


def test_rejects_forbidden_secret_in_pass_env() -> None:
    for secret in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_WEBHOOK_SECRET",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "SSH_AUTH_SOCK",
        "NPM_TOKEN",
    ):
        with pytest.raises(LocalCIConfigError, match="forbids forwarding"):
            parse_config_dict({"jobs": [{"name": "t", "command": ["echo"], "pass_env": [secret]}]})


def test_rejects_unknown_keys_workdir_traversal_bad_image_and_nonfinite_cpus() -> None:
    with pytest.raises(LocalCIConfigError, match="Unknown top-level keys"):
        parse_config_dict({"unknown_section": {}, "jobs": [_minimal_job()]})

    with pytest.raises(LocalCIConfigError, match="workdir"):
        parse_config_dict({"jobs": [{"name": "t", "command": ["echo"], "workdir": "../outside"}]})

    with pytest.raises(LocalCIConfigError, match="Docker image"):
        parse_config_dict({"jobs": [{"name": "t", "image": "--privileged", "command": ["echo"]}]})

    for bad_cpus in ("nan", "inf", "-1", "0"):
        with pytest.raises(LocalCIConfigError, match="cpus"):
            parse_config_dict({"runner": {"cpus": bad_cpus}, "jobs": [_minimal_job()]})


def test_rejects_circular_unknown_and_disabled_job_dependencies() -> None:
    with pytest.raises(LocalCIConfigError, match="Circular job dependency"):
        parse_config_dict(
            {
                "jobs": [
                    {"name": "a", "command": ["true"], "depends_on": ["b"]},
                    {"name": "b", "command": ["true"], "depends_on": ["a"]},
                ]
            }
        )

    with pytest.raises(LocalCIConfigError, match="unknown job"):
        parse_config_dict({"jobs": [{"name": "a", "command": ["true"], "depends_on": ["missing"]}]})

    with pytest.raises(LocalCIConfigError, match="disabled job"):
        parse_config_dict(
            {
                "jobs": [
                    {"name": "pre", "command": ["true"], "enabled": False},
                    {"name": "test", "command": ["true"], "depends_on": ["pre"]},
                ]
            }
        )


def test_vm_backend_validation() -> None:
    with pytest.raises(LocalCIConfigError, match="command_prefix"):
        parse_config_dict({"jobs": [{"name": "v", "backend": "vm", "command": ["pytest"]}]})

    with pytest.raises(LocalCIConfigError, match="--command"):
        parse_config_dict(
            {
                "vm": {"command_prefix": ["gcloud", "compute", "ssh", "ci-vm", "--command"]},
                "jobs": [{"name": "v", "backend": "vm", "command": ["pytest"]}],
            }
        )

    with pytest.raises(LocalCIConfigError, match="remote_workdir"):
        parse_config_dict(
            {
                "vm": {"command_prefix": ["limactl", "shell", "ci", "--"], "remote_workdir": "/tmp/my dir"},
                "jobs": [{"name": "v", "backend": "vm", "command": ["pytest"]}],
            }
        )

    cfg_vm = parse_config_dict(
        {
            "vm": {"command_prefix": ["limactl", "shell", "ci", "--"]},
            "jobs": [{"name": "v", "backend": "vm", "command": ["pytest"]}],
        }
    )
    assert cfg_vm.jobs[0].backend == "vm"


def test_trigger_json_rejects_non_hex_sha_and_invalid_repo() -> None:
    with pytest.raises(ValueError, match="head_sha"):
        GitHubTriggerContext.from_json_text(
            json.dumps({"repository": "Kololu777/peanuts", "head_sha": "--upload-pack=/bin/sh"})
        )
    with pytest.raises(ValueError, match="head_sha"):
        GitHubTriggerContext.from_json_text(
            json.dumps({"repository": "Kololu777/peanuts", "head_sha": "+refs/pull/1/head:refs/heads/main"})
        )
    with pytest.raises(ValueError, match="repository"):
        GitHubTriggerContext.from_json_text(json.dumps({"repository": "../evil/repo", "head_sha": FULL_SHA}))


def test_evaluate_trigger_security_is_fail_closed() -> None:
    ctx = GitHubTriggerContext.from_json_text(
        json.dumps(
            {
                "repository": "Kololu777/peanuts",
                "head_sha": FULL_SHA,
                "pr_number": 42,
                "pr_author": "Kololu777",
                "sender": "Kololu777",
                "author_association": "OWNER",
                "pr_is_fork": False,
            }
        )
    )

    # Empty allowlists -> fail closed
    assert evaluate_trigger_security(SecurityPolicy(), ctx).allowed is False

    strict = SecurityPolicy(
        allowed_authors=("Kololu777",),
        allowed_senders=("Kololu777",),
        allowed_author_associations=("OWNER",),
        allowed_repos=("Kololu777/*",),
        ignore_forks=True,
    )
    assert evaluate_trigger_security(strict, ctx).allowed is True

    # Different author rejected
    other_author = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=FULL_SHA,
        pr_author="attacker",
        sender="Kololu777",
        author_association="OWNER",
        pr_is_fork=False,
    )
    assert evaluate_trigger_security(strict, other_author).allowed is False

    # Fork PR rejected
    fork_pr = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=FULL_SHA,
        pr_author="Kololu777",
        sender="Kololu777",
        author_association="OWNER",
        pr_is_fork=True,
    )
    assert evaluate_trigger_security(strict, fork_pr).allowed is False

    # Unknown fork status also rejected when ignore_forks=True
    unknown_fork = GitHubTriggerContext(
        repository="Kololu777/peanuts",
        head_sha=FULL_SHA,
        pr_author="Kololu777",
        sender="Kololu777",
        author_association="OWNER",
        pr_is_fork=None,
    )
    assert evaluate_trigger_security(strict, unknown_fork).allowed is False

    # F-03: `allowed_senders` alone MUST fail-closed (cannot be verified via PR API)
    senders_only = SecurityPolicy(allowed_senders=("Kololu777",), ignore_forks=True)
    decision_senders = evaluate_trigger_security(senders_only, ctx)
    assert decision_senders.allowed is False
    assert "allowed_senders alone is insufficient" in decision_senders.reason


def test_rejects_dotdot_repo_slug_and_zero_memory() -> None:
    with pytest.raises(ValueError, match="repository"):
        GitHubTriggerContext.from_json_text(json.dumps({"repository": "../..", "head_sha": FULL_SHA}))

    for bad_mem in ("0", "0g", "0m"):
        with pytest.raises(LocalCIConfigError, match="memory limit must be > 0"):
            parse_config_dict({"runner": {"memory": bad_mem}, "jobs": [_minimal_job()]})
