"""CLI entrypoint for the standalone make-artifacts hub & skill tool (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from tools.make_artifacts import __version__
from tools.make_artifacts.config import (
    ArtifactsConfig,
    ArtifactsConfigError,
    render_example_toml,
    resolve_config,
)
from tools.make_artifacts.server import serve_artifacts
from tools.make_artifacts.skill_bundle import (
    ALL_PROVIDERS,
    ProviderName,
    ScopeKind,
    SkillInstallError,
    generate_setup_guide,
    install_skill,
)
from tools.make_artifacts.store import (
    VALID_KINDS,
    ArtifactExistsError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    normalize_kind,
)


def _add_common_store_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-d",
        "--dir",
        dest="artifacts_dir",
        help="Artifacts hub directory (overrides PEANUTS_ARTIFACTS_DIR / config / default).",
    )
    parser.add_argument(
        "-c",
        "--config",
        dest="config_path",
        help="Optional make-artifacts.toml config path (or PEANUTS_ARTIFACTS_CONFIG).",
    )
    parser.add_argument(
        "--public-url",
        dest="public_url",
        help="Override base URL shown in output links (e.g. https://artifacts.example.com).",
    )
    parser.add_argument(
        "--site-title",
        dest="site_title",
        help="Override gallery site title.",
    )


def _parse_providers_arg(raw: str) -> tuple[ProviderName, ...]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise ArtifactsConfigError("--providers must specify at least one of: agy, claude, codex, all")
    selected: list[ProviderName] = []
    for part in parts:
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise ArtifactsConfigError(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    return tuple(selected)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-tool-make-artifacts",
        description=(
            "Standalone Claude-Artifacts-style HTML artifacts hub, local/static viewer, "
            "and agent skill installer for agy / Claude Code / Codex CLI."
        ),
    )
    parser.add_argument("--version", action="version", version=f"peanuts-tool-make-artifacts {__version__}")

    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # init
    init_p = subparsers.add_parser("init", help="Initialize the centralized artifacts hub directory.")
    _add_common_store_args(init_p)
    init_p.add_argument("--write-config", help="Also write a starter make-artifacts.toml to this path.")
    init_p.add_argument(
        "--force", action="store_true", help="Overwrite existing config file when using --write-config."
    )

    # add
    add_p = subparsers.add_parser("add", help="Add an HTML artifact to the hub and rebuild manifest/index.")
    _add_common_store_args(add_p)
    add_p.add_argument("source", nargs="?", help="Path to an HTML file (alternative to --file / --stdin).")
    add_p.add_argument("-f", "--file", dest="file_path", help="Path to an HTML file to import.")
    add_p.add_argument("--stdin", action="store_true", help="Read HTML content from standard input.")
    add_p.add_argument("--title", help="Artifact title (falls back to HTML <title> / <h1>).")
    add_p.add_argument("--kind", choices=list(VALID_KINDS), help="Artifact category (default: HTML meta or 'report').")
    add_p.add_argument("--project", help="Project or repository name.")
    add_p.add_argument("--tags", help="Comma-separated tags (e.g. 'auth,security,report').")
    add_p.add_argument("--summary", help="Short 1-2 sentence summary (falls back to HTML meta description).")
    add_p.add_argument("--slug", help="Custom URL-safe artifact ID (auto-generated with timestamp if omitted).")
    add_p.add_argument("--pin", action="store_true", help="Pin this artifact to the top of the gallery.")
    add_p.add_argument("--overwrite", action="store_true", help="Overwrite if the custom --slug already exists.")
    add_p.add_argument("--json", action="store_true", dest="as_json", help="Print machine-readable JSON output.")

    # list
    list_p = subparsers.add_parser("list", help="List artifacts registered in the hub.")
    _add_common_store_args(list_p)
    list_p.add_argument("--kind", choices=list(VALID_KINDS), help="Filter by kind.")
    list_p.add_argument("--project", help="Filter by project.")
    list_p.add_argument("--tag", help="Filter by tag.")
    list_p.add_argument("-q", "--query", help="Substring search across title, summary, tags, and project.")
    list_p.add_argument("--pinned", action="store_true", help="Show pinned artifacts only.")
    list_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # show
    show_p = subparsers.add_parser("show", help="Show metadata and URLs for a single artifact.")
    _add_common_store_args(show_p)
    show_p.add_argument("artifact_id", help="Artifact ID.")
    show_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # scan
    scan_p = subparsers.add_parser("scan", help="Scan artifacts/*.html to auto-index manually dropped HTML files.")
    _add_common_store_args(scan_p)
    scan_p.add_argument(
        "--prune", action="store_true", help="Remove manifest entries whose HTML file no longer exists."
    )
    scan_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # build
    build_p = subparsers.add_parser(
        "build",
        help="Scan artifacts and rebuild static index.html + manifest.json (ready for AWS S3 / static hosting).",
    )
    _add_common_store_args(build_p)
    build_p.add_argument(
        "--no-prune", action="store_true", help="Keep manifest entries even if HTML files are missing."
    )
    build_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # remove
    rm_p = subparsers.add_parser("remove", help="Remove an artifact HTML file and its manifest entry.")
    _add_common_store_args(rm_p)
    rm_p.add_argument("artifact_id", help="Artifact ID to delete.")
    rm_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # serve
    serve_p = subparsers.add_parser("serve", help="Start the local HTTP viewer server (browser / Scope).")
    _add_common_store_args(serve_p)
    serve_p.add_argument("--host", help="Bind host (default: 127.0.0.1).")
    serve_p.add_argument("--port", type=int, help="Bind port (default: 8787).")
    serve_p.add_argument("--open", action="store_true", dest="open_browser", help="Open the viewer in a browser.")

    # install-skill
    inst_p = subparsers.add_parser(
        "install-skill",
        help="Install the bundled `make-artifacts` skill for agy / Claude Code / Codex CLI.",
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
        help="Install globally (~/.gemini/config/skills, ~/.claude/skills, ~/.codex/skills) or into current project.",
    )
    inst_p.add_argument(
        "--project-root", help="Project root when --scope project is used (default: current directory)."
    )
    inst_p.add_argument("--symlink", action="store_true", help="Create symlinks instead of copying skill files.")
    inst_p.add_argument("--force", action="store_true", help="Overwrite existing skill directories.")
    inst_p.add_argument("--dry-run", action="store_true", help="Show planned changes without modifying disk.")
    inst_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # guide
    guide_p = subparsers.add_parser(
        "guide",
        help="Generate a copy-pasteable Markdown setup guide (skill install, Scope viewer, report-hook, AWS S3).",
    )
    _add_common_store_args(guide_p)
    guide_p.add_argument(
        "--providers",
        default="agy,claude,codex",
        help="Comma-separated providers or 'all' (default: agy,claude,codex).",
    )
    guide_p.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help="Target skill scope (default: global).",
    )
    guide_p.add_argument("--repo", dest="repo_url", help="Git repository URL for `uvx --from git+<url>@<ref>`.")
    guide_p.add_argument("--ref", dest="git_ref", help="Git commit SHA or tag to pin.")
    guide_p.add_argument("--command", dest="base_command", help="Override runner command instead of `uvx`.")
    guide_p.add_argument("-o", "--output", help="Write the Markdown guide to a file instead of stdout.")

    return parser


def _resolve_cfg_from_args(args: argparse.Namespace) -> ArtifactsConfig:
    return resolve_config(
        artifacts_dir=getattr(args, "artifacts_dir", None),
        config_path=getattr(args, "config_path", None),
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        public_url=getattr(args, "public_url", None),
        site_title=getattr(args, "site_title", None),
    )


def _cmd_init(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    store.ensure_initialized()
    print(f"Initialized Artifacts Hub at {store.root_dir}")
    print(f"  HTML folder:  {store.artifacts_subdir}")
    print(f"  Manifest:     {store.manifest_path}")
    print(f"  Static index: {store.index_path}")
    if args.write_config:
        cfg_out = Path(args.write_config).expanduser()
        if cfg_out.exists() and not args.force:
            print(f"Error: {cfg_out} already exists (use --force to overwrite).", file=sys.stderr)
            return 1
        cfg_out.parent.mkdir(parents=True, exist_ok=True)
        cfg_out.write_text(render_example_toml(cfg), encoding="utf-8")
        print(f"  Config file:  {cfg_out.resolve()}")
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)

    raw_file = args.file_path or args.source
    if args.stdin and raw_file:
        raise ArtifactStoreError("Specify either --stdin or an HTML file path, not both.")
    if args.stdin:
        html_text = sys.stdin.read()
    elif raw_file:
        src_path = Path(raw_file).expanduser().resolve()
        if not src_path.is_file():
            raise ArtifactStoreError(f"HTML file not found: {src_path}")
        html_text = src_path.read_text(encoding="utf-8")
    else:
        raise ArtifactStoreError("Provide an HTML source via --file <path>, positional <path>, or --stdin.")

    kind = normalize_kind(args.kind) if args.kind else None
    project = args.project if args.project is not None else cfg.default_project

    rec = store.add_artifact(
        html_text,
        title=args.title,
        kind=kind,
        project=project,
        tags=args.tags,
        summary=args.summary,
        slug=args.slug,
        pinned=bool(args.pin),
        overwrite=bool(args.overwrite),
        source_cwd=str(Path.cwd()),
    )

    payload: dict[str, object] = {
        "artifact": rec.to_dict(),
        "file_path": str(store.artifact_file_path(rec.id)),
        "viewer_url": cfg.viewer_url(rec.id),
        "direct_url": cfg.direct_url(rec.id),
    }

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Added artifact: {rec.title} ({rec.id})")
        print(f"  Kind:       {rec.kind}")
        if rec.project:
            print(f"  Project:    {rec.project}")
        if rec.tags:
            print(f"  Tags:       {', '.join(rec.tags)}")
        print(f"  File:       {payload['file_path']}")
        print(f"  Viewer URL: {payload['viewer_url']}")
        print(f"  Direct URL: {payload['direct_url']}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    kind = normalize_kind(args.kind) if args.kind else None
    records = store.list_artifacts(
        kind=kind,
        project=args.project,
        tag=args.tag,
        query=args.query,
        pinned_only=bool(args.pinned),
        auto_scan=True,
    )
    if args.as_json:
        print(
            json.dumps(
                {
                    "artifacts_dir": str(store.root_dir),
                    "count": len(records),
                    "artifacts": [
                        {
                            **r.to_dict(),
                            "viewer_url": cfg.viewer_url(r.id),
                            "direct_url": cfg.direct_url(r.id),
                        }
                        for r in records
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not records:
        print(f"No artifacts found in {store.root_dir}")
        return 0

    for rec in records:
        pin = "★ " if rec.pinned else "  "
        proj = f" [{rec.project}]" if rec.project else ""
        print(f"{pin}{rec.id}  ({rec.kind}){proj}  {rec.title}")
        print(f"    direct: {cfg.direct_url(rec.id)}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    rec = store.get_artifact(args.artifact_id, auto_scan=True)
    payload: dict[str, object] = {
        "artifact": rec.to_dict(),
        "file_path": str(store.artifact_file_path(rec.id)),
        "viewer_url": cfg.viewer_url(rec.id),
        "direct_url": cfg.direct_url(rec.id),
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"ID:         {rec.id}")
        print(f"Title:      {rec.title}")
        print(f"Kind:       {rec.kind}")
        print(f"Project:    {rec.project or '-'}")
        print(f"Tags:       {', '.join(rec.tags) if rec.tags else '-'}")
        print(f"Summary:    {rec.summary or '-'}")
        print(f"Updated:    {rec.updated_at}")
        print(f"File:       {payload['file_path']}")
        print(f"Viewer URL: {payload['viewer_url']}")
        print(f"Direct URL: {payload['direct_url']}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    records = store.scan_artifacts(prune=bool(args.prune))
    if args.as_json:
        print(
            json.dumps(
                {"count": len(records), "artifacts": [r.to_dict() for r in records]}, ensure_ascii=False, indent=2
            )
        )
    else:
        print(f"Scanned {store.artifacts_subdir}: {len(records)} artifact(s) indexed.")
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    manifest = store.build_static_site(prune=not bool(args.no_prune))
    if args.as_json:
        print(
            json.dumps(
                {
                    "artifacts_dir": str(store.root_dir),
                    "index_path": str(store.index_path),
                    "manifest_path": str(store.manifest_path),
                    "count": manifest["count"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Built static Artifacts Hub at {store.root_dir} ({manifest['count']} artifact(s)).")
        print(f"  index.html:    {store.index_path}")
        print(f"  manifest.json: {store.manifest_path}")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    store = ArtifactStore(cfg.artifacts_dir, site_title=cfg.site_title)
    rec = store.remove_artifact(args.artifact_id)
    if args.as_json:
        print(json.dumps({"deleted": rec.to_dict()}, ensure_ascii=False, indent=2))
    else:
        print(f"Removed artifact: {rec.title} ({rec.id})")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    return serve_artifacts(cfg, open_browser=bool(args.open_browser))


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


def _cmd_guide(args: argparse.Namespace) -> int:
    cfg = _resolve_cfg_from_args(args)
    providers = _parse_providers_arg(args.providers)
    scope: ScopeKind = "project" if args.scope == "project" else "global"
    md = generate_setup_guide(
        cfg,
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
        if args.subcommand == "init":
            return _cmd_init(args)
        if args.subcommand == "add":
            return _cmd_add(args)
        if args.subcommand == "list":
            return _cmd_list(args)
        if args.subcommand == "show":
            return _cmd_show(args)
        if args.subcommand == "scan":
            return _cmd_scan(args)
        if args.subcommand == "build":
            return _cmd_build(args)
        if args.subcommand == "remove":
            return _cmd_remove(args)
        if args.subcommand == "serve":
            return _cmd_serve(args)
        if args.subcommand == "install-skill":
            return _cmd_install_skill(args)
        if args.subcommand == "guide":
            return _cmd_guide(args)
        parser.error(f"Unknown subcommand: {args.subcommand}")
    except (
        ArtifactsConfigError,
        ArtifactExistsError,
        ArtifactNotFoundError,
        ArtifactStoreError,
        SkillInstallError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
