"""CLI entrypoints for Peanuts (`pipx install` / `uvx` compatible)."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn

from peanuts1.config import PeanutsConfig
from peanuts1.git_ops import BranchLock, BranchLockError, detect_git_context
from peanuts1.models import ProviderName
from peanuts1.server import create_app
from peanuts1.sessions import (
    SessionInfo,
    delete_session,
    find_session_target,
    list_sessions,
    record_last_session,
    resolve_session_db,
)
from peanuts1.tui import PeanutsTUI

app = typer.Typer(
    name="peanuts",
    help="Parent-child CLI agent mediator (Claude Code / Codex / Antigravity) with isolated git worktrees, Integrator merge queue, FastAPI backend, and Textual TUI.",
    no_args_is_help=False,
)


def _find_free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _wait_for_health(url: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{url}/api/v1/health", timeout=0.5)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    raise RuntimeError(f"Embedded Peanuts server did not start within {timeout}s at {url}")


def _build_config(
    *,
    db: Path,
    provider: ProviderName | None,
    child_provider: ProviderName | None,
    max_depth: int,
    max_questions: int,
    host: str,
    port: int,
    claude_permission_mode: str,
    codex_sandbox: str,
    codex_network_access: bool,
    agy_mode: str,
    enable_worktrees: bool,
    auto_merge: bool,
) -> PeanutsConfig:
    return PeanutsConfig(
        db_path=db,
        cwd=Path.cwd(),
        root_provider=provider,
        default_child_provider=child_provider,
        max_depth=max_depth,
        max_questions_per_turn=max_questions,
        host=host,
        port=port,
        claude_permission_mode=claude_permission_mode,
        codex_sandbox=codex_sandbox,
        codex_network_access=codex_network_access,
        agy_mode=agy_mode,
        enable_worktrees=enable_worktrees,
        auto_merge=auto_merge,
    )


def _acquire_branch_lock(cwd: Path, server_url: str | None = None) -> BranchLock:
    lock = BranchLock(detect_git_context(cwd))
    try:
        lock.acquire(server_url=server_url)
    except BranchLockError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    return lock


def _resolve_db_or_exit(cwd: Path, *, db: Path | None, new: bool) -> Path:
    try:
        return resolve_session_db(cwd, db=db, new=new)
    except ValueError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc


def _display_db_path(cwd: Path, db_path: Path) -> str:
    try:
        return str(db_path.resolve().relative_to(cwd.resolve()))
    except ValueError:
        return str(db_path)


def _format_sessions_table(sessions: list[SessionInfo], cwd: Path) -> str:
    if not sessions:
        return "No session DBs found. Run `peanuts --new` to start a new session."
    name_w = max(len("Session"), *(len(s.name) for s in sessions))
    header = f"{'#':>2}  {'':1} {'Session':<{name_w}}  {'Updated':<16}  {'Provider':<8}  {'Msgs':>4}  Preview"
    lines = [header, "-" * max(len(header), 72)]
    for idx, info in enumerate(sessions, start=1):
        mark = "*" if info.is_last else " "
        updated = info.updated_at.astimezone().strftime("%Y-%m-%d %H:%M")
        prov = info.root_provider or "-"
        preview = info.preview or f"({_display_db_path(cwd, info.path)})"
        lines.append(
            f"{idx:>2}  {mark} {info.name:<{name_w}}  {updated:<16}  {prov:<8}  {info.message_count:>4}  {preview}"
        )
    return "\n".join(lines)


@app.callback(invoke_without_command=True)
def default_command(
    ctx: typer.Context,
    db: Annotated[
        Path | None, typer.Option("--db", help="Session DB path or name (default: resume last session)")
    ] = None,
    new: Annotated[
        bool, typer.Option("--new", help="Start a brand-new session DB instead of resuming the last session")
    ] = False,
    provider: Annotated[
        ProviderName | None, typer.Option("--provider", help="Root agent provider (claude|codex|agy|mock)")
    ] = None,
    child_provider: Annotated[
        ProviderName | None, typer.Option("--child-provider", help="Default child provider")
    ] = None,
    max_depth: Annotated[int, typer.Option("--max-depth", help="Max recursive delegation depth")] = 2,
    claude_permission_mode: Annotated[
        str, typer.Option("--claude-permission-mode", help="Claude CLI permission mode for workers/integrator")
    ] = "auto",
    codex_sandbox: Annotated[
        str, typer.Option("--codex-sandbox", help="Codex CLI sandbox mode for workers/integrator")
    ] = "workspace-write",
    agy_mode: Annotated[
        str,
        typer.Option(
            "--agy-mode",
            help="Antigravity (agy) CLI execution mode for workers/integrator (bypass|accept-edits|auto|plan)",
        ),
    ] = "bypass",
    worktrees: Annotated[
        bool, typer.Option("--worktrees/--no-worktrees", help="Isolate child workers in git worktrees")
    ] = True,
    auto_merge: Annotated[
        bool, typer.Option("--auto-merge/--no-auto-merge", help="Auto-queue finished child branches to Integrator")
    ] = True,
    server_url: Annotated[
        str | None, typer.Option("--server-url", help="Connect to an existing peanuts server")
    ] = None,
) -> None:
    """Launch the TUI (default subcommand when running `peanuts`)."""
    if ctx.invoked_subcommand is not None:
        return
    tui(
        db=db,
        new=new,
        provider=provider,
        child_provider=child_provider,
        max_depth=max_depth,
        claude_permission_mode=claude_permission_mode,
        codex_sandbox=codex_sandbox,
        agy_mode=agy_mode,
        worktrees=worktrees,
        auto_merge=auto_merge,
        server_url=server_url,
    )


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host", help="Bind host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Bind port")] = 8765,
    db: Annotated[
        Path | None, typer.Option("--db", help="Session DB path or name (default: resume last session)")
    ] = None,
    new: Annotated[
        bool, typer.Option("--new", help="Start a brand-new session DB instead of resuming the last session")
    ] = False,
    provider: Annotated[
        ProviderName | None, typer.Option("--provider", help="Root agent provider (claude|codex|agy|mock)")
    ] = None,
    child_provider: Annotated[
        ProviderName | None, typer.Option("--child-provider", help="Default child provider")
    ] = None,
    max_depth: Annotated[int, typer.Option("--max-depth", help="Max recursive delegation depth")] = 2,
    max_questions: Annotated[int, typer.Option("--max-questions", help="Max ask_human loops per turn")] = 3,
    claude_permission_mode: Annotated[
        str, typer.Option("--claude-permission-mode", help="Claude CLI permission mode for workers/integrator")
    ] = "auto",
    codex_sandbox: Annotated[
        str, typer.Option("--codex-sandbox", help="Codex CLI sandbox mode for workers/integrator")
    ] = "workspace-write",
    agy_mode: Annotated[
        str,
        typer.Option(
            "--agy-mode",
            help="Antigravity (agy) CLI execution mode for workers/integrator (bypass|accept-edits|auto|plan)",
        ),
    ] = "bypass",
    worktrees: Annotated[
        bool, typer.Option("--worktrees/--no-worktrees", help="Isolate child workers in git worktrees")
    ] = True,
    auto_merge: Annotated[
        bool, typer.Option("--auto-merge/--no-auto-merge", help="Auto-queue finished child branches to Integrator")
    ] = True,
) -> None:
    """Run the FastAPI REST + WebSocket backend (for TUI and Web+React)."""
    cwd = Path.cwd()
    db_path = _resolve_db_or_exit(cwd, db=db, new=new)
    url = f"http://{host}:{port}"
    lock = _acquire_branch_lock(cwd, server_url=url)
    try:
        cfg = _build_config(
            db=db_path,
            provider=provider,
            child_provider=child_provider,
            max_depth=max_depth,
            max_questions=max_questions,
            host=host,
            port=port,
            claude_permission_mode=claude_permission_mode,
            codex_sandbox=codex_sandbox,
            codex_network_access=True,
            agy_mode=agy_mode,
            enable_worktrees=worktrees,
            auto_merge=auto_merge,
        )
        fastapi_app = create_app(cfg)
        record_last_session(cwd, db_path)
        typer.echo(f"Session DB: {_display_db_path(cwd, db_path)}")
        typer.echo(f"Peanuts API server listening on {url} (OpenAPI: {url}/openapi.json)")
        uvicorn.run(fastapi_app, host=host, port=port, log_level="info")
    finally:
        lock.release()


@app.command()
def tui(
    db: Annotated[
        Path | None, typer.Option("--db", help="Session DB path or name (default: resume last session)")
    ] = None,
    new: Annotated[
        bool, typer.Option("--new", help="Start a brand-new session DB instead of resuming the last session")
    ] = False,
    provider: Annotated[
        ProviderName | None, typer.Option("--provider", help="Root agent provider (claude|codex|agy|mock)")
    ] = None,
    child_provider: Annotated[
        ProviderName | None, typer.Option("--child-provider", help="Default child provider")
    ] = None,
    max_depth: Annotated[int, typer.Option("--max-depth", help="Max recursive delegation depth")] = 2,
    claude_permission_mode: Annotated[
        str, typer.Option("--claude-permission-mode", help="Claude CLI permission mode for workers/integrator")
    ] = "auto",
    codex_sandbox: Annotated[
        str, typer.Option("--codex-sandbox", help="Codex CLI sandbox mode for workers/integrator")
    ] = "workspace-write",
    agy_mode: Annotated[
        str,
        typer.Option(
            "--agy-mode",
            help="Antigravity (agy) CLI execution mode for workers/integrator (bypass|accept-edits|auto|plan)",
        ),
    ] = "bypass",
    worktrees: Annotated[
        bool, typer.Option("--worktrees/--no-worktrees", help="Isolate child workers in git worktrees")
    ] = True,
    auto_merge: Annotated[
        bool, typer.Option("--auto-merge/--no-auto-merge", help="Auto-queue finished child branches to Integrator")
    ] = True,
    server_url: Annotated[
        str | None, typer.Option("--server-url", help="Connect to an existing peanuts server")
    ] = None,
) -> None:
    """Launch the Textual TUI (auto-starts an embedded FastAPI server if --server-url is omitted)."""
    if server_url is not None:
        PeanutsTUI(server_url=server_url).run()
        return

    cwd = Path.cwd()
    db_path = _resolve_db_or_exit(cwd, db=db, new=new)
    host = "127.0.0.1"
    port = _find_free_port(host)
    url = f"http://{host}:{port}"
    lock = _acquire_branch_lock(cwd, server_url=url)
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:
        cfg = _build_config(
            db=db_path,
            provider=provider,
            child_provider=child_provider,
            max_depth=max_depth,
            max_questions=3,
            host=host,
            port=port,
            claude_permission_mode=claude_permission_mode,
            codex_sandbox=codex_sandbox,
            codex_network_access=True,
            agy_mode=agy_mode,
            enable_worktrees=worktrees,
            auto_merge=auto_merge,
        )
        fastapi_app = create_app(cfg)
        record_last_session(cwd, db_path)
        uv_config = uvicorn.Config(fastapi_app, host=host, port=port, log_level="warning")
        server = uvicorn.Server(uv_config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait_for_health(url)
        PeanutsTUI(server_url=url).run()
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=3.0)
        lock.release()


@app.command("db-list")
def db_list(
    select: Annotated[
        bool | None,
        typer.Option("--select/--no-select", help="Interactively pick a session DB to open (default: auto when TTY)"),
    ] = None,
    serve_mode: Annotated[
        bool, typer.Option("--serve", help="Open the selected session in `serve` mode instead of TUI")
    ] = False,
    provider: Annotated[
        ProviderName | None, typer.Option("--provider", help="Root agent provider when opening")
    ] = None,
    child_provider: Annotated[
        ProviderName | None, typer.Option("--child-provider", help="Default child provider when opening")
    ] = None,
) -> None:
    """List session DBs and optionally pick one to open (or create/delete)."""
    cwd = Path.cwd()
    interactive = select if select is not None else (sys.stdin.isatty() and sys.stdout.isatty())

    while True:
        sessions = list_sessions(cwd)
        typer.echo(_format_sessions_table(sessions, cwd))
        if not interactive:
            return

        prompt_msg = (
            "\n開くセッション番号を選択 (n=新規作成 / d <番号>=削除 / q=終了)"
            if sessions
            else "\n新規セッションを作成しますか？ (n=新規作成 / q=終了)"
        )
        default_choice = "1" if sessions else "n"
        try:
            raw_choice = typer.prompt(prompt_msg, default=default_choice).strip()
        except (EOFError, KeyboardInterrupt, typer.Abort):
            return

        lowered = raw_choice.lower()
        if lowered in {"q", "quit", "exit"}:
            return
        if lowered in {"n", "new"}:
            if serve_mode:
                serve(new=True, provider=provider, child_provider=child_provider)
            else:
                tui(new=True, provider=provider, child_provider=child_provider)
            return
        if lowered.startswith(("d ", "delete ")):
            target = raw_choice.split(maxsplit=1)[1].strip()
            try:
                deleted = delete_session(cwd, target)
            except FileNotFoundError as exc:
                typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
                continue
            typer.secho(f"Deleted session DB: {_display_db_path(cwd, deleted)}", fg=typer.colors.YELLOW)
            continue

        try:
            chosen_path = find_session_target(cwd, raw_choice)
        except FileNotFoundError as exc:
            typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
            continue

        if serve_mode:
            serve(db=chosen_path, provider=provider, child_provider=child_provider)
        else:
            tui(db=chosen_path, provider=provider, child_provider=child_provider)
        return


@app.command("db-delete")
def db_delete(
    target: Annotated[str, typer.Argument(help="Session number from `db-list`, session name, or DB path")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Delete without confirmation prompt")] = False,
) -> None:
    """Delete a saved session DB (and its SQLite WAL/SHM sidecars)."""
    cwd = Path.cwd()
    try:
        db_path = find_session_target(cwd, target)
    except FileNotFoundError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    display = _display_db_path(cwd, db_path)
    if not yes and not typer.confirm(f"Delete session DB '{display}'?", default=False):
        typer.echo("Cancelled.")
        return

    delete_session(cwd, str(db_path))
    typer.secho(f"Deleted session DB: {display}", fg=typer.colors.YELLOW)


@app.command()
def providers() -> None:
    """Show installed subscription CLI providers (claude, codex, agy, mock)."""
    cfg = PeanutsConfig()
    for item in cfg.detect_providers():
        status = "AVAILABLE" if item.available else "NOT FOUND"
        typer.echo(f"{item.name:<8} {status:<10} ({item.binary or '-'})")


@app.command()
def openapi(
    out: Annotated[Path | None, typer.Option("--out", help="Optional output file path for OpenAPI JSON")] = None,
) -> None:
    """Export the OpenAPI schema JSON (for React / openapi-typescript codegen)."""
    cfg = PeanutsConfig(db_path=Path(":memory:"), root_provider="mock", enable_worktrees=False)
    fastapi_app = create_app(cfg)
    schema = fastapi_app.openapi()
    text = json.dumps(schema, indent=2, ensure_ascii=False)
    if out is not None:
        out.write_text(text + "\n", encoding="utf-8")
        typer.echo(f"Wrote OpenAPI schema to {out}")
    else:
        typer.echo(text)


def main() -> None:
    """Console script entrypoint for pipx / uvx / uv tool."""
    app()


if __name__ == "__main__":
    main()
