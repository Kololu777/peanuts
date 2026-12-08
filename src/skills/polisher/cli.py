"""CLI entrypoint for `peanuts-skill-polish` / `peanuts-polisher` / `plsh` (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from skills.polisher import __version__
from skills.polisher.applier import apply_triaged_plan, render_execution_report_markdown
from skills.polisher.ast_inspector import inspect_targets, render_inspection_markdown
from skills.polisher.lenses import ALL_LENSES, build_scout_jobs, generate_agy_workflow_script
from skills.polisher.models import TriagedItem
from skills.polisher.scout_runner import DEFAULT_AGY_MODELS, parse_raw_scout_runs, run_parallel_scouts
from skills.polisher.triage import render_plan_markdown, triage_candidates


def _parse_csv(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not raw or raw.strip().lower() == "default":
        return default
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or default


def _write_output(text: str, output_path: str | None) -> None:
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _add_common_scout_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("targets", nargs="*", help="Target Python files or directories (default: non-test repo files)")
    sub.add_argument("--root", default=".", help="Repository root directory (default: .)")
    sub.add_argument(
        "--models",
        default=",".join(DEFAULT_AGY_MODELS),
        help=f"Comma-separated agy model IDs (default: {','.join(DEFAULT_AGY_MODELS)})",
    )
    sub.add_argument(
        "--lenses",
        default=",".join(ALL_LENSES),
        help=f"Comma-separated scout lenses (default: {','.join(ALL_LENSES)})",
    )
    sub.add_argument(
        "--fanout",
        choices=("fast", "balanced", "full"),
        default="balanced",
        help="Parallel scout density per lens: fast (1x), balanced (2x diverse models), full (all models x all lenses)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-skill-polish",
        description="AST-guided parallel Python code polisher (`plsh` / `peanuts-skill-polish`).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # 1. inspect
    p_inspect = subparsers.add_parser(
        "inspect",
        help="Deterministically analyze file-closed helpers, repo/test symbol locks, and AST roughness anchors.",
    )
    p_inspect.add_argument("targets", nargs="*", help="Target Python files or directories")
    p_inspect.add_argument("--root", default=".", help="Repository root directory (default: .)")
    p_inspect.add_argument("--format", choices=("json", "md", "markdown"), default="json", help="Output format")
    p_inspect.add_argument("-o", "--output", default=None, help="Optional output file path")

    # 2. prompts (also generates `agy` `run_workflow` script!)
    p_prompts = subparsers.add_parser(
        "prompts",
        help="Build parallel scout jobs and optionally generate an Antigravity `run_workflow` Python script.",
    )
    _add_common_scout_args(p_prompts)
    p_prompts.add_argument(
        "--workflow-out",
        default=None,
        help="Write a ready-to-run `run_workflow` Python script to this path",
    )
    p_prompts.add_argument(
        "--results-out",
        default=None,
        help="Target JSON path where the generated `run_workflow` script writes raw scout findings",
    )
    p_prompts.add_argument("-o", "--output", default=None, help="Optional output file path for jobs JSON")

    # 3. triage
    p_triage = subparsers.add_parser(
        "triage",
        help="Deduplicate raw scout outputs and classify into `auto_fix` vs `escalate` via AST contract checks.",
    )
    p_triage.add_argument("targets", nargs="*", help="Target Python files or directories")
    p_triage.add_argument("--root", default=".", help="Repository root directory (default: .)")
    p_triage.add_argument("--raw", required=True, help="Path to raw scout results JSON (`runs` or `candidates`)")
    p_triage.add_argument("--format", choices=("json", "md", "markdown"), default="json", help="Output format")
    p_triage.add_argument("-o", "--output", default=None, help="Optional output file path for plan JSON/Markdown")

    # 4. scout
    p_scout = subparsers.add_parser(
        "scout",
        help="Run parallel `agy` subscription scouts and deterministically triage findings into a plan.",
    )
    _add_common_scout_args(p_scout)
    p_scout.add_argument("--workers", type=int, default=8, help="Max concurrent `agy` scout subprocesses (default: 8)")
    p_scout.add_argument("--timeout", type=float, default=90.0, help="Per-scout timeout in seconds (default: 90)")
    p_scout.add_argument("--agy-bin", default="agy", help="Path or name of `agy` binary (default: agy)")
    p_scout.add_argument("--raw-out", default=None, help="Optional file path to save raw scout responses JSON")
    p_scout.add_argument("--format", choices=("json", "md", "markdown"), default="json", help="Output format")
    p_scout.add_argument("-o", "--output", default=None, help="Optional output file path")

    # 5. apply
    p_apply = subparsers.add_parser(
        "apply",
        help="Apply `auto_fix` hunks one-by-one with verification gates and automatic rollback on failure.",
    )
    p_apply.add_argument("--root", default=".", help="Repository root directory (default: .)")
    p_apply.add_argument("--plan", required=True, help="Path to triaged plan JSON produced by `scout` or `triage`")
    p_apply.add_argument("--only", default=None, help="Optional comma-separated item IDs to apply (e.g. P001,P002)")
    p_apply.add_argument(
        "--verify-cmd",
        action="append",
        default=None,
        help="Explicit verification command to run after each hunk (repeatable; defaults to auto-detected ruff/ty/pytest)",
    )
    p_apply.add_argument(
        "--verify-timeout", type=float, default=90.0, help="Verification command timeout (default: 90s)"
    )
    p_apply.add_argument("--dry-run", action="store_true", help="Check AST validity without modifying files on disk")
    p_apply.add_argument("--format", choices=("json", "md", "markdown"), default="md", help="Output format")
    p_apply.add_argument("-o", "--output", default=None, help="Optional output file path")

    # 6. run (all-in-one: inspect -> parallel scout -> triage -> per-hunk verified apply)
    p_run = subparsers.add_parser(
        "run",
        help="End-to-end pipeline: AST inspect -> parallel `agy` scouts -> triage -> verified auto-fix + escalations.",
    )
    _add_common_scout_args(p_run)
    p_run.add_argument("--workers", type=int, default=8, help="Max concurrent `agy` scout subprocesses (default: 8)")
    p_run.add_argument("--timeout", type=float, default=90.0, help="Per-scout timeout in seconds (default: 90)")
    p_run.add_argument("--agy-bin", default="agy", help="Path or name of `agy` binary (default: agy)")
    p_run.add_argument(
        "--verify-cmd",
        action="append",
        default=None,
        help="Explicit verification command to run after each hunk (repeatable)",
    )
    p_run.add_argument("--verify-timeout", type=float, default=90.0, help="Verification command timeout (default: 90s)")
    p_run.add_argument("--dry-run", action="store_true", help="Run scouts & triage without modifying files on disk")
    p_run.add_argument("--plan-out", default=None, help="Optional file path to save the intermediate triage plan JSON")
    p_run.add_argument("--format", choices=("json", "md", "markdown"), default="md", help="Output format")
    p_run.add_argument("-o", "--output", default=None, help="Optional output file path")

    return parser


def _serialize_plan_payload(
    inspections_count: int,
    jobs_count: int,
    raw_count: int,
    items: list[TriagedItem],
) -> dict[str, Any]:
    auto_items = [i for i in items if i.decision == "auto_fix"]
    esc_items = [i for i in items if i.decision == "escalate"]
    return {
        "schema": "peanuts.polisher.plan.v1",
        "summary": {
            "inspected_files": inspections_count,
            "scout_jobs": jobs_count,
            "raw_candidates": raw_count,
            "auto_fix_count": len(auto_items),
            "escalate_count": len(esc_items),
        },
        "items": [i.to_dict() for i in items],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"error: root directory not found: {root}", file=sys.stderr)
        return 2

    cmd = args.command

    if cmd == "inspect":
        inspections = inspect_targets(root, list(args.targets))
        if args.format in ("md", "markdown"):
            rendered = render_inspection_markdown(inspections)
        else:
            payload = {
                "schema": "peanuts.polisher.inspect.v1",
                "files": [i.to_dict() for i in inspections],
            }
            rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        _write_output(rendered, args.output)
        return 0

    if cmd == "prompts":
        inspections = inspect_targets(root, list(args.targets))
        models = _parse_csv(args.models, DEFAULT_AGY_MODELS)
        lenses = _parse_csv(args.lenses, ALL_LENSES)
        jobs = build_scout_jobs(root, inspections, models=models, lenses=lenses, fanout=args.fanout)

        if args.workflow_out:
            wf_path = Path(args.workflow_out).resolve()
            res_path = (
                Path(args.results_out).resolve() if args.results_out else wf_path.with_name("polisher_raw_scouts.json")
            )
            script_src = generate_agy_workflow_script(jobs, res_path)
            wf_path.parent.mkdir(parents=True, exist_ok=True)
            wf_path.write_text(script_src, encoding="utf-8")

        payload = {
            "schema": "peanuts.polisher.jobs.v1",
            "job_count": len(jobs),
            "workflow_out": str(Path(args.workflow_out).resolve()) if args.workflow_out else None,
            "results_out": (
                str(Path(args.results_out).resolve())
                if args.results_out
                else str(Path(args.workflow_out).resolve().with_name("polisher_raw_scouts.json"))
                if args.workflow_out
                else None
            ),
            "jobs": [j.to_dict() for j in jobs],
        }
        if args.output or not args.workflow_out:
            _write_output(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", args.output)
        else:
            # Compact confirmation when writing workflow script directly
            summary = {
                "job_count": len(jobs),
                "workflow_out": payload["workflow_out"],
                "results_out": payload["results_out"],
            }
            sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")
        return 0

    if cmd == "triage":
        raw_path = Path(args.raw)
        if not raw_path.is_file():
            print(f"error: raw scout file not found: {raw_path}", file=sys.stderr)
            return 2
        try:
            raw_payload = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error: failed to read raw scout JSON: {exc}", file=sys.stderr)
            return 2

        candidates = parse_raw_scout_runs(raw_payload)
        targets = list(args.targets) if args.targets else sorted({c.file for c in candidates if c.file})
        inspections = inspect_targets(root, targets)
        items = triage_candidates(root, inspections, candidates)
        runs_list = raw_payload.get("runs") if isinstance(raw_payload, dict) else None
        jobs_cnt = len(runs_list) if isinstance(runs_list, list) else 1

        plan_dict = _serialize_plan_payload(len(inspections), jobs_cnt, len(candidates), items)
        rendered = (
            render_plan_markdown(items)
            if args.format in ("md", "markdown")
            else json.dumps(plan_dict, indent=2, ensure_ascii=False) + "\n"
        )
        _write_output(rendered, args.output)
        return 0

    if cmd == "scout":
        inspections = inspect_targets(root, list(args.targets))
        models = _parse_csv(args.models, DEFAULT_AGY_MODELS)
        lenses = _parse_csv(args.lenses, ALL_LENSES)
        jobs = build_scout_jobs(root, inspections, models=models, lenses=lenses, fanout=args.fanout)
        raw_runs = run_parallel_scouts(
            jobs,
            max_workers=args.workers,
            timeout_seconds=args.timeout,
            agy_bin=args.agy_bin,
        )
        if args.raw_out:
            rp = Path(args.raw_out)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(raw_runs, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        candidates = parse_raw_scout_runs(raw_runs)
        items = triage_candidates(root, inspections, candidates)
        plan_dict = _serialize_plan_payload(len(inspections), len(jobs), len(candidates), items)
        rendered = (
            render_plan_markdown(items)
            if args.format in ("md", "markdown")
            else json.dumps(plan_dict, indent=2, ensure_ascii=False) + "\n"
        )
        _write_output(rendered, args.output)
        return 0

    if cmd == "apply":
        plan_path = Path(args.plan)
        if not plan_path.is_file():
            print(f"error: plan file not found: {plan_path}", file=sys.stderr)
            return 2
        try:
            plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error: invalid plan JSON: {exc}", file=sys.stderr)
            return 2

        raw_items = plan_data.get("items") if isinstance(plan_data, dict) else None
        if not isinstance(raw_items, list):
            print("error: plan JSON missing 'items' list", file=sys.stderr)
            return 2

        items = [TriagedItem.from_dict(x) for x in raw_items if isinstance(x, dict)]
        only_ids = {part.strip() for part in args.only.split(",") if part.strip()} if args.only else None
        records, escalations = apply_triaged_plan(
            root,
            items,
            only_ids=only_ids,
            verify_cmds=args.verify_cmd,
            dry_run=args.dry_run,
            verify_timeout=args.verify_timeout,
        )
        if args.format in ("md", "markdown"):
            rendered = render_execution_report_markdown(records, escalations)
        else:
            out_payload = {
                "schema": "peanuts.polisher.report.v1",
                "applied_records": [r.to_dict() for r in records],
                "escalated_items": [e.to_dict() for e in escalations],
            }
            rendered = json.dumps(out_payload, indent=2, ensure_ascii=False) + "\n"
        _write_output(rendered, args.output)
        return 0

    if cmd == "run":
        inspections = inspect_targets(root, list(args.targets))
        models = _parse_csv(args.models, DEFAULT_AGY_MODELS)
        lenses = _parse_csv(args.lenses, ALL_LENSES)
        jobs = build_scout_jobs(root, inspections, models=models, lenses=lenses, fanout=args.fanout)
        raw_runs = run_parallel_scouts(
            jobs,
            max_workers=args.workers,
            timeout_seconds=args.timeout,
            agy_bin=args.agy_bin,
        )
        candidates = parse_raw_scout_runs(raw_runs)
        items = triage_candidates(root, inspections, candidates)
        plan_dict = _serialize_plan_payload(len(inspections), len(jobs), len(candidates), items)

        if args.plan_out:
            pp = Path(args.plan_out)
            pp.parent.mkdir(parents=True, exist_ok=True)
            pp.write_text(json.dumps(plan_dict, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        records, escalations = apply_triaged_plan(
            root,
            items,
            verify_cmds=args.verify_cmd,
            dry_run=args.dry_run,
            verify_timeout=args.verify_timeout,
        )
        if args.format in ("md", "markdown"):
            rendered = render_execution_report_markdown(records, escalations)
        else:
            out_payload = {
                "schema": "peanuts.polisher.report.v1",
                "summary": plan_dict["summary"],
                "applied_records": [r.to_dict() for r in records],
                "escalated_items": [e.to_dict() for e in escalations],
            }
            rendered = json.dumps(out_payload, indent=2, ensure_ascii=False) + "\n"
        _write_output(rendered, args.output)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
