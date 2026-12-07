"""CLI entrypoint for peanuts-tool-dead-code."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from skills.dead_code import __version__
from skills.dead_code.collector import collect_report, render_markdown


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-tool-dead-code",
        description="Collect dead code candidates across Python, JS/TS, and Rust.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--scope", default=None, help="Optional subdirectory or file to scope findings")
    parser.add_argument(
        "--lang",
        default="auto",
        help="Comma-separated languages: auto, python, js, rust (default: auto)",
    )
    parser.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format")
    parser.add_argument("--output", default=None, help="Optional output file path")
    parser.add_argument("--min-confidence", type=int, default=60, help="Vulture min confidence (default: 60)")
    parser.add_argument("--fast", action="store_true", help="Skip second-pass test-only differential scans")
    parser.add_argument("--no-git", action="store_true", help="Skip git last-touched-days enrichment")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"error: root directory not found: {root}", file=sys.stderr)
        return 2

    languages: list[str] | None = None
    if args.lang != "auto":
        languages = [x.strip().lower() for x in args.lang.split(",") if x.strip()]

    report = collect_report(
        root,
        scope=args.scope,
        languages=languages,
        min_confidence=args.min_confidence,
        fast=args.fast,
        use_git=not args.no_git,
    )

    rendered = (
        render_markdown(report)
        if args.format == "markdown"
        else json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    )
    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
