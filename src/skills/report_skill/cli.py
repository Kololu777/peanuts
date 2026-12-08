"""CLI entrypoint for the standalone report-skill tool (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from skills._common.skill_bundle import add_install_skill_arguments, parse_providers_arg, run_install_skill_command
from skills.report_skill import __version__
from skills.report_skill.collector import collect_workspace_facts, format_facts_markdown
from skills.report_skill.skill_bundle import (
    SKILL_NAME,
    ScopeKind,
    SkillInstallError,
    check_end_to_end_flow,
    generate_setup_guide,
    install_skill,
)


class CliError(ValueError):
    """Raised on invalid CLI arguments."""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-tool-report-skill",
        description=(
            "Standalone human-review work-report skill (`report-skill`), git workspace facts collector, "
            "and `report-hook -> report-skill` flow checker."
        ),
    )
    parser.add_argument("--version", action="version", version=f"peanuts-tool-report-skill {__version__}")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # collect
    col_p = subparsers.add_parser(
        "collect",
        help="Collect real git diff/status facts and recommend an adaptive report depth tier.",
    )
    col_p.add_argument("--cwd", help="Workspace directory to inspect (default: current directory).")
    col_p.add_argument("--base", dest="base_ref", help="Git ref to diff against (default: HEAD).")
    col_p.add_argument("--no-untracked", action="store_true", help="Exclude untracked files from metrics.")
    col_p.add_argument("--json", action="store_true", dest="as_json", help="Print machine-readable JSON.")

    # install-skill
    inst_p = subparsers.add_parser(
        "install-skill",
        help="Install the bundled `report-skill` for agy / Claude Code / Codex CLI.",
    )
    add_install_skill_arguments(inst_p, skill_name=SKILL_NAME)

    # check-flow
    chk_p = subparsers.add_parser(
        "check-flow",
        help="Verify end-to-end readiness of `report-hook -> report-skill` and the artifacts directory.",
    )
    chk_p.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    chk_p.add_argument("--scope", choices=["global", "project"], default="global", help="Skill scope to check.")
    chk_p.add_argument("--project-root", help="Project root when --scope project is used.")
    chk_p.add_argument("--artifacts-dir", help="Artifacts output directory to verify.")
    chk_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # guide
    guide_p = subparsers.add_parser(
        "guide",
        help="Generate a copy-pasteable Markdown guide for the auto-report pipeline.",
    )
    guide_p.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    guide_p.add_argument("--scope", choices=["global", "project"], default="global", help="Target skill scope.")
    guide_p.add_argument("--repo", dest="repo_url", help="Git repository URL for `uvx` pinning.")
    guide_p.add_argument("--ref", dest="git_ref", help="Git commit SHA or tag for `uvx` pinning.")
    guide_p.add_argument("--command", dest="base_command", help="Override runner command instead of `uvx`.")
    guide_p.add_argument("-o", "--output", help="Write Markdown guide to this file instead of stdout.")

    return parser


def _cmd_collect(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd else None
    facts = collect_workspace_facts(
        cwd=cwd,
        base_ref=args.base_ref,
        include_untracked=not bool(args.no_untracked),
    )
    if args.as_json:
        print(json.dumps(facts.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_facts_markdown(facts))
    return 0


def _cmd_install_skill(args: argparse.Namespace) -> int:
    return run_install_skill_command(args, install_fn=install_skill, error_cls=CliError)


def _cmd_check_flow(args: argparse.Namespace) -> int:
    providers = parse_providers_arg(args.providers, error_cls=CliError)
    scope: ScopeKind = "project" if args.scope == "project" else "global"
    project_root = Path(args.project_root).expanduser().resolve() if args.project_root else None
    artifacts_dir = Path(args.artifacts_dir).expanduser().resolve() if args.artifacts_dir else None

    items = check_end_to_end_flow(
        providers=providers,
        scope=scope,
        project_root=project_root,
        artifacts_dir=artifacts_dir,
    )
    has_missing = any(item.status == "missing" for item in items)

    if args.as_json:
        print(
            json.dumps(
                {"ready": not has_missing, "checks": [i.to_dict() for i in items]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if has_missing else 0

    for item in items:
        badge = item.status.upper()
        print(f"[{badge:7}] {item.name}: {item.detail}")
        if item.hint:
            print(f"          -> {item.hint}")
    return 1 if has_missing else 0


def _cmd_guide(args: argparse.Namespace) -> int:
    providers = parse_providers_arg(args.providers, error_cls=CliError)
    scope: ScopeKind = "project" if args.scope == "project" else "global"
    md = generate_setup_guide(
        providers=providers,
        scope=scope,
        base_command=args.base_command,
        repo_url=args.repo_url,
        ref=args.git_ref,
    )
    if args.output:
        out_path = Path(args.output).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        print(f"Wrote setup guide to {out_path.resolve()}")
    else:
        print(md)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "collect":
            return _cmd_collect(args)
        if args.subcommand == "install-skill":
            return _cmd_install_skill(args)
        if args.subcommand == "check-flow":
            return _cmd_check_flow(args)
        if args.subcommand == "guide":
            return _cmd_guide(args)
        parser.error(f"Unknown subcommand: {args.subcommand}")
    except (CliError, SkillInstallError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
