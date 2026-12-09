"""MkDocs hook that mounts repo-wide README.md & architecture docs live without duplication."""

from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path
from typing import Any

from mkdocs.structure.files import File, Files

REPO_ROOT = Path(__file__).resolve().parent.parent

# Virtual MkDocs path -> real repo-relative path
VIRTUAL_DOCS: dict[str, str] = {
    "index.md": "README.md",
    "overview/architecture.md": "docs/overview-architecture.md",
    "workflows/auto-report.md": "docs/workflow-auto-report.md",
    "orchestrator/index.md": "docs/orchestrator-guide.md",
    "orchestrator/architecture.md": "docs/architecture.md",
    "bots/index.md": "src/bots/README.md",
    "bots/cron/index.md": "src/bots/cron/README.md",
    "bots/cron/architecture.md": "docs/bots-cron-architecture.md",
    "bots/github-pr/index.md": "src/bots/github_pr/README.md",
    "bots/github-pr/architecture.md": "docs/bots-github-pr-architecture.md",
    "bots/pgit/index.md": "src/bots/pgit/README.md",
    "bots/pgit/architecture.md": "docs/bots-pgit-architecture.md",
    "bots/rss/index.md": "src/bots/rss/README.md",
    "bots/rss/architecture.md": "docs/bots-rss-architecture.md",
    "hooks/index.md": "src/hooks/README.md",
    "hooks/artifacts-hook/index.md": "src/hooks/artifacts_hook/README.md",
    "hooks/report-hook/index.md": "src/hooks/report_hook/README.md",
    "hooks/report-hook/architecture.md": "docs/hooks-report-hook-architecture.md",
    "skills/index.md": "src/skills/README.md",
    "skills/report-skill/index.md": "src/skills/report_skill/README.md",
    "skills/report-skill/architecture.md": "docs/skills-report-skill-architecture.md",
    "skills/dead-code/index.md": "src/skills/dead_code/README.md",
    "skills/dead-code/architecture.md": "docs/skills-dead-code-architecture.md",
    "skills/gh-ci/index.md": "src/skills/gh_ci/README.md",
    "skills/gh-ci/architecture.md": "docs/skills-gh-ci-architecture.md",
    "skills/local-ci/index.md": "src/skills/local_ci/README.md",
    "skills/local-ci/architecture.md": "docs/skills-local-ci-architecture.md",
    "skills/polisher/index.md": "src/skills/polisher/README.md",
    "skills/polisher/architecture.md": "docs/skills-polisher-architecture.md",
}

REAL_TO_VIRTUAL: dict[Path, str] = {(REPO_ROOT / real_rel).resolve(): virt for virt, real_rel in VIRTUAL_DOCS.items()}

_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")


def _rewrite_links(markdown: str, *, real_source: Path, virtual_path: str) -> str:
    """Rewrite relative Markdown links from repo layout to MkDocs virtual paths or GitHub blob URLs."""
    virtual_dir = posixpath.dirname(virtual_path)

    def _replace(match: re.Match[str]) -> str:
        label = match.group(1)
        raw_target = match.group(2)

        if raw_target.startswith(("#", "http://", "https://", "mailto:", "file://")):
            return match.group(0)

        target_path_str, _, fragment = raw_target.partition("#")
        if not target_path_str:
            return match.group(0)

        resolved = (real_source.parent / target_path_str).resolve()

        # 1. Link targets another mounted Markdown document -> rewrite to relative MkDocs path
        if resolved in REAL_TO_VIRTUAL:
            dest_virtual = REAL_TO_VIRTUAL[resolved]
            rel_link = posixpath.relpath(dest_virtual, start=virtual_dir or ".")
            if fragment:
                rel_link = f"{rel_link}#{fragment}"
            return f"[{label}]({rel_link})"

        # 2. Link targets a real file/directory inside the repository -> point cleanly to GitHub blob/tree
        try:
            rel_repo = resolved.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            return match.group(0)

        if resolved.exists():
            kind = "tree" if resolved.is_dir() else "blob"
            base = f"https://github.com/Kololu777/peanuts/{kind}/main/{rel_repo}"
            if fragment:
                base = f"{base}#{fragment}"
            return f"[{label}]({base})"

        return match.group(0)

    # Rewrite outside fenced code blocks only
    out_lines: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in markdown.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
        else:
            out_lines.append(_MD_LINK_RE.sub(_replace, line))
    return "".join(out_lines)


def on_files(files: Files, config: Any) -> Files:
    """Mount repo-wide README.md & architecture docs into MkDocs without duplicating files."""
    # Remove raw top-level copies under docs/ that are remapped into structured virtual paths
    remapped_docs_files = {
        Path(real_rel).relative_to("docs").as_posix()
        for real_rel in VIRTUAL_DOCS.values()
        if real_rel.startswith("docs/")
    }
    remapped_docs_files.add("_mkdocs_hook.py")

    for src_uri in list(remapped_docs_files):
        existing = files.get_file_from_path(src_uri)
        if existing is not None:
            files.remove(existing)

    # Mount every virtual doc directly from its real source file on disk
    for virt_path, real_rel in VIRTUAL_DOCS.items():
        real_file = (REPO_ROOT / real_rel).resolve()
        if not real_file.is_file():
            continue
        existing = files.get_file_from_path(virt_path)
        if existing is not None:
            files.remove(existing)
        raw_md = real_file.read_text(encoding="utf-8")
        rewritten = _rewrite_links(raw_md, real_source=real_file, virtual_path=virt_path)
        virtual_file = File.generated(config, virt_path, content=rewritten)
        files.append(virtual_file)

    return files


def on_serve(server: Any, config: Any, builder: Any) -> Any:
    """Watch root README.md, docs/, and src/{bots,hooks,skills} so edits live-reload."""
    watch_targets = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "docs",
        REPO_ROOT / "src" / "bots",
        REPO_ROOT / "src" / "hooks",
        REPO_ROOT / "src" / "skills",
    ]
    for target in watch_targets:
        if target.exists():
            server.watch(os.fspath(target), builder)
    return server
