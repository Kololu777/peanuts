"""Tests for evaluator modes, provider guards, cooldowns, and one-shot printer test pipeline."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hooks.report_hook.config import ArtifactsConfig, PromptConfig, ReportHookConfig, StateConfig, TriggerConfig
from hooks.report_hook.evaluator import evaluate_trigger
from hooks.report_hook.metrics import TurnMetrics
from hooks.report_hook.printer_test import run_hook_pipeline, run_offline_printer_tests, run_session_start_pipeline
from hooks.report_hook.state import arm_printer_test, read_decision_log, read_test_receipt


def test_evaluate_any_vs_all_modes() -> None:
    prompt = PromptConfig(skill_name="my-report-skill")
    metrics = TurnMetrics(duration_seconds=400.0, tool_calls=3, changed_files=1, changed_lines=20)

    trigger_any = TriggerConfig(
        mode="any",
        min_duration_seconds=300.0,
        min_tool_calls=15,
        min_changed_files=4,
        min_changed_lines=150,
    )
    res_any = evaluate_trigger(trigger_any, prompt, metrics)
    assert res_any.should_fire is True
    assert res_any.matched_rules == ("duration=400s>=300s",)
    assert "my-report-skill" in res_any.reason_text

    trigger_all = TriggerConfig(
        mode="all",
        min_duration_seconds=300.0,
        min_tool_calls=15,
        min_changed_files=0,
        min_changed_lines=0,
    )
    res_all = evaluate_trigger(trigger_all, prompt, metrics)
    assert res_all.should_fire is False
    assert res_all.matched_rules == ("duration=400s>=300s",)


def test_pipeline_agy_guards_and_cooldown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    transcript = tmp_path / "agy.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "created_at": (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": now.isoformat().replace("+00:00", "Z"),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any",
            min_duration_seconds=300.0,
            min_tool_calls=0,
            min_changed_files=0,
            min_changed_lines=0,
            cooldown_seconds=120.0,
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=tmp_path / "state", log_decisions=True),
    )

    base_payload: dict[str, object] = {
        "conversationId": "conv-1",
        "transcriptPath": str(transcript),
        "cwd": str(tmp_path),
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
    }

    # First call fires with decision="continue"
    out1 = run_hook_pipeline(cfg, base_payload, provider="agy", now=now)
    assert out1["decision"] == "continue"
    assert "report-skill" in str(out1["reason"])

    # Per-turn anti-loop guard stops immediately even if CLI omits continuationActive=True!
    out_same_turn = run_hook_pipeline(cfg, base_payload, provider="agy", now=now + timedelta(seconds=5))
    assert out_same_turn == {}

    # Explicit loop guard stops immediately
    out_loop = run_hook_pipeline(cfg, {**base_payload, "continuationActive": True}, provider="agy", now=now)
    assert out_loop == {}

    # Canceled turn never fires
    out_cancel = run_hook_pipeline(cfg, {**base_payload, "terminationReason": "USER_CANCELED"}, provider="agy", now=now)
    assert out_cancel == {}

    # Start a new user turn within cooldown -> suppressed by cooldown
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": (now - timedelta(seconds=500)).isoformat().replace("+00:00", "Z"),
                }
            )
            + "\n"
        )
    out_cool = run_hook_pipeline(cfg, base_payload, provider="agy", now=now + timedelta(seconds=30))
    assert out_cool == {}

    # After cooldown expires on a new user turn, it fires again
    out_after = run_hook_pipeline(cfg, base_payload, provider="agy", now=now + timedelta(seconds=130))
    assert out_after["decision"] == "continue"

    history = read_decision_log(tmp_path / "state")
    assert len(history) == 6


def test_armed_printer_test_fires_once_and_records_receipt(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    state_dir = tmp_path / "state"
    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            min_duration_seconds=9999.0, min_tool_calls=9999, min_changed_files=999, min_changed_lines=9999
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=state_dir, log_decisions=True),
    )

    armed = arm_printer_test(state_dir, provider="claude", ttl_seconds=60.0, now=now)

    # Wrong provider does NOT consume an arm scoped to "claude"
    agy_out = run_hook_pipeline(
        cfg,
        {
            "conversationId": "c1",
            "cwd": str(tmp_path),
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        },
        provider="agy",
        now=now,
    )
    assert agy_out == {}

    # Matching provider fires with decision="block" and writes receipt
    claude_out = run_hook_pipeline(
        cfg,
        {"session_id": "s1", "cwd": str(tmp_path), "stop_hook_active": False},
        provider="claude",
        now=now,
    )
    assert claude_out["decision"] == "block"
    assert armed.test_id in str(claude_out["reason"])

    receipt = read_test_receipt(state_dir)
    assert receipt is not None
    assert receipt.test_id == armed.test_id
    assert receipt.provider == "claude"
    assert receipt.decision == "block"

    # Second call does NOT fire because arm was one-shot
    second = run_hook_pipeline(
        cfg,
        {"session_id": "s1", "cwd": str(tmp_path), "stop_hook_active": False},
        provider="claude",
        now=now,
    )
    assert second == {}


def test_offline_printer_tests_pass_for_all_three_providers(tmp_path: Path) -> None:
    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any", min_duration_seconds=300.0, min_tool_calls=10, min_changed_files=3, min_changed_lines=50
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        artifacts=ArtifactsConfig(dir=tmp_path / "artifacts", inject_on_session_start=True),
        state=StateConfig(state_dir=tmp_path / "unused-state"),
    )
    items = run_offline_printer_tests(cfg)
    assert len(items) == 18  # 3 providers x 6 scenarios (incl. subagent_guard & session_start)
    assert all(item.passed for item in items), [i for i in items if not i.passed]


def test_session_start_and_stop_inject_artifacts_dir(tmp_path: Path) -> None:
    art_dir = tmp_path / "my-artifacts"
    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any", min_duration_seconds=60.0, min_tool_calls=0, min_changed_files=0, min_changed_lines=0
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        artifacts=ArtifactsConfig(dir=art_dir, inject_on_session_start=True),
        state=StateConfig(state_dir=tmp_path / "state"),
    )

    # AGY SessionStart returns injectSteps.systemMessage
    agy_ss = run_session_start_pipeline(cfg, {"conversationId": "c1"}, provider="agy")
    steps = agy_ss["injectSteps"]
    assert isinstance(steps, list) and len(steps) == 1
    sys_msg = steps[0]["systemMessage"]["systemMessage"]
    assert str(art_dir) in sys_msg
    assert "React" in sys_msg
    assert art_dir.is_dir()

    # Claude & Codex SessionStart return hookSpecificOutput.additionalContext
    for prov in ("claude", "codex"):
        out = run_session_start_pipeline(cfg, {"session_id": "s1"}, provider=prov)
        hso = out["hookSpecificOutput"]
        assert isinstance(hso, dict)
        assert hso["hookEventName"] == "SessionStart"
        assert str(art_dir) in str(hso["additionalContext"])

    # Stop firing deterministically appends exact artifact_path under artifacts.dir
    now = datetime(2026, 12, 5, 17, 20, 0, tzinfo=UTC)
    transcript = tmp_path / "agy.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stop_out = run_hook_pipeline(
        cfg,
        {
            "conversationId": "c-art",
            "transcriptPath": str(transcript),
            "cwd": str(tmp_path),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
        provider="agy",
        now=now,
    )
    assert stop_out["decision"] == "continue"
    reason = str(stop_out["reason"])
    assert str(art_dir) in reason
    assert "-report.html" in reason


def test_turn_diff_scope_does_not_fire_on_preexisting_uncommitted_repo_diff(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "dirty_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "base.py").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # Pre-existing 6 uncommitted files (300 lines) BEFORE this turn
    for i in range(6):
        (repo / f"pre_{i}.py").write_text("x\n" * 50, encoding="utf-8")

    now = datetime(2026, 12, 5, 0, 0, 0, tzinfo=UTC)
    transcript = tmp_path / "agy.jsonl"
    transcript.write_text(
        json.dumps(
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": now.isoformat().replace("+00:00", "Z")}
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any",
            diff_scope="turn",
            min_duration_seconds=300.0,
            min_tool_calls=15,
            min_changed_files=4,
            min_changed_lines=150,
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=tmp_path / "state", log_decisions=True),
    )

    payload: dict[str, object] = {
        "conversationId": "conv-dirty",
        "transcriptPath": str(transcript),
        "cwd": str(repo),
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
    }

    # Turn 1: quick question with 0 edits -> MUST NOT fire even though repo has 6 dirty files!
    out1 = run_hook_pipeline(cfg, payload, provider="agy", now=now + timedelta(seconds=3))
    assert out1 == {}

    # Turn 2: agent creates 4 new files via shell (`run_command`) -> git delta catches it and FIRES!
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": (now + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": (now + timedelta(seconds=15)).isoformat().replace("+00:00", "Z"),
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"touch turn2_0.py"'}}],
                }
            )
            + "\n"
        )
    for i in range(4):
        (repo / f"turn2_{i}.py").write_text("new\n" * 5, encoding="utf-8")
    out2 = run_hook_pipeline(cfg, payload, provider="agy", now=now + timedelta(seconds=20))
    assert out2["decision"] == "continue"

    # Turn 3: another agent edits 5 files in parallel, while THIS conversation just says "ping" (0 tools) -> MUST NOT fire!
    for i in range(5):
        (repo / f"other_agent_{i}.py").write_text("parallel\n" * 40, encoding="utf-8")
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": (now + timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
                }
            )
            + "\n"
        )
    out3 = run_hook_pipeline(cfg, payload, provider="agy", now=now + timedelta(seconds=33))
    assert out3 == {}


def test_subagent_is_skipped_by_default_and_never_loops_even_when_enabled(tmp_path: Path) -> None:
    """Reproduces the production bug where read-only AGY research subagents looped on Stop."""
    now = datetime(2026, 12, 6, 10, 0, 28, tzinfo=UTC)
    transcript = tmp_path / "agy_subagent.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "created_at": (now - timedelta(seconds=153)).isoformat().replace("+00:00", "Z"),
                        "content": "The following system message was injected by a SessionStart hook:",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 1,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "created_at": (now - timedelta(seconds=153)).isoformat().replace("+00:00", "Z"),
                        "content": "[Message] timestamp=2026-12-06T09:57:55Z sender=parent-conv content=Research",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": now.isoformat().replace("+00:00", "Z"),
                        "tool_calls": [{"name": "search_web", "args": {}} for _ in range(18)],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    cfg_default = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any",
            min_duration_seconds=300.0,
            min_tool_calls=15,
            min_changed_files=4,
            min_changed_lines=150,
            cooldown_seconds=0.0,
            skip_subagents=True,
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=state_dir, log_decisions=True),
    )

    payload: dict[str, object] = {
        "conversationId": "sub-conv-1",
        "transcriptPath": str(transcript),
        "cwd": str(tmp_path),
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
    }

    # Even if a live printer test is armed, a subagent must NOT consume it or fire
    arm_printer_test(state_dir, provider="agy", ttl_seconds=60.0, now=now)
    out_skipped = run_hook_pipeline(cfg_default, payload, provider="agy", now=now)
    assert out_skipped == {}
    assert read_test_receipt(state_dir) is None
    logs = read_decision_log(state_dir)
    assert logs[-1]["skip_reason"] == "subagent"

    # When skip_subagents=False, it fires at most ONCE and never loops even if continuationActive stays False
    state_dir_no_skip = tmp_path / "state_no_skip"
    cfg_allow_sub = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any",
            min_duration_seconds=300.0,
            min_tool_calls=15,
            min_changed_files=4,
            min_changed_lines=150,
            cooldown_seconds=0.0,
            skip_subagents=False,
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=state_dir_no_skip, log_decisions=True),
    )
    out_first = run_hook_pipeline(cfg_allow_sub, payload, provider="agy", now=now)
    assert out_first["decision"] == "continue"

    # Simulate AGY appending the Stop hook block message and re-invoking Stop with continuationActive=False
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 3,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": (now + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
                    "content": "Stop hook blocked termination: ...",
                }
            )
            + "\n"
        )
    out_second = run_hook_pipeline(cfg_allow_sub, payload, provider="agy", now=now + timedelta(seconds=15))
    assert out_second == {}
    logs2 = read_decision_log(state_dir_no_skip)
    assert logs2[-1]["skip_reason"] == "already_fired_for_turn"


def test_claude_codex_subagent_and_readonly_guards(tmp_path: Path) -> None:
    now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    sub_dir = tmp_path / "subagents"
    sub_dir.mkdir()
    sub_transcript = sub_dir / "agent-1.jsonl"
    sub_transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
                "message": {"role": "user", "content": "explore"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    normal_transcript = tmp_path / "main.jsonl"
    normal_transcript.write_text(sub_transcript.read_text(encoding="utf-8"), encoding="utf-8")

    cfg = ReportHookConfig(
        enabled=True,
        trigger=TriggerConfig(
            mode="any",
            min_duration_seconds=60.0,
            min_tool_calls=0,
            min_changed_files=0,
            min_changed_lines=0,
            skip_subagents=True,
        ),
        prompt=PromptConfig(skill_name="report-skill"),
        state=StateConfig(state_dir=tmp_path / "state", log_decisions=True),
    )

    # 1. SubagentStop event
    assert (
        run_hook_pipeline(
            cfg,
            {
                "session_id": "s1",
                "hook_event_name": "SubagentStop",
                "transcript_path": str(normal_transcript),
                "cwd": str(tmp_path),
                "stop_hook_active": False,
            },
            provider="claude",
            now=now,
        )
        == {}
    )

    # 2. agent_id marker
    assert (
        run_hook_pipeline(
            cfg,
            {
                "session_id": "s2",
                "agent_id": "agent-xyz",
                "transcript_path": str(normal_transcript),
                "cwd": str(tmp_path),
                "stop_hook_active": False,
            },
            provider="claude",
            now=now,
        )
        == {}
    )

    # 3. transcript_path under subagents/ directory
    assert (
        run_hook_pipeline(
            cfg,
            {
                "session_id": "s3",
                "transcript_path": str(sub_transcript),
                "cwd": str(tmp_path),
                "stop_hook_active": False,
            },
            provider="claude",
            now=now,
        )
        == {}
    )

    # 4. Explicit read-only sandbox_mode
    assert (
        run_hook_pipeline(
            cfg,
            {
                "session_id": "s4",
                "sandbox_mode": "read-only",
                "transcript_path": str(normal_transcript),
                "cwd": str(tmp_path),
                "stop_hook_active": False,
            },
            provider="codex",
            now=now,
        )
        == {}
    )
    logs = read_decision_log(tmp_path / "state")
    assert [entry["skip_reason"] for entry in logs] == ["subagent", "subagent", "subagent", "read_only"]


def test_require_changes_skips_zero_diff_turns(tmp_path: Path) -> None:
    prompt = PromptConfig(skill_name="report-skill")
    trigger = TriggerConfig(
        mode="any",
        min_duration_seconds=300.0,
        min_tool_calls=15,
        min_changed_files=4,
        min_changed_lines=150,
        require_changes=True,
    )

    # Zero file changes -> must NOT fire even when duration & tool_calls exceed thresholds
    res_zero = evaluate_trigger(
        trigger,
        prompt,
        TurnMetrics(duration_seconds=500.0, tool_calls=30, changed_files=0, changed_lines=0),
    )
    assert res_zero.should_fire is False
    assert "require_changes=0<1" in res_zero.unmatched_rules

    # With at least 1 changed file -> fires when duration/tool_calls match
    res_changed = evaluate_trigger(
        trigger,
        prompt,
        TurnMetrics(duration_seconds=500.0, tool_calls=30, changed_files=1, changed_lines=5),
    )
    assert res_changed.should_fire is True

    # Pipeline logs skip_reason="no_file_changes"
    now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    transcript = tmp_path / "agy.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = ReportHookConfig(
        enabled=True,
        trigger=trigger,
        prompt=prompt,
        state=StateConfig(state_dir=tmp_path / "state", log_decisions=True),
    )
    out = run_hook_pipeline(
        cfg,
        {
            "conversationId": "c-req",
            "transcriptPath": str(transcript),
            "cwd": str(tmp_path),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
        provider="agy",
        now=now,
    )
    assert out == {}
    logs = read_decision_log(tmp_path / "state")
    assert logs[-1]["skip_reason"] == "no_file_changes"
