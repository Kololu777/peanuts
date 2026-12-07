"""CLI entrypoint for the standalone report-hook microservice tool (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from hooks.report_hook import __version__
from hooks.report_hook.config import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_PROMPT_TEMPLATE,
    DEFAULT_STATE_DIR,
    ConfigError,
    load_config,
)
from hooks.report_hook.guide import ScopeKind, generate_setup_guide
from hooks.report_hook.printer_test import (
    run_hook_pipeline,
    run_live_printer_test,
    run_offline_printer_tests,
    run_session_start_pipeline,
)
from hooks.report_hook.providers import ALL_PROVIDERS, ProviderChoice, ProviderName
from hooks.report_hook.state import (
    ArmedProvider,
    arm_printer_test,
    read_armed_test,
    read_decision_log,
    read_test_receipt,
)
from hooks.report_hook.ui_server import serve_ui

DEFAULT_EXAMPLE_TOML = f"""# Peanuts standalone report-hook configuration
# Guide generation: peanuts-tool-report-hook guide -c report-hook.toml
# Offline test:     peanuts-tool-report-hook test-fire -c report-hook.toml

enabled = true

[trigger]
# "any" = いずれか1つの閾値を超えたら発火 (OR)
# "all" = 有効な (> 0) 閾値をすべて超えたら発火 (AND)
mode = "any"

# "turn" = このターン中の変更のみ計測（直前ターンとの差分＋transcript編集ログ）
# "repo" = リポジトリ全体の未コミット差分（git diff HEAD）を計測
diff_scope = "turn"

# 0 にするとその判定軸は無効になります
min_duration_seconds = 300   # 直近ユーザー入力からの経過時間 (秒) 例: 300 = 5分
min_tool_calls = 15          # 今回のターンでのツール実行回数
min_assistant_turns = 0      # 今回のターンでのアシスタント応答ステップ数 (0で無効)
min_changed_files = 4        # git status の変更ファイル数
min_changed_lines = 150      # git diff の変更行数 (追加 + 削除)

# .gitignore を除外に自動適用 + 追加の除外パターン (.gitignore / glob 記法対応: dir/, **/*.ext, !例外)
respect_gitignore = true
exclude_paths = ["*.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"]
include_untracked = true

# 同じ会話で再発火しないクールダウン秒数 (0で無効)
cooldown_seconds = 0

# サブエージェント（委譲ワーカー・read-only 調査等）の Stop では発火しない
skip_subagents = true

# true にすると変更ファイル 0 の調査・質問ターンでは発火しない
require_changes = false

[prompt]
# 発火時に誘導するスキル名
skill_name = "report-skill"

# 利用可能なプレースホルダ:
#   {{skill_name}}, {{matched_rules}}, {{summary}},
#   {{duration_seconds}}, {{tool_calls}}, {{assistant_turns}},
#   {{changed_files}}, {{changed_lines}},
#   {{artifacts_dir}}, {{artifact_path}}
template = \"\"\"{DEFAULT_PROMPT_TEMPLATE}\"\"\"

[artifacts]
# 単一 HTML 成果物（作業報告書・図解・解説）の保存先ディレクトリ（空欄で無効）
# Scope や手元のビューアでそのまま開けるフォルダを指定してください
dir = "{DEFAULT_ARTIFACTS_DIR}"
# SessionStart フックで「読み物 HTML だけ単一ファイルでここへ保存」ルールを自動注入する
inject_on_session_start = true

