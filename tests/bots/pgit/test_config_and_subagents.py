"""Unit tests for `bots.pgit.config` and `bots.pgit.subagents`."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from bots.pgit.config import (
    ConfigError,
    LLMSpec,
    ProviderName,
    load_or_default_config,
    parse_config_dict,
    parse_llm_spec,
)
from bots.pgit.subagents import (
    build_subagent_command,
    discover_agy_models,
    extract_agent_text,
    extract_json_object,
    resolve_model_name,
    resolve_provider,
)


def test_zero_config_defaults_to_safe_messenger_role(tmp_path: Path) -> None:
    cfg = load_or_default_config(environ={"XDG_CONFIG_HOME": str(tmp_path / "empty-xdg")})
    pol = cfg.resolve_policy(github_repo="Kololu777/peanuts")
    assert pol.enabled is True
    assert pol.role == "messenger"
    assert pol.on_ci_fail == "report"
    assert pol.on_review == "report"
    assert pol.pr == "auto"
    assert pol.review_by == ("github", "local")


def test_parse_llm_spec_shorthand_and_table() -> None:
    s1 = parse_llm_spec("agy/carbon@high")
    assert s1 == LLMSpec(provider="agy", model="carbon", effort="high")
    assert s1.to_shorthand() == "agy/carbon@high"

    s2 = parse_llm_spec("agy@low")
    assert s2 == LLMSpec(provider="agy", model=None, effort="low")
    assert s2.to_shorthand() == "agy@low"

    s3 = parse_llm_spec("codex/gpt-5.6-sol@xhigh")
    assert s3 == LLMSpec(provider="codex", model="gpt-5.6-sol", effort="xhigh")

    s4 = parse_llm_spec(
        {
            "provider": "claude",
            "model": "claude-sonnet@20260501",
            "effort": "medium",
            "extra_args": ["--max-turns", "4"],
        }
    )
    assert s4.provider == "claude"
    assert s4.model == "claude-sonnet@20260501"
    assert s4.effort == "medium"
    assert s4.extra_args == ("--max-turns", "4")

    with pytest.raises(ConfigError):
        parse_llm_spec("agy@invalid_effort")


def test_role_presets_task_tiering_and_repo_overrides() -> None:
    raw = tomllib.loads(
        """
        role = "copilot"
        llm  = "agy/neon@medium"

        [llm_tasks]
        summary = "agy/hydrogen@low"
        review  = "codex@high"
        fix     = "agy/carbon@high"

        [[repos]]
        match = "Kololu777/sandbox-*"
        role = "autopilot"
        llm  = "codex@xhigh"
        """
    )
    cfg = parse_config_dict(raw)

    base_pol = cfg.resolve_policy(github_repo="Kololu777/peanuts")
    assert base_pol.role == "copilot"
    assert base_pol.on_ci_fail == "patch"
    assert base_pol.on_review == "patch"
    assert base_pol.llm_for("summary").to_shorthand() == "agy/hydrogen@low"
    assert base_pol.llm_for("review").to_shorthand() == "codex@high"
    assert base_pol.llm_for("fix").to_shorthand() == "agy/carbon@high"

    sb_pol = cfg.resolve_policy(github_repo="Kololu777/sandbox-exp")
    assert sb_pol.role == "autopilot"
    assert sb_pol.on_ci_fail == "autofix"
    assert sb_pol.on_review == "autofix"
    assert sb_pol.llm.to_shorthand() == "codex@xhigh"


def test_unknown_config_key_rejected() -> None:
    with pytest.raises(ConfigError, match="Unknown keys"):
        parse_config_dict({"role": "messenger", "typo_key": True})


def test_3cli_command_dialect_translation_and_dynamic_agy_models() -> None:
    sample_agy_stdout = (
        "Available models:\n"
        "- gemini-4-carbon-medium\n"
        "- gemini-4-carbon-high\n"
        "- gemini-4-neon-medium\n"
        "- gemini-4-hydrogen-low\n"
    )
    slugs = discover_agy_models("agy", runner=lambda _cmd, _cwd, _t: (0, sample_agy_stdout, ""))
    assert slugs == (
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-4-neon-medium",
        "gemini-4-hydrogen-low",
    )
    assert resolve_model_name("agy", "carbon", effort="high", agy_models=slugs) == "gemini-4-carbon-high"
    assert resolve_model_name("agy", "hydrogen", effort="low", agy_models=slugs) == "gemini-4-hydrogen-low"
    # Future unknown model passes straight through without code changes
    assert resolve_model_name("agy", "gemini-5.0-xenon", agy_models=slugs) == "gemini-5.0-xenon"
    assert resolve_model_name("agy", None, agy_models=slugs) is None

    agy_cmd = build_subagent_command(
        parse_llm_spec("agy/carbon@xhigh"),
        resolved_provider="agy",
        resolved_model="gemini-4-carbon-high",
        prompt="hello",
        writable=True,
        binary="/usr/bin/agy",
    )
    assert "--dangerously-skip-permissions" in agy_cmd
    assert ["--model", "gemini-4-carbon-high"] == agy_cmd[agy_cmd.index("--model") : agy_cmd.index("--model") + 2]
    assert ["--effort", "xhigh"] == agy_cmd[agy_cmd.index("--effort") : agy_cmd.index("--effort") + 2]

    agy_ro = build_subagent_command(
        parse_llm_spec("agy@low"),
        resolved_provider="agy",
        resolved_model=None,
        prompt="summarize",
        writable=False,
        binary="/usr/bin/agy",
    )
    assert ["--mode", "plan"] == agy_ro[agy_ro.index("--mode") : agy_ro.index("--mode") + 2]

    codex_cmd = build_subagent_command(
        parse_llm_spec("codex/gpt-5.6-sol@high"),
        resolved_provider="codex",
        resolved_model="gpt-5.6-sol",
        prompt="review this",
        writable=False,
        binary="/usr/bin/codex",
    )
    assert codex_cmd[:5] == ["/usr/bin/codex", "exec", "--sandbox", "read-only", "--json"]
    assert "-m" in codex_cmd and "gpt-5.6-sol" in codex_cmd
    assert 'model_reasoning_effort="high"' in codex_cmd
    assert codex_cmd[-1] == "review this"

    claude_cmd = build_subagent_command(
        parse_llm_spec("claude/opus@max"),
        resolved_provider="claude",
        resolved_model="opus",
        prompt="summarize",
        writable=False,
        binary="/usr/bin/claude",
    )
    assert "--permission-mode" in claude_cmd and "plan" in claude_cmd
    assert "--model" in claude_cmd and "opus" in claude_cmd
    assert "--effort" in claude_cmd and "max" in claude_cmd


def test_resolve_provider_inherit_and_extract_outputs() -> None:
    avail: dict[ProviderName, str | None] = {"codex": "/bin/codex", "agy": "/bin/agy", "claude": None}
    assert resolve_provider("inherit", caller_provider="agy", available=avail) == "agy"
    assert resolve_provider("inherit", caller_provider="claude", available=avail) == "codex"

    codex_out = '{"type":"thread.started","thread_id":"t1"}\n{"type":"item.completed","item":{"type":"agent_message","text":"```json\\n{\\"verdict\\": \\"approve\\"}\\n```"}}\n'
    txt = extract_agent_text("codex", codex_out)
    assert extract_json_object(txt) == {"verdict": "approve"}

    agy_out = '{"event":"response_delta","text_delta":"{\\"title\\": \\"feat: x\\","}\n{"event":"response_delta","text_delta":" \\"body\\": \\"ok\\"}"}\n'
    assert extract_json_object(extract_agent_text("agy", agy_out)) == {"title": "feat: x", "body": "ok"}
