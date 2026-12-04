"""CLI entrypoint for Peanuts v2."""

from __future__ import annotations

import typer

from peanuts2 import __version__

app = typer.Typer(
    name="peanuts2",
    help="Peanuts v2 — bidirectional CLI agent orchestrator.",
    no_args_is_help=True,
)


@app.callback()
def root_callback() -> None:
    """Peanuts v2 CLI command group."""


@app.command()
def version() -> None:
    """Print Peanuts v2 version."""
    typer.echo(f"peanuts2 {__version__}")


def main() -> None:
    """Console script entrypoint for peanuts2."""
    app()


if __name__ == "__main__":
    main()