[state]
# プリンターテストのレシート・発火履歴 (decisions.jsonl) の保存先
state_dir = "{DEFAULT_STATE_DIR}"
log_decisions = true
max_log_entries = 200
"""


def _resolve_config_path(raw_path: str | None) -> Path:
    candidate = raw_path or os.environ.get("REPORT_HOOK_CONFIG")
    if not candidate:
        raise ConfigError("Config path is required (pass -c/--config or set REPORT_HOOK_CONFIG)")
    return Path(candidate)


def _parse_providers_arg(raw: str) -> tuple[ProviderName, ...]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise ConfigError("--provider/--providers must specify at least one of: agy, claude, codex, all")
    selected: list[ProviderName] = []
    for part in parts:
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise ConfigError(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    return tuple(selected)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-tool-report-hook",
        description=(
            "Standalone Stop-hook trigger microservice for agy / Claude Code / Codex CLI "
            "(tunable conditions, dotfiles setup guide generator, and printer-test verification)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"peanuts-tool-report-hook {__version__}")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # init
    init_p = subparsers.add_parser("init", help="Write a starter report-hook.toml configuration file.")
    init_p.add_argument("-o", "--output", default="report-hook.toml", help="Output path (default: report-hook.toml).")
    init_p.add_argument("--force", action="store_true", help="Overwrite if the file already exists.")

    # validate
    val_p = subparsers.add_parser("validate", help="Validate a TOML config file and print active trigger conditions.")
    val_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")

    # run (the actual Stop hook handler)
    run_p = subparsers.add_parser("run", help="Execute as a Stop hook (reads JSON from stdin, writes JSON to stdout).")
    run_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    run_p.add_argument(
        "--provider",
        choices=["auto", "agy", "claude", "codex"],
        default="auto",
        help="Target CLI dialect (default: auto-detect from stdin JSON).",
    )

    # session-start (inject artifacts_dir rule at session startup)
    ss_p = subparsers.add_parser(
        "session-start",
        help="Execute as a SessionStart hook (injects standalone HTML artifacts_dir rule).",
    )
    ss_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    ss_p.add_argument(
        "--provider",
        choices=["auto", "agy", "claude", "codex"],
        default="auto",
        help="Target CLI dialect (default: auto-detect from stdin JSON).",
    )

    # guide
    guide_p = subparsers.add_parser(
        "guide",
        help="Generate a copy-pasteable Markdown setup & verification guide for agy / Claude Code / Codex.",
    )
    guide_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    guide_p.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    guide_p.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help="Config scope for generated file paths (default: global).",
    )
    guide_p.add_argument(
        "--repo",
        dest="repo_url",
        help="Git repository URL for `uvx --from git+<url>@<ref>` (default: auto-detected origin).",
    )
    guide_p.add_argument(
        "--ref",
        dest="git_ref",
        help="Commit SHA or tag to pin in `uvx --from git+<url>@<ref>` (default: current HEAD commit SHA).",
    )
    guide_p.add_argument(
        "--command",
        dest="base_command",
        help="Override full base command written into hook configs (overrides --repo/--ref).",
    )
    guide_p.add_argument("-o", "--output", help="Write guide to file instead of stdout.")

    # test-fire (offline synthetic printer test)
    tf_p = subparsers.add_parser(
        "test-fire",
        help="Offline printer test: verify trigger/pass/loop-guard/one-shot contracts with synthetic payloads.",
    )
    tf_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    tf_p.add_argument(
        "--provider",
        default="all",
        help="Provider(s) to verify: all, agy, claude, codex, or comma-separated (default: all).",
    )

    # test-arm (arm live one-shot printer test)
    arm_p = subparsers.add_parser(
        "test-arm",
        help="Arm a one-shot live printer test so the next Stop hook invocation fires and writes a receipt.",
    )
    arm_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    arm_p.add_argument(
        "--provider",
        choices=["any", "agy", "claude", "codex"],
        default="any",
        help="Restrict the armed test to one provider or 'any' (default: any).",
    )
    arm_p.add_argument(
        "--ttl",
        type=float,
        default=120.0,
        help="Expiration time in seconds for the armed test (default: 120).",
    )

    # test-status (check live printer test receipt)
    status_p = subparsers.add_parser(
        "test-status",
        help="Check (or wait for) the receipt from an armed live printer test.",
    )
    status_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    status_p.add_argument(
        "--wait",
        type=float,
        default=0.0,
        help="Optional seconds to poll for a receipt before returning (default: 0).",
    )

    # test-live (automated one-command live printer test)
    live_p = subparsers.add_parser(
        "test-live",
        help="Automated live printer test: arm, run a trivial headless CLI turn, and verify the hook fired.",
    )
    live_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    live_p.add_argument(
        "--provider",
        choices=["agy", "claude", "codex"],
        required=True,
        help="Which installed CLI to run the live printer test against.",
    )
    live_p.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="Timeout in seconds for the CLI test invocation (default: 90).",
    )

    # history (inspect measured metrics for easy tuning)
    hist_p = subparsers.add_parser(
        "history",
        help="Show recent Stop hook evaluations and measured metrics to help tune trigger thresholds.",
    )
    hist_p.add_argument("-c", "--config", help="Path to TOML config file (or REPORT_HOOK_CONFIG env var).")
    hist_p.add_argument("--limit", type=int, default=20, help="Number of recent entries to display (default: 20).")
    hist_p.add_argument("--fired-only", action="store_true", help="Show only turns where the hook fired.")

    # ui (PoC local HTML tuner UI)
    ui_p = subparsers.add_parser(
        "ui",
        help="Launch a zero-dependency local HTML UI to tune thresholds, simulate firing, copy guides, and run printer tests.",
    )
    ui_p.add_argument(
        "-c",
        "--config",
        help="Path to TOML config file (defaults to REPORT_HOOK_CONFIG or ./report-hook.toml).",
    )
    ui_p.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    ui_p.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787).")
    ui_p.add_argument("--no-open", action="store_true", help="Do not automatically open the browser.")

    return parser


def _cmd_init(output: str, force: bool) -> int:
    target = Path(output).expanduser()
    if target.exists() and not force:
        print(f"Error: {target} already exists (pass --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_EXAMPLE_TOML, encoding="utf-8")
    print(f"Wrote starter config to {target}")
    return 0


def _cmd_validate(config_path: str | None) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    active = cfg.trigger.active_thresholds()
    active_desc = ", ".join(f"{k}={v}" for k, v in active.items()) if active else "none (all 0)"
    state_label = "enabled" if cfg.enabled else "disabled"
    print(
        f"OK ({state_label}): mode={cfg.trigger.mode}, skill={cfg.prompt.skill_name}, "
        f"thresholds=[{active_desc}], state_dir={cfg.state.state_dir}"
    )
    return 0


def _cmd_session_start(config_path: str | None, provider: ProviderChoice) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    raw_stdin = sys.stdin.read().strip()
    payload: dict[str, object] = {}
    if raw_stdin:
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            sys.stdout.write("{}\n")
            return 0

    response = run_session_start_pipeline(cfg, payload, provider=provider)
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    return 0


def _cmd_run(config_path: str | None, provider: ProviderChoice) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    raw_stdin = sys.stdin.read().strip()
    payload: dict[str, object] = {}
    if raw_stdin:
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            # Never crash a CLI Stop hook on malformed stdin; pass safely
            sys.stdout.write("{}\n")
            return 0

    response = run_hook_pipeline(cfg, payload, provider=provider)
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    return 0


def _cmd_guide(
    config_path: str | None,
    providers_raw: str,
    scope: ScopeKind,
    repo_url: str | None,
    git_ref: str | None,
    base_command: str | None,
    output: str | None,
) -> int:
    resolved = _resolve_config_path(config_path).expanduser().resolve()
    cfg = load_config(resolved)
    providers = _parse_providers_arg(providers_raw)
    markdown = generate_setup_guide(
        cfg,
        config_path=resolved,
        providers=providers,
        scope=scope,
        base_command=base_command,
        repo_url=repo_url,
        ref=git_ref,
    )
    if output:
        out_path = Path(output).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")
        print(f"Wrote setup guide to {out_path}")
    else:
        sys.stdout.write(markdown)
    return 0


def _cmd_test_fire(config_path: str | None, provider_raw: str) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    providers = _parse_providers_arg(provider_raw)
    checks = run_offline_printer_tests(cfg, providers=providers)
    all_passed = True
    for item in checks:
        mark = "PASS" if item.passed else "FAIL"
        if not item.passed:
            all_passed = False
        print(f"[{mark}] {item.provider:6s} | {item.scenario:16s} | {item.detail}")
    return 0 if all_passed else 1


def _cmd_test_arm(config_path: str | None, provider: ArmedProvider, ttl: float) -> int:
    if ttl <= 0:
        raise ConfigError("--ttl must be a positive number")
    resolved = _resolve_config_path(config_path).expanduser().resolve()
    cfg = load_config(resolved)
    armed = arm_printer_test(cfg.state.state_dir, provider=provider, ttl_seconds=ttl)
    print(f"ARMED printer test: test_id={armed.test_id}, provider={armed.provider}, expires_at={armed.expires_at}")
    print("Next step: send a short message (e.g. 'ping') in your CLI, then run:")
    print(f"  peanuts-tool-report-hook test-status -c {resolved}")
    return 0


def _cmd_test_status(config_path: str | None, wait_seconds: float) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    deadline = time.monotonic() + max(0.0, wait_seconds)

    while True:
        armed = read_armed_test(cfg.state.state_dir)
        receipt = read_test_receipt(cfg.state.state_dir)

        if armed is None and receipt is not None:
            print(
                f"[PASS] PRINTER TEST PASSED: test_id={receipt.test_id} provider={receipt.provider} "
                f"decision={receipt.decision} fired_at={receipt.fired_at} cwd={receipt.cwd}"
            )
            return 0

        if armed is not None and armed.is_expired():
            print(
                f"[FAIL] Armed printer test {armed.test_id} expired at {armed.expires_at} without firing.",
                file=sys.stderr,
            )
            return 1

        if time.monotonic() >= deadline:
            if armed is not None:
                print(
                    f"[PENDING] Waiting for test_id={armed.test_id} (provider={armed.provider}, expires_at={armed.expires_at})."
                )
                return 2
            print("No printer test receipt found yet. Run `test-arm` or `test-live` first.")
            return 1

        time.sleep(0.25)


def _cmd_test_live(config_path: str | None, provider: ProviderName, timeout: float) -> int:
    if timeout <= 0:
        raise ConfigError("--timeout must be a positive number")
    cfg = load_config(_resolve_config_path(config_path))
    result = run_live_printer_test(cfg, provider=provider, timeout_seconds=timeout)
    mark = "PASS" if result.passed else "FAIL"
    print(f"[{mark}] {result.message}")
    if result.receipt is not None:
        print(
            f"  receipt: test_id={result.receipt.test_id}, provider={result.receipt.provider}, "
            f"decision={result.receipt.decision}, fired_at={result.receipt.fired_at}"
        )
    return 0 if result.passed else 1


def _cmd_history(config_path: str | None, limit: int, fired_only: bool) -> int:
    cfg = load_config(_resolve_config_path(config_path))
    entries = read_decision_log(cfg.state.state_dir, limit=limit, fired_only=fired_only)
    if not entries:
        print("No hook decision history recorded yet.")
        return 0
    for entry in entries:
        ts = str(entry.get("timestamp", ""))
        prov = str(entry.get("provider", ""))
        fired = "FIRE" if entry.get("fired") else "PASS"
        kind = str(entry.get("kind", ""))
        metrics = entry.get("metrics")
        metric_str = "-"
        if isinstance(metrics, dict):
            metric_str = (
                f"dur={metrics.get('duration_seconds', 0)}s "
                f"tools={metrics.get('tool_calls', 0)} "
                f"files={metrics.get('changed_files', 0)} "
                f"lines={metrics.get('changed_lines', 0)}"
            )
        rules = entry.get("matched_rules")
        detail = (
            ", ".join(str(r) for r in rules)
            if isinstance(rules, list) and rules
            else str(entry.get("skip_reason") or "-")
        )
        print(f"{ts}\t{prov:6s}\t{fired:4s}\t{kind:12s}\t{metric_str}\t{detail}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `peanuts-tool-report-hook` and `python -m hooks.report_hook`."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.subcommand == "init":
            return _cmd_init(args.output, args.force)
        if args.subcommand == "validate":
            return _cmd_validate(args.config)
        if args.subcommand == "run":
            prov_choice: ProviderChoice = args.provider
            return _cmd_run(args.config, prov_choice)
        if args.subcommand == "session-start":
            ss_prov: ProviderChoice = args.provider
            return _cmd_session_start(args.config, ss_prov)
        if args.subcommand == "guide":
            scope: ScopeKind = args.scope
            return _cmd_guide(
                args.config,
                args.providers,
                scope,
                args.repo_url,
                args.git_ref,
                args.base_command,
                args.output,
            )
        if args.subcommand == "test-fire":
            return _cmd_test_fire(args.config, args.provider)
        if args.subcommand == "test-arm":
            arm_prov: ArmedProvider = args.provider
            return _cmd_test_arm(args.config, arm_prov, args.ttl)
        if args.subcommand == "test-status":
            return _cmd_test_status(args.config, args.wait)
        if args.subcommand == "test-live":
            live_prov: ProviderName = args.provider
            return _cmd_test_live(args.config, live_prov, args.timeout)
        if args.subcommand == "history":
            return _cmd_history(args.config, args.limit, args.fired_only)
        if args.subcommand == "ui":
            raw_ui_cfg = args.config or os.environ.get("REPORT_HOOK_CONFIG") or "report-hook.toml"
            return serve_ui(
                Path(raw_ui_cfg),
                host=args.host,
                port=args.port,
                open_browser=not args.no_open,
            )
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
