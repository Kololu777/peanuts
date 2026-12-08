"""CLI entrypoint for `pgit` (`peanuts-git` / `peanuts-bot-pgit`, stdlib only)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path

from bots.pgit import __version__
from bots.pgit.caller import detect_caller_identity, handle_stop_hook
from bots.pgit.config import (
    ALL_ROLES,
    ConfigError,
    LLMSpec,
    RoleName,
    default_config_path,
    load_config,
    load_or_default_config,
    parse_llm_spec,
    render_starter_toml,
)
from bots.pgit.git_worktree import (
    GitWorktreeError,
    apply_patch_to_repo,
    inspect_repo_context,
    passthrough_git,
)
from bots.pgit.state import PGitStateStore, RunRecord
from bots.pgit.subagents import detect_available_providers, discover_agy_models, resolve_model_name
from bots.pgit.worker import run_pgit_worker

GitPassthroughFn = Callable[[Sequence[str], Path], int]
WorkerSpawnerFn = Callable[[str, Path | None, RoleName | None, LLMSpec | None, Path], int]


class PGitCliError(ValueError):
    """Raised on invalid `pgit` CLI arguments."""


def _parse_role_arg(raw: str) -> RoleName:
    cleaned = raw.strip().lower()
    if cleaned == "messenger":
        return "messenger"
    if cleaned == "copilot":
        return "copilot"
    if cleaned == "autopilot":
        return "autopilot"
    raise PGitCliError(f"Invalid role {raw!r}; expected one of: {', '.join(ALL_ROLES)}")


def split_pgit_push_args(
    args: Sequence[str],
) -> tuple[list[str], str | None, RoleName | None, LLMSpec | None, str | None, bool, bool]:
    """Separate `--pgit-*` wrapper options from native `git push` arguments."""
    git_args: list[str] = []
    config_path: str | None = None
    role_override: RoleName | None = None
    llm_override: LLMSpec | None = None
    caller_override: str | None = None
    no_agent = False
    wait_fg = False

    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--pgit-no-agent":
            no_agent = True
            idx += 1
            continue
        if tok == "--pgit-wait":
            wait_fg = True
            idx += 1
            continue
        if tok.startswith("--pgit-config="):
            config_path = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--pgit-config":
            if idx + 1 >= len(args):
                raise PGitCliError("--pgit-config requires a file path")
            config_path = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--pgit-role="):
            role_override = _parse_role_arg(tok.split("=", 1)[1])
            idx += 1
            continue
        if tok == "--pgit-role":
            if idx + 1 >= len(args):
                raise PGitCliError("--pgit-role requires a role (messenger, copilot, autopilot)")
            role_override = _parse_role_arg(args[idx + 1])
            idx += 2
            continue
        if tok.startswith("--pgit-llm="):
            llm_override = parse_llm_spec(tok.split("=", 1)[1], "--pgit-llm")
            idx += 1
            continue
        if tok == "--pgit-llm":
            if idx + 1 >= len(args):
                raise PGitCliError("--pgit-llm requires an LLM spec (e.g. 'agy/carbon@high')")
            llm_override = parse_llm_spec(args[idx + 1], "--pgit-llm")
            idx += 2
            continue
        if tok.startswith("--pgit-caller="):
            caller_override = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--pgit-caller":
            if idx + 1 >= len(args):
                raise PGitCliError("--pgit-caller requires '<provider>:<session_id>'")
            caller_override = args[idx + 1]
            idx += 2
            continue

        git_args.append(tok)
        idx += 1

    return git_args, config_path, role_override, llm_override, caller_override, no_agent, wait_fg


def _is_non_publishing_push(git_args: Sequence[str]) -> bool:
    """Return True for dry-run, delete, or tag-only `git push` invocations."""
    skip_next = False
    flags_with_value = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
    positional: list[str] = []
    for tok in git_args:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            continue
        if tok in flags_with_value:
            skip_next = True
            continue
        if tok in ("-n", "--dry-run", "-d", "--delete", "--tags", "--mirror"):
            return True
        if tok.startswith("--delete=") or tok.startswith("--dry-run="):
            return True
        if not tok.startswith("-"):
            positional.append(tok)
    if len(positional) >= 2:
        for refspec in positional[1:]:
            cleaned = refspec.lstrip("+")
            if cleaned.startswith(":") or cleaned.startswith("refs/tags/") or ":refs/tags/" in cleaned:
                return True
    return False


def _default_spawn_detached_worker(
    run_id: str,
    config_path: Path | None,
    role_override: RoleName | None,
    llm_override: LLMSpec | None,
    log_path: Path,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-P", "-m", "bots.pgit", "agent", "_run-worker", "--run-id", run_id]
    if config_path is not None:
        cmd.extend(["-c", str(config_path)])
    if role_override is not None:
        cmd.extend(["--role", role_override])
    if llm_override is not None:
        cmd.extend(["--llm", llm_override.to_shorthand()])

    child_env = dict(os.environ)
    child_env["PYTHONSAFEPATH"] = "1"
    with log_path.open("a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(log_path.parent),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return int(proc.pid)


def _configure_worker_logging(log_path: Path | None) -> logging.Logger:
    logger = logging.getLogger("bots.pgit.worker")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    else:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(formatter)
        logger.addHandler(sh)
    return logger


def handle_push_command(
    raw_push_args: Sequence[str],
    *,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    git_runner: GitPassthroughFn | None = None,
    spawner: WorkerSpawnerFn | None = None,
) -> int:
    """Execute `pgit push`: capture caller Agent -> run `git push` -> spawn `pgit-agent` on success."""
    work_cwd = (cwd or Path.cwd()).resolve()
    env_map = os.environ if environ is None else environ
    git_fn = git_runner or (lambda a, d: passthrough_git(a, cwd=d))

    git_args, cfg_arg, role_ovr, llm_ovr, caller_ovr, no_agent, wait_fg = split_pgit_push_args(raw_push_args)
    cfg = load_or_default_config(cfg_arg, environ=env_map)

    try:
        caller = detect_caller_identity(work_cwd, explicit=caller_ovr, environ=env_map)
    except ValueError as exc:
        print(f"pgit error: {exc}", file=sys.stderr)
        return 2

    rc = git_fn(["push", *git_args], work_cwd)
    if rc != 0:
        return rc

    if (
        no_agent
        or _is_non_publishing_push(git_args)
        or env_map.get("PEANUTS_PGIT_INTERNAL") == "1"
        or env_map.get("PGIT_SKIP") == "1"
    ):
        return 0

    try:
        git_ctx = inspect_repo_context(work_cwd, git_args)
    except GitWorktreeError as exc:
        print(f"[pgit] git push succeeded, skipped pgit-agent ({exc})", file=sys.stderr)
        return 0

    if not git_ctx.branch:
        print("[pgit] Detached HEAD push; skipping pgit-agent.", file=sys.stderr)
        return 0
    if cfg.is_branch_ignored(git_ctx.branch):
        print(f"[pgit] Branch '{git_ctx.branch}' is in ignore_branches; skipping pgit-agent.", file=sys.stderr)
        return 0

    policy = cfg.resolve_policy(
        github_repo=git_ctx.github_repo,
        repo_name=git_ctx.repo_root.name,
        cli_role=role_ovr,
        cli_llm=llm_ovr,
    )
    if not policy.enabled:
        return 0

    store = PGitStateStore(cfg.resolve_state_dir(env_map))
    rec = store.create_run(
        repo_root=git_ctx.repo_root,
        github_repo=git_ctx.github_repo,
        remote=git_ctx.remote,
        branch=git_ctx.branch,
        sha=git_ctx.head_sha,
        role=policy.role,
        llm_spec=policy.llm.to_shorthand(),
        max_rounds=policy.max_autofix_rounds,
        caller_provider=caller.provider,
        caller_session_id=caller.session_id,
        caller_pid=caller.cli_pid,
        caller_transcript=str(caller.transcript_path) if caller.transcript_path else None,
    )
    store.supersede_older_runs(repo_root=git_ctx.repo_root, branch=git_ctx.branch, keep_run_id=rec.run_id)

    caller_tag = (
        f"{caller.provider}:{caller.session_id[:12]}"
        if caller.provider and caller.session_id
        else (caller.provider or "human")
    )

    if wait_fg:
        print(
            f"[pgit] Running pgit-agent {rec.run_id} in foreground "
            f"(branch={git_ctx.branch}@{git_ctx.head_sha[:7]}, role={policy.role}, caller={caller_tag})"
        )
        logger = _configure_worker_logging(Path(rec.log_path) if rec.log_path else None)
        done = run_pgit_worker(
            run_id=rec.run_id,
            config=cfg,
            store=store,
            cli_role_override=role_ovr,
            cli_llm_override=llm_ovr,
            logger=logger,
        )
        print(f"[pgit] Completed {done.run_id}: outcome={done.outcome} pr={done.pr_url or '-'}")
        return 0 if done.status == "completed" else 1

    spawn_fn = spawner or _default_spawn_detached_worker
    log_file = Path(rec.log_path) if rec.log_path else (store.run_dir(rec.run_id) / "worker.log")
    pid = spawn_fn(rec.run_id, cfg.source_path, role_ovr, llm_ovr, log_file)
    store.update_run(rec.run_id, worker_pid=pid)
    print(
        f"[pgit] Pushed {git_ctx.branch} ({git_ctx.head_sha[:7]}) -> spawned pgit-agent {rec.run_id} "
        f"[role={policy.role}, llm={policy.llm.to_shorthand()}, caller={caller_tag}]"
    )
    return 0


def _format_runs_table(runs: Sequence[RunRecord]) -> str:
    if not runs:
        return "No pgit-agent runs recorded yet."
    lines = [
        f"{'RUN_ID':<26}  {'STATUS':<10}  {'ROLE':<9}  {'BRANCH@SHA':<24}  {'CI':<7}  {'REV':<8}  {'OUTCOME / PR'}"
    ]
    for r in runs:
        br_sha = f"{r.branch}@{r.current_sha[:7]}"
        tail = r.pr_url or r.outcome or r.phase
        if r.patch_path:
            tail = f"{tail} [patch ready]"
        lines.append(
            f"{r.run_id:<26}  {r.status:<10}  {r.role:<9}  {br_sha:<24.24}  "
            f"{r.ci_status:<7}  {r.review_status:<8}  {tail}"
        )
    return "\n".join(lines)


def _build_agent_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pgit agent",
        description="Manage and inspect background `pgit-agent` post-push sub-agents.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_init = sub.add_parser("init", help="Write a minimal starter pgit.toml configuration file.")
    p_init.add_argument("--role", choices=list(ALL_ROLES), default="messenger", help="Default role preset.")
    p_init.add_argument("-o", "--output", help="Output path (defaults to ~/.config/peanuts/pgit.toml).")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing file.")

    p_val = sub.add_parser("validate", help="Validate a pgit.toml configuration file.")
    p_val.add_argument("-c", "--config", help="Path to pgit.toml (defaults to $PGIT_CONFIG or XDG path).")

    p_mod = sub.add_parser("models", help="Inspect available AI CLIs and dynamic `agy models` alias resolution.")
    p_mod.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    p_st = sub.add_parser("status", help="List active and recent `pgit-agent` runs.")
    p_st.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_st.add_argument("--repo", help="Filter runs by repository root path.")
    p_st.add_argument("--limit", type=int, default=20, help="Maximum runs to list (default: 20).")
    p_st.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    p_sh = sub.add_parser("show", help="Show detailed summary, review findings, and proposed patch for a run.")
    p_sh.add_argument("run_id", nargs="?", help="Run ID (defaults to most recent run).")
    p_sh.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_sh.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    p_lg = sub.add_parser("logs", help="Print worker log lines for a `pgit-agent` run.")
    p_lg.add_argument("run_id", nargs="?", help="Run ID (defaults to most recent run).")
    p_lg.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_lg.add_argument("-n", "--lines", type=int, default=100, help="Tail N lines (default: 100).")

    p_ap = sub.add_parser("apply", help="Apply a proposed `fix.patch` onto the working tree.")
    p_ap.add_argument("run_id", nargs="?", help="Run ID (defaults to most recent run in current repo).")
    p_ap.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_ap.add_argument("--3way", action="store_true", dest="three_way", help="Use `git apply --3way`.")
    p_ap.add_argument("--dry-run", action="store_true", help="Only run `git apply --check`.")

    p_ib = sub.add_parser("inbox", help="View or consume feedback messages queued for the caller Agent.")
    p_ib.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_ib.add_argument("--session", help="Filter by caller session ID.")
    p_ib.add_argument("--all", action="store_true", dest="include_consumed", help="Include already-consumed items.")
    p_ib.add_argument("--consume", action="store_true", help="Mark listed items as consumed.")
    p_ib.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    p_cn = sub.add_parser("cancel", help="Terminate an active `pgit-agent` background worker.")
    p_cn.add_argument("run_id", nargs="?", help="Run ID (defaults to most recent active run).")
    p_cn.add_argument("-c", "--config", help="Optional path to pgit.toml.")

    p_wt = sub.add_parser("watch", help="Manually start `pgit-agent` for the current already-pushed branch.")
    p_wt.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_wt.add_argument("--role", choices=list(ALL_ROLES), help="One-off role override.")
    p_wt.add_argument("--llm", help="One-off LLM spec override (e.g. 'agy/carbon@high').")
    p_wt.add_argument("--no-detach", action="store_true", help="Run synchronously in foreground.")

    p_wk = sub.add_parser("_run-worker", help=argparse.SUPPRESS)
    p_wk.add_argument("--run-id", required=True)
    p_wk.add_argument("-c", "--config")
    p_wk.add_argument("--role", choices=list(ALL_ROLES))
    p_wk.add_argument("--llm")

    return parser


def _handle_agent_command(argv: Sequence[str], *, cwd: Path | None = None) -> int:
    work_cwd = (cwd or Path.cwd()).resolve()
    parser = _build_agent_parser()
    args = parser.parse_args(list(argv))
    sub = args.subcommand

    if sub == "init":
        out_path = Path(args.output).expanduser() if args.output else default_config_path()
        if out_path.exists() and not args.force:
            print(f"error: {out_path} already exists (pass --force to overwrite)", file=sys.stderr)
            return 2
        out_path.parent.mkdir(parents=True, exist_ok=True)
        role_typed: RoleName = _parse_role_arg(args.role)
        out_path.write_text(render_starter_toml(role_typed), encoding="utf-8")
        print(f"Wrote starter pgit config (role={role_typed}) to {out_path}")
        return 0

    if sub == "validate":
        target = Path(args.config) if args.config else default_config_path()
        cfg = load_config(target)
        pol = cfg.resolve_policy()
        print(
            f"OK: {cfg.source_path} (role={pol.role}, llm={pol.llm.to_shorthand()}, "
            f"on_ci_fail={pol.on_ci_fail}, on_review={pol.on_review}, repos={len(cfg.repos)})"
        )
        return 0

    if sub == "models":
        avail = detect_available_providers()
        agy_slugs = discover_agy_models(avail["agy"] or "agy") if avail.get("agy") else ()
        aliases = {
            f"{alias}@{eff}": resolve_model_name("agy", alias, effort=eff, agy_models=agy_slugs)
            for alias, eff in (("carbon", "high"), ("neon", "medium"), ("hydrogen", "low"))
        }
        info = {"providers": avail, "agy_models": list(agy_slugs), "agy_family_aliases": aliases}
        if args.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        print("Detected Subscription AI CLIs:")
        for prov, path in avail.items():
            print(f"  - {prov:<6}: {path or '(not installed)'}")
        if agy_slugs:
            print(f"\nDiscovered `agy models` ({len(agy_slugs)}):")
            for slug in agy_slugs:
                print(f"  - {slug}")
            print("\nShort family alias resolution:")
            for alias, resolved in aliases.items():
                print(f"  - agy/{alias} -> {resolved}")
        return 0

    cfg = load_or_default_config(getattr(args, "config", None))
    store = PGitStateStore(cfg.resolve_state_dir())

    if sub == "status":
        repo_filter = Path(args.repo).resolve() if args.repo else None
        runs = store.list_runs(repo_root=repo_filter, limit=args.limit)
        if args.as_json:
            print(json.dumps([asdict(r) for r in runs], ensure_ascii=False, indent=2))
        else:
            print(_format_runs_table(runs))
        return 0

    if sub == "show":
        rec = store.get_run(args.run_id)
        if rec is None:
            print("No matching pgit-agent run found.", file=sys.stderr)
            return 1
        patch_preview = ""
        if rec.patch_path and Path(rec.patch_path).is_file():
            patch_preview = Path(rec.patch_path).read_text(encoding="utf-8", errors="replace")
        if args.as_json:
            payload = asdict(rec)
            payload["patch_diff"] = patch_preview
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        print(f"Run:     {rec.run_id}")
        print(f"Repo:    {rec.repo_root} ({rec.github_repo or 'local'})")
        print(f"Branch:  {rec.branch} ({rec.initial_sha[:7]} -> {rec.current_sha[:7]})")
        print(f"Role:    {rec.role} (llm={rec.llm_spec}, round={rec.round}/{rec.max_rounds})")
        print(f"Status:  {rec.status} / phase={rec.phase} / outcome={rec.outcome or '-'}")
        print(f"CI/Rev:  ci={rec.ci_status}, review={rec.review_status}")
        if rec.pr_url:
            draft_tag = " [Draft]" if rec.pr_is_draft else " [Ready]"
            print(f"PR:      {rec.pr_url}{draft_tag}")
        if rec.error:
            print(f"Error:   {rec.error}")
        if rec.summary_markdown:
            print(f"\n--- Summary ---\n{rec.summary_markdown}")
        if patch_preview:
            print(f"\n--- Proposed Patch ({rec.patch_path}) ---\n{patch_preview[:8000]}")
        return 0

    if sub == "logs":
        rec = store.get_run(args.run_id)
        if rec is None or not rec.log_path or not Path(rec.log_path).is_file():
            print("No worker log found.", file=sys.stderr)
            return 1
        lines = Path(rec.log_path).read_text(encoding="utf-8", errors="replace").splitlines()
        tail = lines[-max(1, args.lines) :]
        print("\n".join(tail))
        return 0

    if sub == "apply":
        target_repo: Path | None = None
        try:
            target_repo = inspect_repo_context(work_cwd).repo_root
        except GitWorktreeError:
            target_repo = work_cwd
        rec = store.get_run(args.run_id, repo_root=None if args.run_id else target_repo)
        if rec is None or not rec.patch_path:
            print("No proposed fix.patch found for the target run.", file=sys.stderr)
            return 1
        ok, msg = apply_patch_to_repo(
            Path(rec.repo_root),
            Path(rec.patch_path),
            three_way=bool(args.three_way),
            dry_run=bool(args.dry_run),
        )
        stream = sys.stdout if ok else sys.stderr
        print(msg, file=stream)
        return 0 if ok else 1

    if sub == "inbox":
        repo_filter = None
        if not args.session:
            try:
                repo_filter = inspect_repo_context(work_cwd).repo_root
            except GitWorktreeError:
                repo_filter = None
        items = store.list_inbox(
            caller_session_id=args.session,
            repo_root=repo_filter,
            unconsumed_only=not args.include_consumed,
            consume=bool(args.consume),
        )
        if args.as_json:
            print(json.dumps([asdict(m) for m in items], ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("Inbox is empty.")
            return 0
        for item in items:
            state_tag = "consumed" if item.consumed else "unread"
            print(f"[{item.msg_id}] ({state_tag}) {item.kind} | {item.title} [run {item.run_id}]")
            print(item.body_markdown)
            print("-" * 60)
        return 0

    if sub == "cancel":
        rec = store.get_run(args.run_id)
        if rec is None:
            print("No run found to cancel.", file=sys.stderr)
            return 1
        updated = store.cancel_run(rec.run_id)
        print(f"Cancelled {updated.run_id} (status={updated.status})")
        return 0

    if sub == "watch":
        role_ovr = _parse_role_arg(args.role) if args.role else None
        llm_ovr = parse_llm_spec(args.llm, "--llm") if args.llm else None
        return handle_push_command(
            [
                *(["--pgit-config", args.config] if args.config else []),
                *(["--pgit-role", role_ovr] if role_ovr else []),
                *(["--pgit-llm", llm_ovr.to_shorthand()] if llm_ovr else []),
                *(["--pgit-wait"] if args.no_detach else []),
            ],
            cwd=work_cwd,
            git_runner=lambda _a, _d: 0,  # Already pushed; skip running `git push`
        )

    if sub == "_run-worker":
        rec = store.get_run(args.run_id)
        if rec is None:
            return 1
        role_ovr = _parse_role_arg(args.role) if args.role else None
        llm_ovr = parse_llm_spec(args.llm, "--llm") if args.llm else None
        logger = _configure_worker_logging(Path(rec.log_path) if rec.log_path else None)
        done = run_pgit_worker(
            run_id=args.run_id,
            config=cfg,
            store=store,
            cli_role_override=role_ovr,
            cli_llm_override=llm_ovr,
            logger=logger,
        )
        return 0 if done.status in ("completed", "superseded", "cancelled") else 1

    return 2


def _handle_hook_command(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="pgit hook", description="Lifecycle hook integration for caller Agents.")
    sub = parser.add_subparsers(dest="hook_name", required=True)
    p_stop = sub.add_parser("stop", help="Stop hook that injects unread `pgit-agent` feedback into the caller Agent.")
    p_stop.add_argument("-c", "--config", help="Optional path to pgit.toml.")
    p_stop.add_argument("--provider", choices=["auto", "agy", "claude", "codex"], default="auto")
    args = parser.parse_args(list(argv))

    try:
        cfg = load_or_default_config(args.config)
        store = PGitStateStore(cfg.resolve_state_dir())
        raw_stdin = sys.stdin.read()
        resp = handle_stop_hook(raw_stdin, store, provider_hint=args.provider)
    except Exception:
        # Never crash the host AI CLI on Stop hook failure
        resp = {}
    print(json.dumps(resp, ensure_ascii=False))
    return 0


def _print_top_help() -> None:
    print(
        f"pgit (peanuts-git) {__version__} — Agent-aware git wrapper & autonomous post-push sub-agent\n\n"
        "Usage:\n"
        "  pgit push [git-push-args...] [--pgit-role messenger|copilot|autopilot] [--pgit-llm SPEC]\n"
        "  pgit agent <init|validate|models|status|show|logs|apply|inbox|cancel|watch> [...]\n"
        "  pgit hook stop [-c PATH] [--provider auto|agy|claude|codex]\n"
        "  pgit <any-git-command> [args...]   (transparently forwarded to git)\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_top_help()
        return 0
    if args[0] == "--version":
        print(f"pgit {__version__}")
        return 0

    try:
        head = args[0]
        rest = args[1:]
        if head == "push":
            return handle_push_command(rest)
        if head == "agent":
            return _handle_agent_command(rest)
        if head == "hook":
            return _handle_hook_command(rest)
        return passthrough_git(args)
    except (ConfigError, PGitCliError, GitWorktreeError) as exc:
        print(f"pgit error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
