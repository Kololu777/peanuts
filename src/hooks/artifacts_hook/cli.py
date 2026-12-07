"""CLI entrypoint for `hooks.artifacts_hook` (`peanuts-hook-artifacts`, stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from hooks.artifacts_hook import __version__
from hooks.artifacts_hook.config import (
    DEFAULT_ARTIFACTS_DIR,
    ArtifactsHookConfig,
    ConfigError,
    load_config,
    render_message,
)

ProviderName = Literal["agy", "claude", "codex"]
ALL_PROVIDERS: tuple[ProviderName, ...] = ("agy", "claude", "codex")

DEFAULT_EXAMPLE_TOML = f"""# Peanuts standalone artifacts-hook configuration (SessionStart)
# ユーザー向けの読み物・図解 HTML 成果物の共通保存先ディレクトリを指定します。

enabled = true
dir = "{DEFAULT_ARTIFACTS_DIR}"
"""


def format_session_start_response(provider: ProviderName, message: str | None) -> dict[str, object]:
    """Build the provider-specific JSON response for a `SessionStart` hook."""
    if not message:
        return {}
    if provider == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": message,
        }
    }


def _resolve_config_path(raw_path: str | None) -> Path:
    candidate = raw_path or os.environ.get("PEANUTS_ARTIFACTS_CONFIG")
    if not candidate:
        raise ConfigError("Config path is required (pass -c/--config or set PEANUTS_ARTIFACTS_CONFIG)")
    return Path(candidate)


def _parse_providers(raw: str) -> tuple[ProviderName, ...]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    selected: list[ProviderName] = []
    for part in (p.strip() for p in cleaned.split(",") if p.strip()):
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise ConfigError(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    if not selected:
        raise ConfigError("--provider must specify at least one of: agy, claude, codex, all")
    return tuple(selected)


def _run_test_fire(cfg: ArtifactsHookConfig, providers: tuple[ProviderName, ...]) -> bool:
    """Verify SessionStart JSON payload contract offline across selected providers."""
    all_ok = True
    msg = render_message(cfg)
    for provider in providers:
        resp = format_session_start_response(provider, msg)
        if cfg.enabled and cfg.dir is not None:
            expected_dir = str(cfg.dir)
            if provider == "agy":
                steps = resp.get("injectSteps")
                injected = (
                    isinstance(steps, list)
                    and len(steps) == 1
                    and isinstance(steps[0], dict)
                    and isinstance(steps[0].get("systemMessage"), dict)
                    and expected_dir in str(steps[0]["systemMessage"].get("systemMessage", ""))
                )
            else:
                out = resp.get("hookSpecificOutput")
                injected = (
                    isinstance(out, dict)
                    and out.get("hookEventName") == "SessionStart"
                    and expected_dir in str(out.get("additionalContext", ""))
                )
            ok = injected
            detail = f"SessionStart injects artifacts.dir ({expected_dir})" if ok else f"unexpected response: {resp!r}"
        else:
            ok = resp == {}
            detail = "disabled / dir unset -> returned {}" if ok else f"expected {{}}, got {resp!r}"

        tag = "PASS" if ok else "FAIL"
        print(f"[{tag}] {provider:<6} | session_start | {detail}")
        if not ok:
            all_ok = False
    return all_ok


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-hook-artifacts",
        description="Zero-dependency SessionStart hook injecting shared standalone HTML artifacts output path.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ss = sub.add_parser("session-start", help="Execute the SessionStart hook (reads optional JSON stdin).")
    p_ss.add_argument("-c", "--config", help="Path to artifacts.toml (or set PEANUTS_ARTIFACTS_CONFIG).")
    p_ss.add_argument("--provider", choices=["agy", "claude", "codex"], required=True)

    p_tf = sub.add_parser("test-fire", help="Offline contract check for SessionStart output across providers.")
    p_tf.add_argument("-c", "--config", help="Path to artifacts.toml (or set PEANUTS_ARTIFACTS_CONFIG).")
    p_tf.add_argument("--provider", default="all", help="agy, claude, codex, comma-separated, or all.")

    p_init = sub.add_parser("init", help="Write an example artifacts.toml.")
    p_init.add_argument("-o", "--output", default="artifacts.toml", help="Output path (default: artifacts.toml).")
    p_init.add_argument("--force", action="store_true", help="Overwrite if file exists.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            out_path = Path(args.output).expanduser()
            if out_path.exists() and not args.force:
                print(f"error: {out_path} already exists (pass --force to overwrite)", file=sys.stderr)
                return 2
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(DEFAULT_EXAMPLE_TOML, encoding="utf-8")
            print(f"Created {out_path}")
            return 0

        cfg = load_config(_resolve_config_path(args.config))

        if args.command == "session-start":
            # Drain stdin non-interactively if piped by the CLI host.
            if not sys.stdin.isatty():
                sys.stdin.read()
            provider: ProviderName = args.provider
            resp = format_session_start_response(provider, render_message(cfg))
            print(json.dumps(resp, ensure_ascii=False))
            return 0

        if args.command == "test-fire":
            providers = _parse_providers(args.provider)
            ok = _run_test_fire(cfg, providers)
            return 0 if ok else 1

        parser.error(f"Unknown command: {args.command}")
        return 2
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
