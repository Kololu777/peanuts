"""CLI entry point for `peanuts-sweeper` / `peanuts-skill-sweeper` / `swep`."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from . import TOOL_VERSION
from .config import (
    load_config,
    normalize_scopes,
    resolve_root,
    select_checks,
    trust_repo_config,
    untrust_repo_config,
)
from .models import (
    ConfigError,
    FailOn,
    FormatError,
    OutputFormat,
    Severity,
    SweeperError,
)
from .renderers import (
    load_cache,
    parse_report_json,
    render_doctor,
    render_list,
    render_report,
    save_cache,
)
from .runner import filter_report, report_exit_code, run_doctor, run_sweeper


def _split_csv_args(values: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in values:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swep",
        description="Peanuts Sweeper: BYOT task runner and unified static-analysis output normalizer.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"peanuts-sweeper {TOOL_VERSION}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- run ---
    p_run = subparsers.add_parser(
        "run",
        help="Run a configured task or specific checks and output a unified report.",
        allow_abbrev=False,
    )
    p_run.add_argument(
        "task", nargs="?", default=None, help="Task name to execute (default: lint unless --check is set)"
    )
    p_run.add_argument(
        "-l", "--lang", action="append", default=[], help="Filter by language/tag (repeatable or comma-separated)"
    )
    p_run.add_argument("--py", action="store_true", help="Shorthand for -l py")
    p_run.add_argument("--ts", action="store_true", help="Shorthand for -l ts")
    p_run.add_argument("--rs", action="store_true", help="Shorthand for -l rs")
    p_run.add_argument(
        "--check", action="append", default=[], help="Run specific check ID(s) (repeatable or comma-separated)"
    )
    p_run.add_argument("--scope", action="append", default=[], help="Restrict reported findings to path prefix(es)")
    p_run.add_argument(
        "--fail-on", choices=("never", "error", "warning", "info"), default=None, help="Override task fail_on gate"
    )
    p_run.add_argument(
        "--format", choices=("json", "compact", "md"), default="json", help="Output format (default: json)"
    )
    p_run.add_argument(
        "--max-findings", type=int, default=None, help="Limit displayed findings (does not change exit code or cache)"
    )
    p_run.add_argument(
        "--fail-fast", action="store_true", help="Abort remaining checks after first fatal error/missing check"
    )
    p_run.add_argument(
        "--require-executed",
        action="store_true",
        help="Treat 0 executed checks as fatal error (exit 2) even without -l/--check",
    )
    p_run.add_argument(
        "--no-repo-config",
        action="store_true",
        help="Ignore <root>/.peanuts-sweeper.toml and disable repo-local .venv/node_modules lookup",
    )
    p_run.add_argument(
        "--trust-repo-config",
        action="store_true",
        help="Allow loading <root>/.peanuts-sweeper.toml for this invocation without saving to the trust store",
    )
    p_run.add_argument(
        "--no-local-bin",
        action="store_true",
        help="Do not search repo-local .venv/bin or node_modules/.bin (use PATH only)",
    )
    p_run.add_argument("--root", type=Path, default=None, help="Target repository root directory")
    p_run.add_argument("-c", "--config", type=Path, default=None, help="Additional explicit TOML config file")

    # --- format ---
    p_fmt = subparsers.add_parser(
        "format",
        help="Re-render or slice an existing UnifiedReport JSON file, stdin ('-'), or repo cache.",
        allow_abbrev=False,
    )
    p_fmt.add_argument(
        "report", nargs="?", default=None, help="Path to UnifiedReport JSON, '-' for stdin, or omit for repo cache"
    )
    p_fmt.add_argument(
        "--to", choices=("compact", "md", "json"), default="compact", help="Target output format (default: compact)"
    )
    p_fmt.add_argument("--check", action="append", default=[], help="Keep findings from specific check ID(s)")
    p_fmt.add_argument("--scope", action="append", default=[], help="Keep findings under path prefix(es)")
    p_fmt.add_argument(
        "--severity", choices=("error", "warning", "info"), default=None, help="Minimum severity to include"
    )
    p_fmt.add_argument("--max-findings", type=int, default=None, help="Limit displayed findings")
    p_fmt.add_argument(
        "--latest",
        action="store_true",
        help="Fall back to global latest.json cache if no repo-specific cache exists",
    )
    p_fmt.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit with the report's status code (0/1/2) instead of 0",
    )
    p_fmt.add_argument("--root", type=Path, default=None, help="Repository root for cache lookup / scope normalization")

    # --- list ---
    p_list = subparsers.add_parser("list", help="List configured tasks and checks.", allow_abbrev=False)
    p_list.add_argument("--format", choices=("json", "text"), default="text", help="Output format (default: text)")
    p_list.add_argument("--no-repo-config", action="store_true", help="Ignore <root>/.peanuts-sweeper.toml")
    p_list.add_argument(
        "--trust-repo-config",
        action="store_true",
        help="Allow loading <root>/.peanuts-sweeper.toml for this invocation",
    )
    p_list.add_argument("--root", type=Path, default=None, help="Target repository root directory")
    p_list.add_argument("-c", "--config", type=Path, default=None, help="Additional explicit TOML config file")

    # --- doctor ---
    p_doc = subparsers.add_parser(
        "doctor", help="Diagnose check configuration, binaries, and tool versions.", allow_abbrev=False
    )
    p_doc.add_argument("--format", choices=("json", "text"), default="text", help="Output format (default: text)")
    p_doc.add_argument(
        "--no-repo-config",
        action="store_true",
        help="Ignore <root>/.peanuts-sweeper.toml and disable repo-local binary lookup",
    )
    p_doc.add_argument(
        "--trust-repo-config",
        action="store_true",
        help="Allow loading <root>/.peanuts-sweeper.toml for this invocation",
    )
    p_doc.add_argument(
        "--no-local-bin",
        action="store_true",
        help="Do not search repo-local .venv/bin or node_modules/.bin (use PATH only)",
    )
    p_doc.add_argument("--root", type=Path, default=None, help="Target repository root directory")
    p_doc.add_argument("-c", "--config", type=Path, default=None, help="Additional explicit TOML config file")

    # --- trust / untrust ---
    p_trust = subparsers.add_parser(
        "trust",
        help="Record SHA-256 of <root>/.peanuts-sweeper.toml in the local trust store.",
        allow_abbrev=False,
    )
    p_trust.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    p_untrust = subparsers.add_parser(
        "untrust",
        help="Remove <root>/.peanuts-sweeper.toml from the local trust store.",
        allow_abbrev=False,
    )
    p_untrust.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    if args.max_findings is not None and args.max_findings < 1:
        raise ConfigError("--max-findings must be >= 1")

    cwd = Path.cwd()
    root = resolve_root(args.root, cwd=cwd)
    config = load_config(
        root,
        explicit_config=args.config,
        no_repo_config=args.no_repo_config,
        trust_repo_config=args.trust_repo_config,
    )

    langs = _split_csv_args(args.lang)
    if args.py:
        langs.append("py")
    if args.ts:
        langs.append("ts")
    if args.rs:
        langs.append("rs")

    check_ids = _split_csv_args(args.check)
    scopes = normalize_scopes(args.scope, root=root, cwd=cwd, must_exist=True)
    fail_on_override: FailOn | None = args.fail_on

    selection, specs = select_checks(
        config,
        task=args.task,
        langs=langs,
        check_ids=check_ids,
        scopes=scopes,
        fail_on_override=fail_on_override,
    )

    allow_local_bin = not (args.no_local_bin or args.no_repo_config)
    report = run_sweeper(
        config,
        root=root,
        selection=selection,
        specs=specs,
        fail_fast=args.fail_fast,
        allow_local_bin=allow_local_bin,
        require_executed=args.require_executed,
    )

    # Render and flush stdout BEFORE best-effort cache persistence so cache failures never lose output.
    fmt: OutputFormat = args.format
    sys.stdout.write(render_report(report, fmt=fmt, max_findings=args.max_findings))
    sys.stdout.flush()
    save_cache(report)
    return report_exit_code(report)


def _cmd_format(args: argparse.Namespace) -> int:
    if args.max_findings is not None and args.max_findings < 1:
        raise ConfigError("--max-findings must be >= 1")

    cwd = Path.cwd()
    report_arg: str | None = args.report

    if report_arg == "-":
        report = parse_report_json(sys.stdin.read(), "stdin")
    elif report_arg is not None:
        path = Path(report_arg)
        if not path.is_file():
            raise FormatError(f"Report file not found: {path}")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise FormatError(f"Failed to read report file {path}: {exc}") from exc
        report = parse_report_json(raw, str(path))
    else:
        root = resolve_root(args.root, cwd=cwd)
        report = load_cache(root=root, allow_latest_fallback=args.latest)

    report_root = Path(report.root)
    check_ids = _split_csv_args(args.check)
    scopes = normalize_scopes(args.scope, root=report_root, cwd=cwd, must_exist=False) if args.scope else ()
    min_severity: Severity | None = args.severity

    filtered = filter_report(report, check_ids=check_ids, scopes=scopes, min_severity=min_severity)
    fmt: OutputFormat = args.to
    sys.stdout.write(render_report(filtered, fmt=fmt, max_findings=args.max_findings))
    return report_exit_code(filtered) if args.exit_code else 0


def _cmd_list(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    config = load_config(
        root,
        explicit_config=args.config,
        no_repo_config=args.no_repo_config,
        trust_repo_config=args.trust_repo_config,
    )
    sys.stdout.write(render_list(config, fmt=args.format))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    config = load_config(
        root,
        explicit_config=args.config,
        no_repo_config=args.no_repo_config,
        trust_repo_config=args.trust_repo_config,
    )
    allow_local_bin = not (args.no_local_bin or args.no_repo_config)
    entries = run_doctor(config, root=root, allow_local_bin=allow_local_bin)
    sys.stdout.write(render_doctor(entries, fmt=args.format))
    has_missing_required = any(e.status in ("missing_required", "invalid_cwd") for e in entries)
    return 2 if has_missing_required else 0


def _cmd_trust(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg_path, digest = trust_repo_config(root)
    sys.stdout.write(f"Trusted {cfg_path} (sha256:{digest})\n")
    return 0


def _cmd_untrust(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    cfg_path, removed = untrust_repo_config(root)
    if removed:
        sys.stdout.write(f"Removed trust for {cfg_path}\n")
    else:
        sys.stdout.write(f"No trust entry existed for {cfg_path}\n")
    return 0


def _sigterm_to_keyboard_interrupt(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt("terminated by SIGTERM")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    prev_sigterm = None
    installed_sigterm = False
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _sigterm_to_keyboard_interrupt)
        installed_sigterm = True
    except (ValueError, OSError):
        # Not on main thread or platform without SIGTERM
        pass

    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "format":
            return _cmd_format(args)
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "trust":
            return _cmd_trust(args)
        if args.command == "untrust":
            return _cmd_untrust(args)
        raise ConfigError(f"Unknown command: {args.command!r}")
    except SweeperError as exc:
        print(f"peanuts-sweeper: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("peanuts-sweeper: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"peanuts-sweeper: internal error: {exc}", file=sys.stderr)
        return 2
    finally:
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass
