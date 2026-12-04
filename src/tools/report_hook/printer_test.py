"""Hook execution pipeline and printer-test verification (`test-fire` / `test-live`)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tools.report_hook.config import ReportHookConfig, StateConfig
from tools.report_hook.evaluator import evaluate_trigger
from tools.report_hook.metrics import TurnMetrics, collect_turn_metrics
from tools.report_hook.providers import (
    ALL_PROVIDERS,
    ProviderChoice,
    ProviderName,
    format_stop_response,
    parse_provider_input,
    trigger_decision_value,
)
from tools.report_hook.state import (
    TestReceipt,
    append_decision_log,
    arm_printer_test,
    clear_armed_test,
    consume_armed_test,
    is_in_cooldown,
    read_test_receipt,
    record_cooldown,
    write_test_receipt,
)


def build_printer_test_reason(test_id: str) -> str:
    """Return a harmless instruction used during one-shot printer tests."""
    return (
        f"[REPORT-HOOK PRINTER TEST OK ({test_id})] "
        "フックの発火確認に成功しました。報告書は作成せず、"
        f"「PRINTER TEST OK ({test_id})」とだけ返答して終了してください。"
    )


def run_hook_pipeline(
    cfg: ReportHookConfig,
    raw_payload: dict[str, object],
    *,
    provider: ProviderChoice = "auto",
    now: datetime | None = None,
) -> dict[str, object]:
    """Run the full Stop hook evaluation pipeline and return the stdout JSON dict."""
    ref_now = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    inp = parse_provider_input(raw_payload, provider=provider)
    state_dir = cfg.state.state_dir

    def _log(
        *,
        fired: bool,
        kind: str,
        skip_reason: str | None = None,
        matched_rules: tuple[str, ...] = (),
        metrics: TurnMetrics | None = None,
    ) -> None:
        if not cfg.state.log_decisions:
            return
        append_decision_log(
            state_dir,
            {
                "timestamp": ref_now.isoformat(),
                "provider": inp.provider,
                "conversation_id": inp.conversation_id,
                "cwd": str(inp.cwd) if inp.cwd is not None else "",
                "kind": kind,
                "fired": fired,
                "skip_reason": skip_reason,
                "matched_rules": list(matched_rules),
                "metrics": metrics.to_dict() if metrics is not None else None,
            },
            max_entries=cfg.state.max_log_entries,
        )

    # 1. Always enforce loop & abnormal-termination guards first
    if not inp.allow_trigger:
        _log(fired=False, kind="guard", skip_reason=inp.skip_reason)
        return format_stop_response(inp.provider, fire=False)

    # 2. Check one-shot armed printer test before normal threshold evaluation
    armed = consume_armed_test(state_dir, provider=inp.provider, now=ref_now)
    if armed is not None:
        decision = trigger_decision_value(inp.provider)
        write_test_receipt(
            state_dir,
            TestReceipt(
                test_id=armed.test_id,
                provider=inp.provider,
                fired_at=ref_now.isoformat(),
                decision=decision,
                cwd=str(inp.cwd) if inp.cwd is not None else "",
                conversation_id=inp.conversation_id,
            ),
        )
        _log(fired=True, kind="printer_test", matched_rules=(f"printer_test:{armed.test_id}",))
        return format_stop_response(
            inp.provider,
            fire=True,
            reason=build_printer_test_reason(armed.test_id),
        )

    # 3. Respect global enabled flag
    if not cfg.enabled:
        _log(fired=False, kind="disabled", skip_reason="config_disabled")
        return format_stop_response(inp.provider, fire=False)

    # 4. Respect per-conversation cooldown
    if is_in_cooldown(state_dir, inp.conversation_id, cfg.trigger.cooldown_seconds, now=ref_now):
        _log(fired=False, kind="cooldown", skip_reason="cooldown_active")
        return format_stop_response(inp.provider, fire=False)

    # 5. Collect metrics & evaluate trigger rules
    metrics = collect_turn_metrics(
        transcript_path=inp.transcript_path,
        cwd=inp.cwd,
        exclude_paths=cfg.trigger.exclude_paths,
        respect_gitignore=cfg.trigger.respect_gitignore,
        include_untracked=cfg.trigger.include_untracked,
        now=ref_now,
    )
    evaluation = evaluate_trigger(cfg.trigger, cfg.prompt, metrics)

    if evaluation.should_fire:
        record_cooldown(state_dir, inp.conversation_id, now=ref_now)
        _log(
            fired=True,
            kind="trigger",
            matched_rules=evaluation.matched_rules,
            metrics=metrics,
        )
        return format_stop_response(
            inp.provider,
            fire=True,
            reason=evaluation.reason_text,
        )

    _log(
        fired=False,
        kind="trigger",
        skip_reason="below_threshold",
        matched_rules=evaluation.matched_rules,
        metrics=metrics,
    )
    return format_stop_response(inp.provider, fire=False)


@dataclass(frozen=True)
class PrinterCheckItem:
    """Single assertion result inside an offline `test-fire` printer check."""

    provider: ProviderName
    scenario: str
    passed: bool
    detail: str


def _write_synthetic_transcript(
    path: Path,
    *,
    provider: ProviderName,
    now: datetime,
    duration_seconds: float,
    tool_calls: int,
    assistant_turns: int,
) -> None:
    start_ts = (now - timedelta(seconds=duration_seconds)).isoformat().replace("+00:00", "Z")
    end_ts = now.isoformat().replace("+00:00", "Z")
    lines: list[dict[str, object]] = []

    if provider == "agy":
        lines.append({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": start_ts})
        turns = max(1, assistant_turns)
        # Distribute tool calls across assistant turns
        remaining_tools = tool_calls
        for idx in range(turns):
            chunk = remaining_tools if idx == turns - 1 else (1 if remaining_tools > 0 else 0)
            remaining_tools -= chunk
            entry: dict[str, object] = {
                "step_index": idx + 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": end_ts,
            }
            if chunk > 0:
                entry["tool_calls"] = [{"name": "run_command", "args": {}} for _ in range(chunk)]
            lines.append(entry)
    elif provider == "claude":
        lines.append({"type": "user", "timestamp": start_ts, "message": {"role": "user", "content": "synthetic task"}})
        turns = max(1, assistant_turns)
        remaining_tools = tool_calls
        for idx in range(turns):
            chunk = remaining_tools if idx == turns - 1 else (1 if remaining_tools > 0 else 0)
            remaining_tools -= chunk
            content: list[dict[str, object]] = [
                {"type": "tool_use", "name": "Bash", "id": f"t{i}"} for i in range(chunk)
            ]
            content.append({"type": "text", "text": "done"})
            lines.append(
                {"type": "assistant", "timestamp": end_ts, "message": {"role": "assistant", "content": content}}
            )
    else:
        lines.append(
            {"type": "event_msg", "timestamp": start_ts, "payload": {"type": "user_message", "message": "synthetic"}}
        )
        for i in range(tool_calls):
            lines.append(
                {
                    "type": "response_item",
                    "timestamp": end_ts,
                    "payload": {"type": "function_call", "name": f"tool_{i}"},
                }
            )
        for _ in range(max(1, assistant_turns)):
            lines.append(
                {
                    "type": "response_item",
                    "timestamp": end_ts,
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "done"}],
                    },
                }
            )

    path.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")


def _init_synthetic_git_repo(repo_dir: Path, *, num_files: int, total_lines: int) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)

    file_count = max(1, num_files)
    base_lines = max(1, total_lines // file_count)
    extra = max(0, total_lines - base_lines * file_count)
    for idx in range(file_count):
        n_lines = base_lines + (1 if idx < extra else 0)
        body = "".join(f"line {i}\n" for i in range(n_lines))
        (repo_dir / f"mod_{idx}.py").write_text(body, encoding="utf-8")


def _synthetic_payload(
    provider: ProviderName,
    *,
    transcript_path: Path,
    cwd: Path,
    loop_active: bool = False,
) -> dict[str, object]:
    if provider == "agy":
        return {
            "conversationId": "conv-printer-test",
            "transcriptPath": str(transcript_path),
            "cwd": str(cwd),
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": loop_active,
            "executionNum": 1 if loop_active else 0,
        }
    return {
        "session_id": "sess-printer-test",
        "transcript_path": str(transcript_path),
        "cwd": str(cwd),
        "stop_hook_active": loop_active,
    }


def run_offline_printer_tests(
    cfg: ReportHookConfig,
    *,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
) -> list[PrinterCheckItem]:
    """Run synthetic end-to-end contract checks for each provider in an isolated temp dir."""
    results: list[PrinterCheckItem] = []
    now = datetime.now(UTC)
    active_thresholds = cfg.trigger.active_thresholds()

    with tempfile.TemporaryDirectory(prefix="report-hook-test-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        empty_cwd = tmp_root / "small_cwd"
        empty_cwd.mkdir()

        large_cwd = tmp_root / "large_repo"
        need_git = cfg.trigger.min_changed_files > 0 or cfg.trigger.min_changed_lines > 0
        if need_git:
            _init_synthetic_git_repo(
                large_cwd,
                num_files=max(1, cfg.trigger.min_changed_files + 1),
                total_lines=max(10, cfg.trigger.min_changed_lines + 10),
            )
        else:
            large_cwd.mkdir()

        for prov in providers:
            prov_state = tmp_root / f"state_{prov}"
            isolated_cfg = ReportHookConfig(
                enabled=cfg.enabled,
                trigger=cfg.trigger,
                prompt=cfg.prompt,
                state=StateConfig(state_dir=prov_state, log_decisions=False, max_log_entries=0),
                source_path=cfg.source_path,
            )

            # 1. Small task -> must NOT fire
            small_transcript = tmp_root / f"{prov}_small.jsonl"
            _write_synthetic_transcript(
                small_transcript,
                provider=prov,
                now=now,
                duration_seconds=0.0,
                tool_calls=0,
                assistant_turns=0,
            )
            small_out = run_hook_pipeline(
                isolated_cfg,
                _synthetic_payload(prov, transcript_path=small_transcript, cwd=empty_cwd, loop_active=False),
                provider=prov,
                now=now,
            )
            results.append(
                PrinterCheckItem(
                    provider=prov,
                    scenario="small_task_pass",
                    passed=(small_out == {}),
                    detail="returned {} (no fire)" if small_out == {} else f"unexpected response: {small_out}",
                )
            )

            # 2. Large task -> must fire with expected provider decision & skill name
            large_transcript = tmp_root / f"{prov}_large.jsonl"
            _write_synthetic_transcript(
                large_transcript,
                provider=prov,
                now=now,
                duration_seconds=max(10.0, cfg.trigger.min_duration_seconds + 30.0),
                tool_calls=max(1, cfg.trigger.min_tool_calls + 2),
                assistant_turns=max(1, cfg.trigger.min_assistant_turns + 1),
            )
            large_out = run_hook_pipeline(
                isolated_cfg,
                _synthetic_payload(prov, transcript_path=large_transcript, cwd=large_cwd, loop_active=False),
                provider=prov,
                now=now,
            )
            expected_decision = trigger_decision_value(prov)
            if not cfg.enabled or not active_thresholds:
                results.append(
                    PrinterCheckItem(
                        provider=prov,
                        scenario="large_task_fire",
                        passed=(large_out == {}),
                        detail="config disabled or all thresholds=0 (skipped fire check)",
                    )
                )
            else:
                reason_val = str(large_out.get("reason", ""))
                ok = large_out.get("decision") == expected_decision and cfg.prompt.skill_name in reason_val
                results.append(
                    PrinterCheckItem(
                        provider=prov,
                        scenario="large_task_fire",
                        passed=ok,
                        detail=(
                            f"fired decision={expected_decision!r}, mentions {cfg.prompt.skill_name!r}"
                            if ok
                            else f"expected decision={expected_decision!r} with skill {cfg.prompt.skill_name!r}, got {large_out}"
                        ),
                    )
                )

            # 3. Loop guard -> must NOT fire even on large task
            loop_out = run_hook_pipeline(
                isolated_cfg,
                _synthetic_payload(prov, transcript_path=large_transcript, cwd=large_cwd, loop_active=True),
                provider=prov,
                now=now,
            )
            results.append(
                PrinterCheckItem(
                    provider=prov,
                    scenario="loop_guard",
                    passed=(loop_out == {}),
                    detail="loop prevented ({})" if loop_out == {} else f"loop guard failed: {loop_out}",
                )
            )

            # 4. Armed one-shot printer test -> fires on small task, writes receipt, consumes once
            armed = arm_printer_test(prov_state, provider=prov, ttl_seconds=60.0, now=now)
            armed_out = run_hook_pipeline(
                isolated_cfg,
                _synthetic_payload(prov, transcript_path=small_transcript, cwd=empty_cwd, loop_active=False),
                provider=prov,
                now=now,
            )
            receipt = read_test_receipt(prov_state)
            second_out = run_hook_pipeline(
                isolated_cfg,
                _synthetic_payload(prov, transcript_path=small_transcript, cwd=empty_cwd, loop_active=False),
                provider=prov,
                now=now,
            )
            armed_ok = (
                armed_out.get("decision") == expected_decision
                and armed.test_id in str(armed_out.get("reason", ""))
                and receipt is not None
                and receipt.test_id == armed.test_id
                and second_out == {}
            )
            results.append(
                PrinterCheckItem(
                    provider=prov,
                    scenario="armed_one_shot",
                    passed=armed_ok,
                    detail=(
                        f"one-shot fired & receipt verified ({armed.test_id})"
                        if armed_ok
                        else f"armed test mismatch: out={armed_out}, receipt={receipt}, second={second_out}"
                    ),
                )
            )

    return results


@dataclass(frozen=True)
class LivePrinterTestResult:
    """Outcome of invoking a real CLI (`agy` / `claude` / `codex`) for live hook verification."""

    provider: ProviderName
    test_id: str
    passed: bool
    cli_command: tuple[str, ...]
    cli_returncode: int | None
    receipt: TestReceipt | None
    echoed_ack: bool
    message: str


def _live_cli_command(provider: ProviderName) -> tuple[str, ...]:
    prompt = "Reply with PONG only. Do not run any tools."
    if provider == "agy":
        return ("agy", "-p", prompt)
    if provider == "claude":
        return ("claude", "-p", prompt)
    return ("codex", "exec", prompt)


def run_live_printer_test(
    cfg: ReportHookConfig,
    *,
    provider: ProviderName,
    timeout_seconds: float = 90.0,
    cwd: Path | None = None,
) -> LivePrinterTestResult:
    """Arm a one-shot test, invoke the real CLI, and verify the Stop hook actually fired."""
    cmd = _live_cli_command(provider)
    binary = cmd[0]
    if shutil.which(binary) is None:
        return LivePrinterTestResult(
            provider=provider,
            test_id="",
            passed=False,
            cli_command=cmd,
            cli_returncode=None,
            receipt=None,
            echoed_ack=False,
            message=f"CLI binary {binary!r} was not found on PATH.",
        )

    armed = arm_printer_test(cfg.state.state_dir, provider=provider, ttl_seconds=timeout_seconds + 30.0)
    run_cwd = cwd if cwd is not None else Path.cwd()

    try:
        proc = subprocess.run(
            list(cmd),
            cwd=run_cwd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        clear_armed_test(cfg.state.state_dir)
        return LivePrinterTestResult(
            provider=provider,
            test_id=armed.test_id,
            passed=False,
            cli_command=cmd,
            cli_returncode=None,
            receipt=None,
            echoed_ack=False,
            message=f"CLI timed out after {timeout_seconds:.0f}s before completing the printer test.",
        )
    except OSError as exc:
        clear_armed_test(cfg.state.state_dir)
        return LivePrinterTestResult(
            provider=provider,
            test_id=armed.test_id,
            passed=False,
            cli_command=cmd,
            cli_returncode=None,
            receipt=None,
            echoed_ack=False,
            message=f"Failed to execute {binary!r}: {exc}",
        )

    receipt = read_test_receipt(cfg.state.state_dir)
    matched = receipt is not None and receipt.test_id == armed.test_id
    combined_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    echoed_ack = "PRINTER TEST OK" in combined_output or armed.test_id in combined_output

    if not matched:
        clear_armed_test(cfg.state.state_dir)
        return LivePrinterTestResult(
            provider=provider,
            test_id=armed.test_id,
            passed=False,
            cli_command=cmd,
            cli_returncode=proc.returncode,
            receipt=receipt,
            echoed_ack=echoed_ack,
            message=(
                f"Hook did NOT fire for {provider} (expected test_id={armed.test_id}). "
                "Verify the hook config file path, command PATH, and (for Codex) `/hooks` trust."
            ),
        )

    return LivePrinterTestResult(
        provider=provider,
        test_id=armed.test_id,
        passed=True,
        cli_command=cmd,
        cli_returncode=proc.returncode,
        receipt=receipt,
        echoed_ack=echoed_ack,
        message=(
            f"PRINTER TEST PASSED for {provider}: hook fired with decision={receipt.decision!r} "
            f"(agent echoed ack={echoed_ack})."
        ),
    )
