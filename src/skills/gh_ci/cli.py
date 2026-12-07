"""CLI entrypoint for `skills.gh_ci` (`peanuts-skill-gh-ci`, stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path

from skills.gh_ci import __version__
from skills.gh_ci.formatter import format_ci_report_markdown, format_pr_list_markdown
from skills.gh_ci.gh_client import (
    CommandRunner,
    GHCIError,
    HttpFetcher,
    default_command_runner,
    default_http_fetcher,
    fetch_pr_ci_report,
    list_open_prs_ci,
    watch_pr_ci,
)
from skills.gh_ci.skill_bundle import (
    ALL_PROVIDERS,
    ProviderName,
    ScopeKind,
    SkillInstallError,
    install_skill,
)


class CliError(ValueError):
    """Raised on invalid CLI arguments."""


def _parse_providers_arg(raw: str) -> tuple[ProviderName, ...]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise CliError("--providers must specify at least one of: agy, claude, codex, all")
    selected: list[ProviderName] = []
    for part in parts:
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise CliError(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    return tuple(selected)


def _add_common_gh_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-R", "--repo", help="Target GitHub repository (`owner/repo`). Defaults to current git repo.")
    parser.add_argument("--cwd", help="Working directory for running `gh` (default: current directory).")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-skill-gh-ci",
        description=(
            "Inspect GitHub PR CI checks (GitHub Actions + Buildkite / external statuses), "
            "step breakdowns, annotations, and failed log excerpts via `gh` CLI (stdlib only)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    # status
    st_p = sub.add_parser(
        "status",
        help="Show Buildkite-style CI overview, step breakdown, annotations, and failed log excerpts for a PR.",
    )
    st_p.add_argument("pr", nargs="?", help="PR number, URL, or branch (defaults to current branch PR).")
    _add_common_gh_args(st_p)
    st_p.add_argument("--all-steps", action="store_true", help="Fetch step breakdowns for passing checks too.")
    st_p.add_argument("--no-logs", action="store_true", help="Skip fetching failed job log excerpts.")
    st_p.add_argument(
        "--max-log-lines",
        type=int,
        default=80,
        help="Maximum lines per failed job log excerpt (default: 80).",
    )
    st_p.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown).",
    )
    st_p.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Exit with code 1 when overall CI status is `failing`.",
    )

    # list
    ls_p = sub.add_parser("list", help="List Pull Requests and their rolled-up CI statuses.")
    _add_common_gh_args(ls_p)
    ls_p.add_argument("--author", help="Filter PRs by author login (or `@me`).")
    ls_p.add_argument("--state", choices=["open", "closed", "merged", "all"], default="open", help="PR state filter.")
    ls_p.add_argument("--limit", type=int, default=20, help="Maximum number of PRs to fetch (default: 20).")
    ls_p.add_argument(
        "--only",
        choices=["passing", "failing", "pending", "none"],
        help="Only show PRs matching this overall CI status.",
    )
    ls_p.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown).",
    )

    # logs
    lg_p = sub.add_parser("logs", help="Print failed job log excerpts (or filter by check name) for a PR.")
    lg_p.add_argument("pr", nargs="?", help="PR number, URL, or branch (defaults to current branch PR).")
    _add_common_gh_args(lg_p)
    lg_p.add_argument("--check", help="Case-insensitive substring filter on check/workflow name.")
    lg_p.add_argument(
        "--max-log-lines",
        type=int,
        default=120,
        help="Maximum lines per failed job log excerpt (default: 120).",
    )
    lg_p.add_argument("--json", action="store_true", dest="as_json", help="Print machine-readable JSON output.")

    # watch
    wt_p = sub.add_parser("watch", help="Poll PR CI until completion and print the final report.")
    wt_p.add_argument("pr", nargs="?", help="PR number, URL, or branch (defaults to current branch PR).")
    _add_common_gh_args(wt_p)
    wt_p.add_argument("--interval", type=float, default=15.0, help="Polling interval in seconds (default: 15).")
    wt_p.add_argument(
        "--timeout",
        type=float,
        default=900.0,
        help="Maximum wait time in seconds; 0 disables timeout (default: 900).",
    )
    wt_p.add_argument(
        "--none-grace",
        type=float,
        default=30.0,
        help="Seconds to keep waiting when no checks are registered yet (default: 30).",
    )
    wt_p.add_argument("--no-logs", action="store_true", help="Skip fetching failed logs after CI fails.")
    wt_p.add_argument("--max-log-lines", type=int, default=80, help="Maximum log lines on failure (default: 80).")
    wt_p.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown).",
    )

    # install-skill
    inst_p = sub.add_parser(
        "install-skill",
        help="Install the bundled `gh-ci-check` skill for agy / Claude Code / Codex CLI.",
    )
    inst_p.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    inst_p.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help="Install globally or into the current project (default: global).",
    )
    inst_p.add_argument("--project-root", help="Project root when --scope project is used.")
    inst_p.add_argument("--symlink", action="store_true", help="Create symlinks instead of copying files.")
    inst_p.add_argument("--force", action="store_true", help="Overwrite existing skill directories.")
    inst_p.add_argument("--dry-run", action="store_true", help="Show planned changes without modifying disk.")
    inst_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    return parser


def _resolve_cwd(raw: str | None) -> Path | None:
    if not raw:
        return None
    return Path(raw).expanduser()


def _cmd_status(
    args: argparse.Namespace,
    *,
    runner: CommandRunner,
    http_fetcher: HttpFetcher,
) -> int:
    if int(args.max_log_lines) < 1:
        raise CliError("--max-log-lines must be >= 1")
    cwd = _resolve_cwd(args.cwd)
    report = fetch_pr_ci_report(
        args.pr,
        repo=args.repo,
        cwd=cwd,
        include_failed_logs=not bool(args.no_logs),
        include_all_steps=bool(args.all_steps),
        max_log_lines=int(args.max_log_lines),
        runner=runner,
        http_fetcher=http_fetcher,
    )
    if args.format == "json":
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_ci_report_markdown(report), end="")
    if args.fail_on_error and report.overall == "failing":
        return 1
    return 0


def _cmd_list(args: argparse.Namespace, *, runner: CommandRunner) -> int:
    if int(args.limit) < 1:
        raise CliError("--limit must be >= 1")
    cwd = _resolve_cwd(args.cwd)
    entries = list_open_prs_ci(
        repo=args.repo,
        author=args.author,
        state=args.state,
        limit=int(args.limit),
        only=args.only,
        cwd=cwd,
        runner=runner,
    )
    if args.format == "json":
        print(
            json.dumps(
                {"count": len(entries), "prs": [e.to_dict() for e in entries]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(format_pr_list_markdown(entries), end="")
    return 0


def _cmd_logs(
    args: argparse.Namespace,
    *,
    runner: CommandRunner,
    http_fetcher: HttpFetcher,
) -> int:
    if int(args.max_log_lines) < 1:
        raise CliError("--max-log-lines must be >= 1")
    cwd = _resolve_cwd(args.cwd)
    report = fetch_pr_ci_report(
        args.pr,
        repo=args.repo,
        cwd=cwd,
        include_failed_logs=True,
        include_all_steps=False,
        max_log_lines=int(args.max_log_lines),
        runner=runner,
        http_fetcher=http_fetcher,
    )
    query = (args.check or "").strip().lower()
    matched = [
        c
        for c in report.checks
        if (c.bucket in ("fail", "cancel") or c.log_excerpt)
        and (not query or query in c.name.lower() or (c.workflow_name is not None and query in c.workflow_name.lower()))
    ]

    if args.as_json:
        print(
            json.dumps(
                {
                    "pr": report.pr.to_dict(),
                    "overall": report.overall,
                    "logs": [
                        {
                            "name": c.name,
                            "workflow_name": c.workflow_name,
                            "workflow_path": c.workflow_path,
                            "provider": c.provider,
                            "bucket": c.bucket,
                            "url": c.url,
                            "annotations": [a.to_dict() for a in c.annotations],
                            "log_excerpt": c.log_excerpt,
                            "external_hint": c.external_hint,
                        }
                        for c in matched
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    from skills.gh_ci.formatter import _safe_code_fence, _safe_markdown_url, _sanitize_inline
    from skills.gh_ci.models import strip_ansi

    if not matched:
        print(f"No failed checks found for PR #{report.pr.number} (overall: {report.overall}).")
        return 0

    for chk in matched:
        header = f"=== [{chk.bucket.upper()}] {_sanitize_inline(chk.name)}"
        if chk.workflow_name:
            header += f" ({_sanitize_inline(chk.workflow_name)})"
        header += " ==="
        print(header)
        if chk.workflow_path:
            print(f"workflow: {_sanitize_inline(chk.workflow_path)}")
        safe_url = _safe_markdown_url(chk.url)
        if safe_url:
            print(f"url: {safe_url}")
        for ann in chk.annotations:
            safe_path = _sanitize_inline(ann.path)
            loc = f"{safe_path}:{ann.start_line}" if ann.start_line is not None else safe_path
            print(f"annotation [{_sanitize_inline(ann.annotation_level)}]: {loc}: {_sanitize_inline(ann.message)}")
        if chk.log_excerpt:
            cleaned_excerpt = strip_ansi(chk.log_excerpt)
            fence = _safe_code_fence(cleaned_excerpt)
            print("--- untrusted CI log excerpt ---")
            print(f"{fence}text")
            print(cleaned_excerpt)
            print(fence)
        elif chk.external_hint:
            print(f"hint: {_sanitize_inline(chk.external_hint)}")
        else:
            print("(no log excerpt available)")
        print()
    return 0


def _cmd_watch(
    args: argparse.Namespace,
    *,
    runner: CommandRunner,
    http_fetcher: HttpFetcher,
) -> int:
    if int(args.max_log_lines) < 1:
        raise CliError("--max-log-lines must be >= 1")
    interval = float(args.interval)
    timeout = float(args.timeout)
    none_grace = float(args.none_grace)
    if not math.isfinite(interval) or interval <= 0:
        raise CliError("--interval must be a positive finite number")
    if not math.isfinite(timeout) or timeout < 0:
        raise CliError("--timeout must be a non-negative finite number")
    if not math.isfinite(none_grace) or none_grace < 0:
        raise CliError("--none-grace must be a non-negative finite number")
    cwd = _resolve_cwd(args.cwd)

    def _on_poll(rep: object, attempt: int) -> None:
        # Print concise progress lines to stderr so stdout remains clean Markdown/JSON.
        from skills.gh_ci.models import CIReport

        if isinstance(rep, CIReport):
            print(
                f"[poll #{attempt}] PR #{rep.pr.number}: {rep.overall.upper()} "
                f"(pass={rep.counts['pass']} fail={rep.counts['fail']} pending={rep.counts['pending']})",
                file=sys.stderr,
            )

    report, timed_out = watch_pr_ci(
        args.pr,
        repo=args.repo,
        cwd=cwd,
        interval_seconds=max(1.0, interval),
        timeout_seconds=timeout,
        none_grace_seconds=none_grace,
        include_failed_logs=not bool(args.no_logs),
        max_log_lines=int(args.max_log_lines),
        on_poll=_on_poll,
        runner=runner,
        http_fetcher=http_fetcher,
    )
    if args.format == "json":
        payload = report.to_dict()
        payload["timed_out"] = timed_out
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_ci_report_markdown(report), end="")
        if timed_out:
            print("\n> Timed out while checks were still pending.", file=sys.stderr)

    if timed_out:
        return 3
    if report.overall == "failing":
        return 1
    if report.overall == "none":
        return 4
    if report.overall != "passing":
        return 2
    return 0


def _cmd_install_skill(args: argparse.Namespace) -> int:
    providers = _parse_providers_arg(args.providers)
    scope: ScopeKind = "project" if args.scope == "project" else "global"
    project_root = Path(args.project_root).expanduser().resolve() if args.project_root else None
    results = install_skill(
        providers=providers,
        scope=scope,
        project_root=project_root,
        symlink=bool(args.symlink),
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    if args.as_json:
        print(
            json.dumps(
                {
                    "results": [
                        {
                            "provider": r.provider,
                            "target_dir": str(r.target_dir),
                            "mode": r.mode,
                            "status": r.status,
                            "files": list(r.files),
                        }
                        for r in results
                    ]
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    for res in results:
        print(f"[{res.status}] {res.provider}: {res.target_dir} ({res.mode})")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner = default_command_runner,
    http_fetcher: HttpFetcher = default_http_fetcher,
) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "status":
            return _cmd_status(args, runner=runner, http_fetcher=http_fetcher)
        if args.subcommand == "list":
            return _cmd_list(args, runner=runner)
        if args.subcommand == "logs":
            return _cmd_logs(args, runner=runner, http_fetcher=http_fetcher)
        if args.subcommand == "watch":
            return _cmd_watch(args, runner=runner, http_fetcher=http_fetcher)
        if args.subcommand == "install-skill":
            return _cmd_install_skill(args)
        parser.error(f"Unknown subcommand: {args.subcommand}")
    except (CliError, GHCIError, SkillInstallError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0
