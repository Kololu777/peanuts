"""CLI entry point for Agent Vlog Replay (`pvlog` / `peanuts-toy-vlog`)."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path
from typing import Literal, cast

from toys.vlog.models import ProviderKind
from toys.vlog.parser import build_demo_timeline, discover_latest_transcript, parse_transcript_file
from toys.vlog.renderer import render_vlog_html


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pvlog",
        description="Reconstruct AI agent transcripts (agy / claude / codex) into a x10 dopamine Vlog HTML player.",
    )
    parser.add_argument(
        "transcript",
        nargs="?",
        help="Path to a transcript JSONL file (agy / claude / codex). Omit when using --latest or --demo.",
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        help="Automatically pick the latest local transcript from ~/.gemini/antigravity-cli, ~/.claude, or ~/.codex.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Generate a built-in demo Vlog showcasing Sub-agent, Skill, and ALL GREEN dopamine effects.",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "agy", "claude", "codex"),
        default="auto",
        help="Force provider parser (default: auto).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output HTML (or JSON with --json) file path. Defaults to ./agent-vlog-<name>.html.",
    )
    parser.add_argument(
        "--speed",
        type=float,
        default=10.0,
        help="Default playback speed multiplier (default: 10.0).",
    )
    parser.add_argument(
        "--title",
        type=str,
        default=None,
        help="Custom title shown in the Vlog HUD.",
    )
    parser.add_argument(
        "--no-redact",
        action="store_true",
        help="Disable automatic secret/path redaction (redaction is ON by default).",
    )
    parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Do not auto-merge sibling sub-agent transcript JSONL files.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Write normalized timeline JSON instead of standalone HTML.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        dest="open_browser",
        help="Open the generated HTML file in the default browser.",
    )
    return parser


def _default_output_path(source_label: str, *, emit_json: bool) -> Path:
    safe_stem = (
        "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "-" for ch in source_label).strip("-") or "session"
    )
    ext = ".json" if emit_json else ".html"
    return Path.cwd() / f"agent-vlog-{safe_stem[:32]}{ext}"


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    speed = max(0.5, min(100.0, float(args.speed)))
    redact = not bool(args.no_redact)
    include_subagents = not bool(args.no_subagents)

    if args.demo:
        timeline = build_demo_timeline(default_speed=speed)
        if args.title:
            timeline.title = args.title
        source_label = "demo"
    else:
        target_path: Path | None = None
        if args.transcript:
            target_path = Path(args.transcript).expanduser()
        elif args.latest:
            target_path = discover_latest_transcript(provider=args.provider)
            if target_path is None:
                print(
                    "pvlog: no transcript JSONL found for --latest. Try passing a path or --demo.",
                    file=sys.stderr,
                )
                return 2
        else:
            parser.print_help(sys.stderr)
            return 2

        if not target_path.is_file():
            print(f"pvlog: transcript file not found: {target_path}", file=sys.stderr)
            return 2

        provider_arg: ProviderKind | None = None
        if args.provider != "auto":
            provider_arg = cast(Literal["agy", "claude", "codex"], args.provider)

        timeline = parse_transcript_file(
            target_path,
            provider=provider_arg,
            title=args.title,
            default_speed=speed,
            redact=redact,
            include_subagents=include_subagents,
        )
        source_label = target_path.stem

    out_path = (
        args.output.expanduser()
        if args.output is not None
        else _default_output_path(source_label, emit_json=bool(args.emit_json))
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.emit_json:
        out_path.write_text(json.dumps(timeline.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        out_path.write_text(render_vlog_html(timeline), encoding="utf-8")

    st = timeline.stats
    print(
        f"[pvlog] Generated {out_path} "
        f"(provider={timeline.provider}, events={st.event_count}, "
        f"real={st.total_real_seconds}s, subagents={st.subagent_spawns}, skills={st.skill_triggers})"
    )

    if args.open_browser and not args.emit_json:
        webbrowser.open(out_path.resolve().as_uri())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
