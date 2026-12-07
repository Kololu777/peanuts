"""CLI entry point for `pter` / `peanuts-tester` / `peanuts-skill-tester`."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import FrameType

from . import TOOL_VERSION
from .config import (
    load_config,
    normalize_scopes,
    resolve_root,
    select_suites,
    trust_repo_config,
    untrust_repo_config,
    validate_percentage,
)
from .diff_baseline import delete_baseline, list_baselines, load_baseline, save_baseline
from .models import (
    ConfigError,
    FormatError,
    OutputFormat,
    Selection,
    SuiteSpec,
    TesterError,
    UnifiedTestReport,
)
from .presets import get_builtin_config
from .renderers import (
    load_cache,
    parse_report_json,
    render_baselines,
    render_doctor,
    render_list,
    render_report,
    save_cache,
)
from .runner import filter_report, ingest_artifacts, report_exit_code, run_doctor, run_tester

_PASSTHROUGH_COMMANDS: frozenset[str] = frozenset({"pytest", "coverage", "cov"})


def _split_csv_args(values: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in values:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _validate_pct_opt(value: float | None, flag: str) -> float | None:
    if value is None:
        return None
    return validate_percentage(value, flag)


def _rewrite_subdir_pytest_targets(extra_args: Sequence[str], *, root: Path, cwd: Path) -> tuple[str, ...]:
    """Rewrite relative pytest file/nodeid targets invoked from a subdirectory so they resolve from `root`."""
    root_res = root.resolve()
    cwd_res = cwd.resolve()
    if root_res == cwd_res:
        return tuple(extra_args)

    rewritten: list[str] = []
    for tok in extra_args:
        if not tok or tok.startswith("-"):
            rewritten.append(tok)
            continue
        file_part, sep, node_tail = tok.partition("::")
        p = Path(file_part)
        if not p.is_absolute():
            cand = (cwd_res / p).resolve()
            if cand.exists() and cand.is_relative_to(root_res):
                rel = cand.relative_to(root_res).as_posix()
                rewritten.append(f"{rel}{sep}{node_tail}" if sep else rel)
                continue
        rewritten.append(tok)
    return tuple(rewritten)


def _add_common_output_flags(p: argparse.ArgumentParser, *, default_fmt: OutputFormat = "json") -> None:
    p.add_argument(
        "--format",
        choices=("json", "compact", "md"),
        default=default_fmt,
        help=f"Output format (default: {default_fmt})",
    )
    p.add_argument("--scope", action="append", default=[], help="Restrict reported files/failures to path prefix(es)")
    p.add_argument("--max-failures", type=int, default=None, help="Limit displayed test failures")
    p.add_argument("--max-files", type=int, default=None, help="Limit displayed coverage files")
    p.add_argument("--only-uncovered", action="store_true", help="Only list coverage files with missing lines")
    p.add_argument("--changed-only", action="store_true", help="With --diff, only list files changed vs base")
    p.add_argument("--tb", action="store_true", help="Include traceback excerpt lines in compact output")
    p.add_argument("--root", type=Path, default=None, help="Target repository root directory")


def _add_coverage_gate_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--diff", dest="diff_base", default=None, help="Compute diff coverage against git base ref (e.g. main)"
    )
    p.add_argument(
        "--compare-baseline",
        dest="compare_baseline",
        nargs="?",
        const="main",
        default=None,
        help="Compare coverage against saved baseline (default name: main)",
    )
    p.add_argument(
        "--save-baseline",
        dest="save_baseline",
        nargs="?",
        const="main",
        default=None,
        help="Save resulting coverage snapshot as named baseline (default name: main)",
    )
    p.add_argument(
        "--fail-under", type=float, default=None, help="Fail (exit 1) if line coverage %% is below threshold"
    )
    p.add_argument(
        "--diff-fail-under",
        type=float,
        default=None,
        help="Fail (exit 1) if diff line coverage %% is below threshold",
    )


def _add_trust_flags(p: argparse.ArgumentParser, *, with_local_bin: bool = True) -> None:
    p.add_argument(
        "--no-repo-config",
        action="store_true",
        help="Ignore <root>/peanuts-tester.toml and disable repo-local .venv/node_modules lookup",
    )
    p.add_argument(
        "--trust-repo-config",
        action="store_true",
        help="Allow loading <root>/peanuts-tester.toml for this invocation without saving to trust store",
    )
    if with_local_bin:
        p.add_argument(
            "--no-local-bin",
            action="store_true",
            help="Do not search repo-local .venv/bin or node_modules/.bin (use PATH only)",
        )
    p.add_argument("-c", "--config", type=Path, default=None, help="Additional explicit TOML config file")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pter",
        description="Peanuts Tester: BYOT test & coverage runner and unified output normalizer.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"peanuts-tester {TOOL_VERSION}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- pytest (direct ad-hoc passthrough OR --from junit.xml) ---
    p_py = subparsers.add_parser(
        "pytest",
        help="Run pytest with arbitrary pytest args (or convert --from junit.xml) into Unified Format.",
        allow_abbrev=False,
    )
    p_py.add_argument(
        "--from",
        dest="from_files",
        action="append",
        type=Path,
        default=[],
        help="Convert existing JUnit XML file(s) without executing pytest",
    )
    p_py.add_argument("--allow-no-tests", action="store_true", help="Exit 0 (skipped) when pytest collects 0 tests")
    p_py.add_argument("--timeout", type=int, default=None, help="Override execution timeout in seconds")
    p_py.add_argument("--no-local-bin", action="store_true", help="Use PATH only (skip .venv/bin lookup)")
    _add_common_output_flags(p_py, default_fmt="json")

    # --- coverage / cov (direct ad-hoc passthrough OR --from coverage.xml / lcov.info / coverage.json) ---
    for cov_cmd in ("coverage", "cov"):
        p_cov = subparsers.add_parser(
            cov_cmd,
            help="Run test coverage or ingest existing coverage.xml / lcov.info / coverage.json into Unified Format.",
            allow_abbrev=False,
        )
        p_cov.add_argument(
            "--from",
            dest="from_files",
            action="append",
            type=Path,
            default=[],
            help="Ingest existing Cobertura XML / LCOV / coverage.py JSON file(s) without running tests",
        )
        p_cov.add_argument(
            "--junit",
            dest="junit_files",
            action="append",
            type=Path,
            default=[],
            help="Optional JUnit XML file(s) to bundle alongside --from coverage file(s)",
        )
        p_cov.add_argument(
            "--suite",
            default=None,
            help="Coverage suite preset to run (default: pytest-cov; e.g. vitest-cov, cargo-llvm-cov)",
        )
        p_cov.add_argument("--allow-no-tests", action="store_true", help="Exit 0 (skipped) when 0 tests are collected")
        p_cov.add_argument("--timeout", type=int, default=None, help="Override execution timeout in seconds")
        p_cov.add_argument(
            "--commit-sha",
            dest="commit_sha",
            default=None,
            help="Explicit commit SHA to record on ingested coverage reports and saved baselines",
        )
        _add_trust_flags(p_cov, with_local_bin=True)
        _add_coverage_gate_flags(p_cov)
        _add_common_output_flags(p_cov, default_fmt="json")

    # --- run (TOML task / multi-language runner matching `swep run`) ---
    p_run = subparsers.add_parser(
        "run",
        help="Run a configured task (`test` or `coverage`) or specific suites across languages.",
        allow_abbrev=False,
    )
    p_run.add_argument(
        "task", nargs="?", default=None, help="Task name to execute (default: test unless --suite is set)"
    )
    p_run.add_argument("-l", "--lang", action="append", default=[], help="Filter by language/tag (py, ts, js, rs)")
    p_run.add_argument("--py", action="store_true", help="Shorthand for -l py")
    p_run.add_argument("--ts", action="store_true", help="Shorthand for -l ts")
    p_run.add_argument("--rs", action="store_true", help="Shorthand for -l rs")
    p_run.add_argument("--suite", action="append", default=[], help="Run specific suite ID(s) (repeatable or CSV)")
    p_run.add_argument(
        "--fail-fast", action="store_true", help="Abort remaining suites after first failure or fatal error"
    )
    p_run.add_argument(
        "--require-executed",
        action="store_true",
        help="Treat 0 executed suites as fatal error (exit 2) even without -l/--suite",
    )
    p_run.add_argument("--allow-no-tests", action="store_true", default=None, help="Allow 0 collected tests")
    _add_trust_flags(p_run, with_local_bin=True)
    _add_coverage_gate_flags(p_run)
    _add_common_output_flags(p_run, default_fmt="json")

    # --- format (re-render / slice cached report, JSON file, or stdin '-') ---
    p_fmt = subparsers.add_parser(
        "format",
        help="Re-render or slice an existing UnifiedTestReport JSON file, stdin ('-'), or repo cache.",
        allow_abbrev=False,
    )
    p_fmt.add_argument("report", nargs="?", default=None, help="Path to report JSON, '-' for stdin, or omit for cache")
    p_fmt.add_argument(
        "--to", choices=("compact", "md", "json"), default="compact", help="Target format (default: compact)"
    )
    p_fmt.add_argument("--suite", action="append", default=[], help="Keep failures from specific suite ID(s)")
    p_fmt.add_argument("--scope", action="append", default=[], help="Keep failures/coverage under path prefix(es)")
    p_fmt.add_argument("--max-failures", type=int, default=None, help="Limit displayed test failures")
    p_fmt.add_argument("--max-files", type=int, default=None, help="Limit displayed coverage files")
    p_fmt.add_argument("--only-uncovered", action="store_true", help="Only list coverage files with missing lines")
    p_fmt.add_argument("--changed-only", action="store_true", help="With --diff, only list files changed vs base")
    p_fmt.add_argument("--tb", action="store_true", help="Include traceback excerpt lines in compact output")
    p_fmt.add_argument(
        "--coverage-cache",
        action="store_true",
        help="Load the latest cached report that includes coverage data for this repository",
    )
    p_fmt.add_argument("--latest", action="store_true", help="Allow fallback to global latest.json cache")
    p_fmt.add_argument("--exit-code", action="store_true", help="Exit with the report's status code (0/1/2)")
    p_fmt.add_argument("--root", type=Path, default=None, help="Repository root for cache/baseline/diff lookup")
    _add_coverage_gate_flags(p_fmt)

    # --- baseline (save / list / show / delete) ---
    p_base = subparsers.add_parser(
        "baseline", help="Manage repo-scoped coverage baselines (e.g. main).", allow_abbrev=False
    )
    base_sub = p_base.add_subparsers(dest="baseline_action", required=True)

    p_bsave = base_sub.add_parser(
        "save", help="Save a named baseline from cached coverage or --from file.", allow_abbrev=False
    )
    p_bsave.add_argument("name", nargs="?", default="main", help="Baseline name (default: main)")
    p_bsave.add_argument(
        "--from", dest="from_file", type=Path, default=None, help="Coverage file (XML/LCOV/JSON) to save"
    )
    p_bsave.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    p_blist = base_sub.add_parser("list", help="List saved coverage baselines for this repository.", allow_abbrev=False)
    p_blist.add_argument("--format", choices=("text", "json"), default="text", help="Output format")
    p_blist.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    p_bshow = base_sub.add_parser("show", help="Show a saved coverage baseline as JSON.", allow_abbrev=False)
    p_bshow.add_argument("name", nargs="?", default="main", help="Baseline name (default: main)")
    p_bshow.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    p_bdel = base_sub.add_parser("delete", help="Delete a saved coverage baseline.", allow_abbrev=False)
    p_bdel.add_argument("name", help="Baseline name to delete")
    p_bdel.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    # --- list / doctor / trust / untrust ---
    p_list = subparsers.add_parser("list", help="List configured tasks and suites.", allow_abbrev=False)
    p_list.add_argument("--format", choices=("json", "text"), default="text", help="Output format (default: text)")
    p_list.add_argument("--root", type=Path, default=None, help="Target repository root directory")
    _add_trust_flags(p_list, with_local_bin=False)

    p_doc = subparsers.add_parser(
        "doctor", help="Diagnose suite configuration, binaries, and versions.", allow_abbrev=False
    )
    p_doc.add_argument("--format", choices=("json", "text"), default="text", help="Output format (default: text)")
    p_doc.add_argument("--root", type=Path, default=None, help="Target repository root directory")
    _add_trust_flags(p_doc, with_local_bin=True)

    p_trust = subparsers.add_parser(
        "trust",
        help="Record SHA-256 of <root>/peanuts-tester.toml in the local trust store.",
        allow_abbrev=False,
    )
    p_trust.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    p_untrust = subparsers.add_parser(
        "untrust",
        help="Remove <root>/peanuts-tester.toml from the local trust store.",
        allow_abbrev=False,
    )
    p_untrust.add_argument("--root", type=Path, default=None, help="Target repository root directory")

    return parser


def _emit_and_cache(args: argparse.Namespace, report: UnifiedTestReport) -> int:
    save_base_name: str | None = getattr(args, "save_baseline", None)
    if save_base_name is not None and report.coverage is not None:
        save_baseline(report.coverage, root=Path(report.root), name=save_base_name, commit_sha=report.commit_sha)

    fmt: OutputFormat = args.format
    out_text = render_report(
        report,
        fmt=fmt,
        max_failures=args.max_failures,
        max_files=args.max_files,
        only_uncovered=args.only_uncovered,
        changed_only=args.changed_only,
        show_tracebacks=args.tb,
    )
    # Flush stdout BEFORE cache write so cache issues never lose primary output.
    sys.stdout.write(out_text)
    sys.stdout.flush()
    save_cache(report)
    return report_exit_code(report)


def _validate_timeout_override(timeout_s: int | None) -> int | None:
    if timeout_s is None:
        return None
    if timeout_s <= 0 or timeout_s > 86400:
        raise ConfigError("--timeout must be between 1 and 86400 seconds")
    return timeout_s


def _cmd_pytest(args: argparse.Namespace, extra_args: Sequence[str]) -> int:
    cwd = Path.cwd()
    root = resolve_root(args.root, cwd=cwd)
    scopes = normalize_scopes(args.scope, root=root, cwd=cwd, must_exist=True)

    if args.from_files:
        if extra_args:
            raise ConfigError(f"Unexpected extra arguments alongside --from: {list(extra_args)}")
        jpaths = [(p if p.is_absolute() else (cwd / p)) for p in args.from_files]
        for jp in jpaths:
            if not jp.exists():
                raise ConfigError(f"JUnit XML file not found: {jp}")
        report = ingest_artifacts(
            root=root,
            junit_paths=jpaths,
            scopes=scopes,
            allow_no_tests=args.allow_no_tests,
        )
        return _emit_and_cache(args, report)

    builtin = get_builtin_config()
    spec: SuiteSpec = replace(builtin.suites["pytest"], when_exists=(), source="adhoc")
    timeout_ovr = _validate_timeout_override(args.timeout)
    if timeout_ovr is not None:
        spec = replace(spec, timeout_s=timeout_ovr)

    norm_extra = _rewrite_subdir_pytest_targets(extra_args, root=root, cwd=cwd)
    selection = Selection(
        mode="pytest",
        task=None,
        langs=("py",),
        requested_suites=("pytest",),
        selected_suites=("pytest",),
        scopes=scopes,
        extra_args=norm_extra,
        allow_no_tests=args.allow_no_tests,
        explicit=True,
    )
    report = run_tester(
        root=root,
        selection=selection,
        specs=[spec],
        config_sources=("adhoc:pytest",),
        allow_local_bin=not args.no_local_bin,
        require_executed=True,
    )
    return _emit_and_cache(args, report)


def _cmd_coverage(args: argparse.Namespace, extra_args: Sequence[str]) -> int:
    cwd = Path.cwd()
    root = resolve_root(args.root, cwd=cwd)
    fail_under = _validate_pct_opt(args.fail_under, "--fail-under")
    diff_fail_under = _validate_pct_opt(args.diff_fail_under, "--diff-fail-under")

    if args.from_files:
        if extra_args:
            raise ConfigError(f"Unexpected extra arguments alongside --from: {list(extra_args)}")
        scopes = normalize_scopes(args.scope, root=root, cwd=cwd, must_exist=False)
        cpaths = [(p if p.is_absolute() else (cwd / p)) for p in args.from_files]
        jpaths = [(p if p.is_absolute() else (cwd / p)) for p in args.junit_files]
        for p in (*cpaths, *jpaths):
            if not p.exists():
                raise ConfigError(f"Input artifact file not found: {p}")
        report = ingest_artifacts(
            root=root,
            junit_paths=jpaths,
            coverage_paths=cpaths,
            scopes=scopes,
            diff_base=args.diff_base,
            baseline_name=args.compare_baseline,
            fail_under=fail_under,
            diff_fail_under=diff_fail_under,
            allow_no_tests=True,
            commit_sha=args.commit_sha,
        )
        return _emit_and_cache(args, report)

    scopes = normalize_scopes(args.scope, root=root, cwd=cwd, must_exist=True)
    config = load_config(
        root,
        explicit_config=args.config,
        no_repo_config=args.no_repo_config,
        trust_repo_config=args.trust_repo_config,
    )
    suite_id = args.suite or "pytest-cov"
    if suite_id not in config.suites:
        raise ConfigError(f"Unknown coverage suite {suite_id!r}. Available: {sorted(config.suites)}")
    spec = replace(config.suites[suite_id], when_exists=(), optional=False)
    timeout_ovr = _validate_timeout_override(args.timeout)
    if timeout_ovr is not None:
        spec = replace(spec, timeout_s=timeout_ovr)

    norm_extra = (
        _rewrite_subdir_pytest_targets(extra_args, root=root, cwd=cwd) if "py" in spec.langs else tuple(extra_args)
    )
    selection = Selection(
        mode="coverage",
        task=None,
        langs=spec.langs,
        requested_suites=(suite_id,),
        selected_suites=(suite_id,),
        scopes=scopes,
        extra_args=norm_extra,
        diff_base=args.diff_base,
        baseline_name=args.compare_baseline,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
        allow_no_tests=args.allow_no_tests,
        explicit=True,
    )
    allow_local_bin = not (args.no_local_bin or args.no_repo_config)
    report = run_tester(
        root=root,
        selection=selection,
        specs=[spec],
        config_sources=config.sources,
        allow_local_bin=allow_local_bin,
        require_executed=True,
    )
    return _emit_and_cache(args, report)


def _cmd_run(args: argparse.Namespace, extra_args: Sequence[str]) -> int:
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

    suite_ids = _split_csv_args(args.suite)
    scopes = normalize_scopes(args.scope, root=root, cwd=cwd, must_exist=True)
    fail_under = _validate_pct_opt(args.fail_under, "--fail-under")
    diff_fail_under = _validate_pct_opt(args.diff_fail_under, "--diff-fail-under")

    selection, specs = select_suites(
        config,
        task=args.task,
        langs=langs,
        suite_ids=suite_ids,
        scopes=scopes,
        extra_args=extra_args,
        diff_base=args.diff_base,
        baseline_name=args.compare_baseline,
        fail_under_override=fail_under,
        diff_fail_under_override=diff_fail_under,
        allow_no_tests_override=args.allow_no_tests,
    )
    allow_local_bin = not (args.no_local_bin or args.no_repo_config)
    report = run_tester(
        root=root,
        selection=selection,
        specs=specs,
        config_sources=config.sources,
        fail_fast=args.fail_fast,
        allow_local_bin=allow_local_bin,
        require_executed=args.require_executed,
    )
    return _emit_and_cache(args, report)


def _cmd_format(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    fail_under = _validate_pct_opt(args.fail_under, "--fail-under")
    diff_fail_under = _validate_pct_opt(args.diff_fail_under, "--diff-fail-under")
    report_arg: str | None = args.report

    if report_arg == "-":
        report = parse_report_json(sys.stdin.read(), "stdin")
    elif report_arg is not None:
        path = Path(report_arg)
        if not path.is_file():
            raise FormatError(f"Report file not found: {path}")
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise FormatError(f"Failed to read report file {path}: {exc}") from exc
        report = parse_report_json(raw, str(path))
    else:
        root = resolve_root(args.root, cwd=cwd)
        slot = "coverage" if args.coverage_cache else "latest"
        report = load_cache(root=root, slot=slot, allow_latest_fallback=args.latest)

    report_root = Path(report.root)
    suite_ids = _split_csv_args(args.suite)
    scopes = normalize_scopes(args.scope, root=report_root, cwd=cwd, must_exist=False) if args.scope else ()

    filtered = filter_report(
        report,
        suite_ids=suite_ids,
        scopes=scopes,
        diff_base=args.diff_base,
        baseline_name=args.compare_baseline,
        fail_under=fail_under,
        diff_fail_under=diff_fail_under,
    )

    if args.save_baseline is not None:
        if filtered.coverage is None:
            raise FormatError("Cannot save baseline: report contains no coverage data")
        save_baseline(filtered.coverage, root=report_root, name=args.save_baseline, commit_sha=filtered.commit_sha)

    fmt: OutputFormat = args.to
    out_text = render_report(
        filtered,
        fmt=fmt,
        max_failures=args.max_failures,
        max_files=args.max_files,
        only_uncovered=args.only_uncovered,
        changed_only=args.changed_only,
        show_tracebacks=args.tb,
    )
    sys.stdout.write(out_text)
    return report_exit_code(filtered) if args.exit_code else 0


def _cmd_baseline(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    root = resolve_root(args.root, cwd=cwd)
    act = args.baseline_action

    if act == "save":
        if args.from_file is not None:
            cpath = args.from_file if args.from_file.is_absolute() else (cwd / args.from_file)
            if not cpath.exists():
                raise ConfigError(f"Coverage file not found: {cpath}")
            rep = ingest_artifacts(root=root, coverage_paths=[cpath])
        else:
            rep = load_cache(root=root, slot="coverage", allow_latest_fallback=False)
        if rep.coverage is None:
            raise FormatError("No coverage data available to save as baseline")
        path, snap = save_baseline(rep.coverage, root=root, name=args.name, commit_sha=rep.commit_sha)
        sys.stdout.write(f"Saved baseline {snap.name!r} ({snap.line_rate:.2f}% line coverage) -> {path}\n")
        return 0

    if act == "list":
        snaps = list_baselines(root=root)
        sys.stdout.write(render_baselines(snaps, fmt=args.format))
        return 0

    if act == "show":
        snap = load_baseline(root=root, name=args.name)
        import json

        sys.stdout.write(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2) + "\n")
        return 0

    if act == "delete":
        path, deleted = delete_baseline(root=root, name=args.name)
        if deleted:
            sys.stdout.write(f"Deleted baseline {args.name!r} ({path})\n")
        else:
            sys.stdout.write(f"Baseline {args.name!r} did not exist ({path})\n")
        return 0

    raise ConfigError(f"Unknown baseline action: {act!r}")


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
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        head_argv = raw_argv[:sep_idx]
        explicit_extra = raw_argv[sep_idx + 1 :]
    else:
        head_argv = raw_argv
        explicit_extra = []

    parser = build_parser()
    try:
        args, unknown = parser.parse_known_args(head_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if unknown and args.command not in _PASSTHROUGH_COMMANDS:
        print(f"peanuts-tester: error: unrecognized arguments: {' '.join(unknown)}", file=sys.stderr)
        return 2
    if explicit_extra and args.command not in (*_PASSTHROUGH_COMMANDS, "run"):
        print(f"peanuts-tester: error: unexpected '--' passthrough arguments for {args.command!r}", file=sys.stderr)
        return 2

    extra_args = [*unknown, *explicit_extra]

    prev_sigterm = None
    installed_sigterm = False
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _sigterm_to_keyboard_interrupt)
        installed_sigterm = True
    except (ValueError, OSError):
        pass

    try:
        if args.command == "pytest":
            return _cmd_pytest(args, extra_args)
        if args.command in ("coverage", "cov"):
            return _cmd_coverage(args, extra_args)
        if args.command == "run":
            return _cmd_run(args, extra_args)
        if args.command == "format":
            return _cmd_format(args)
        if args.command == "baseline":
            return _cmd_baseline(args)
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "trust":
            return _cmd_trust(args)
        if args.command == "untrust":
            return _cmd_untrust(args)
        raise ConfigError(f"Unknown command: {args.command!r}")
    except TesterError as exc:
        print(f"peanuts-tester: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("peanuts-tester: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except Exception as exc:
        print(f"peanuts-tester: internal error: {exc}", file=sys.stderr)
        return 2
    finally:
        if installed_sigterm and prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass
