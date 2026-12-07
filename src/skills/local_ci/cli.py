"""CLI entrypoint for `skills.local_ci` (`peanuts-skill-local-ci`, Docker + VM only, stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

from skills.local_ci import __version__
from skills.local_ci.config import (
    DEFAULT_CONFIG_FILENAME,
    DEFAULT_LOG_DIR,
    LocalCIConfigError,
    is_path_inside,
    load_config,
    render_starter_toml,
    resolve_config_path,
    resolve_repo_jobs,
)
from skills.local_ci.github_reporter import GHStatusRunner, _default_gh_runner, verify_github_pr_trigger
from skills.local_ci.models import (
    VALID_FULL_SHA_RE,
    CheckoutMode,
    GitHubTriggerContext,
    evaluate_trigger_security,
    is_valid_repo_slug,
)
from skills.local_ci.poller import PollCycleResult, run_poll_loop
from skills.local_ci.runner import (
    CommandExecutor,
    LocalCIRunError,
    default_command_executor,
    format_run_summary_markdown,
    resolve_job_order,
    run_ci,
)
from skills.local_ci.sandbox import SandboxError, _git_env
from skills.local_ci.skill_bundle import (
    ALL_PROVIDERS,
    ProviderName,
    ScopeKind,
    SkillInstallError,
    generate_self_hosted_guide,
    install_skill,
)

_GIT_FETCH_TIMEOUT = 60.0


class CliError(ValueError):
    """Raised on invalid CLI arguments."""


def _parse_providers_arg(raw: str) -> tuple[ProviderName, ...]:
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return ALL_PROVIDERS
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise CliError("--providers must specify at least one of: agy, claude, codex, all")
    selected: list[ProviderName] = []
    for part in parts:
        if part == "all":
            return ALL_PROVIDERS
        if part not in ("agy", "claude", "codex"):
            raise CliError(f"Unknown provider {part!r}; expected one of agy, claude, codex, all")
        typed: ProviderName = "agy" if part == "agy" else ("claude" if part == "claude" else "codex")
        if typed not in selected:
            selected.append(typed)
    return tuple(selected)


def _redact_remote_url(url: str) -> str:
    """Strip embedded `user:token@` credentials before displaying remote URLs in error messages."""
    cleaned = url.strip()
    try:
        sp = urllib.parse.urlsplit(cleaned)
        if sp.scheme and "@" in sp.netloc:
            host_part = sp.netloc.rsplit("@", 1)[1]
            return urllib.parse.urlunsplit((sp.scheme, f"***@{host_part}", sp.path, "", ""))
    except ValueError:
        pass
    if "@" in cleaned and "://" in cleaned:
        scheme, rest = cleaned.split("://", 1)
        if "@" in rest:
            return f"{scheme}://***@{rest.rsplit('@', 1)[1]}"
    return cleaned


def _extract_github_repo_from_remote(url: str) -> str | None:
    cleaned = url.strip()
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    try:
        sp = urllib.parse.urlsplit(cleaned)
        if sp.scheme in ("http", "https", "ssh") and sp.hostname and sp.hostname.lower() == "github.com":
            slug = sp.path.strip("/")
            if slug.count("/") == 1:
                return slug
    except ValueError:
        pass
    if cleaned.lower().startswith("git@github.com:"):
        slug = cleaned[len("git@github.com:") :].strip("/")
        if slug.count("/") == 1:
            return slug
    return None


def _resolve_git_toplevel(repo_root: Path) -> Path | None:
    git_env = _git_env()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    return Path(res.stdout.strip()).resolve()


def _is_config_inside_untrusted_repo(raw_cfg_path: Path, resolved_cfg_path: Path | None, repo_root: Path) -> bool:
    """Return True if the config path (pre- or post-symlink resolution) lies inside `repo_root` or its git toplevel."""
    roots = [repo_root.expanduser().resolve()]
    toplevel = _resolve_git_toplevel(roots[0])
    if toplevel is not None and toplevel not in roots:
        roots.append(toplevel)

    lexical_abs = Path(os.path.abspath(os.path.expanduser(str(raw_cfg_path))))
    candidates = [lexical_abs]
    if resolved_cfg_path is not None:
        candidates.append(resolved_cfg_path)
    for root in roots:
        for cand in candidates:
            try:
                cand.relative_to(root)
                return True
            except ValueError:
                pass
            if is_path_inside(cand, root):
                return True
    return False


def _verify_origin_matches_repository(
    repo_root: Path,
    expected_repo: str,
    *,
    allowed_repos: Sequence[str] = (),
) -> None:
    """Ensure `repo_root`'s `origin` remote matches `expected_repo` (fail-closed on mismatch or unknown URL)."""
    git_env = _git_env()
    try:
        res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise LocalCIRunError(f"Could not inspect git origin remote: {exc}") from exc
    if res.returncode != 0:
        # Local test repos without an `origin` remote are permitted only when no remote named `origin` exists.
        err_lower = res.stderr.lower()
        if "no such remote" in err_lower or "not a git repository" in err_lower:
            return
        raise LocalCIRunError(f"Failed to read git origin remote (exit {res.returncode}).")
    origin_slug = _extract_github_repo_from_remote(res.stdout)
    if origin_slug is None:
        if not allowed_repos:
            redacted = _redact_remote_url(res.stdout)
            raise LocalCIRunError(
                f"Cannot verify repository origin URL {redacted!r} against {expected_repo!r}; "
                "configure [security].allowed_repos explicitly for non-GitHub remotes."
            )
        return
    if origin_slug.lower() != expected_repo.lower():
        raise LocalCIRunError(
            f"Repository mismatch: --repo-root origin is {origin_slug!r}, but GitHub trigger is for {expected_repo!r}."
        )


def _fetch_sha_if_missing(
    repo_root: Path,
    ref: str,
    *,
    require_hex_sha: bool = True,
    pr_number: int | None = None,
) -> str:
    """Ensure a validated commit `ref` is available locally (never uses `--depth=1`) and return target ref/SHA."""
    if require_hex_sha and not VALID_FULL_SHA_RE.match(ref):
        raise LocalCIRunError(f"Refusing to fetch non-hex commit SHA: {ref!r}")
    if ref.startswith("-"):
        raise LocalCIRunError(f"Refusing option-like git ref: {ref!r}")

    git_env = _git_env()
    try:
        if VALID_FULL_SHA_RE.match(ref):
            check = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "-e", f"{ref}^{{commit}}"],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_FETCH_TIMEOUT,
                check=False,
            )
            if check.returncode == 0:
                return ref
            fetch = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "fetch", "--no-tags", "origin", ref],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_GIT_FETCH_TIMEOUT,
                check=False,
            )
            if fetch.returncode != 0 and pr_number is not None and pr_number > 0:
                # Fork PR commits on GitHub may only be advertised under `refs/pull/<num>/head`.
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "fetch",
                        "--no-tags",
                        "origin",
                        f"refs/pull/{pr_number}/head",
                    ],
                    cwd=repo_root,
                    env=git_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=_GIT_FETCH_TIMEOUT,
                    check=False,
                )
            verify = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "-e", f"{ref}^{{commit}}"],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_FETCH_TIMEOUT,
                check=False,
            )
            if verify.returncode == 0:
                return ref

        # Branch/tag ref with `--fetch`: fetch specific ref from origin and resolve `FETCH_HEAD` so
        # we test the freshly fetched remote tip rather than a stale local branch!
        if not VALID_FULL_SHA_RE.match(ref):
            ref_fetch = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "fetch", "--no-tags", "origin", ref],
                cwd=repo_root,
                env=git_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_GIT_FETCH_TIMEOUT,
                check=False,
            )
            if ref_fetch.returncode == 0:
                fh = subprocess.run(
                    ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
                    cwd=repo_root,
                    env=git_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
                if fh.returncode == 0 and fh.stdout.strip():
                    return fh.stdout.strip()

        fallback = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "fetch", "--no-tags", "origin"],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_GIT_FETCH_TIMEOUT,
            check=False,
        )
        recheck = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "cat-file", "-e", f"{ref}^{{commit}}"],
            cwd=repo_root,
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_FETCH_TIMEOUT,
            check=False,
        )
        if recheck.returncode != 0:
            raise SandboxError(
                f"`git fetch` failed to obtain commit {ref!r}: {_redact_remote_url(fallback.stderr.strip())}"
            )
        return ref
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SandboxError(f"`git fetch` failed for {ref}: {exc}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peanuts-skill-local-ci",
        description=(
            "Hardened local & self-hosted CI runner (isolated Docker / VM only) "
            "with fail-closed PR allowlists and GitHub Commit Status reporting (stdlib only)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    # init
    init_p = sub.add_parser("init", help="Write a hardened starter `.peanuts-ci.toml`.")
    init_p.add_argument("--repo-root", default=".", help="Target repository root (default: current directory).")
    init_p.add_argument(
        "-o",
        "--output",
        help=f"Output TOML path (default: <repo-root>/{DEFAULT_CONFIG_FILENAME}).",
    )
    init_p.add_argument(
        "--allowed-user",
        default="YOUR_GITHUB_LOGIN",
        help="GitHub username to prefill in [security].allowed_authors/allowed_senders.",
    )
    init_p.add_argument("--force", action="store_true", help="Overwrite if the file already exists.")

    # validate
    val_p = sub.add_parser("validate", help="Validate `.peanuts-ci.toml` and check security/DAG invariants.")
    val_p.add_argument("-c", "--config", help="Path to `.peanuts-ci.toml` (or PEANUTS_LOCAL_CI_CONFIG).")
    val_p.add_argument("--repo-root", default=".", help="Target repository root (default: current directory).")

    # list
    ls_p = sub.add_parser("list", help="List configured CI jobs in topological execution order.")
    ls_p.add_argument("-c", "--config", help="Path to `.peanuts-ci.toml` (or PEANUTS_LOCAL_CI_CONFIG).")
    ls_p.add_argument("--repo-root", default=".", help="Target repository root (default: current directory).")
    ls_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    # run
    run_p = sub.add_parser("run", help="Run CI jobs in isolated sandboxes (Docker / VM only).")
    run_p.add_argument("-c", "--config", help="Path to `.peanuts-ci.toml` (or PEANUTS_LOCAL_CI_CONFIG).")
    run_p.add_argument("--repo-root", default=".", help="Target repository root (default: current directory).")
    run_p.add_argument(
        "-j",
        "--job",
        action="append",
        default=[],
        dest="jobs",
        help="Run only the specified job(s) (repeatable).",
    )
    run_p.add_argument("--no-deps", action="store_true", help="Do not pull in `depends_on` jobs when --job is set.")
    run_p.add_argument("--ref", help="Git commit SHA / ref to snapshot (default: HEAD or event head_sha).")
    run_p.add_argument(
        "--checkout-mode",
        choices=["snapshot", "worktree", "working_tree"],
        help="Override security.checkout_mode (`working_tree` is allowed for local manual runs only).",
    )
    run_p.add_argument(
        "--from-working-tree",
        action="store_true",
        help="Shortcut for `--checkout-mode working_tree` (manual local edits only; forbidden with --from-github-event/--report-github).",
    )
    run_p.add_argument(
        "--jobs-from-working-tree",
        action="store_true",
        help="Read `jobs_from_repo` from the local working tree instead of `jobs_ref` (manual local testing only; forbidden with --from-github-event/--report-github/--comment-pr).",
    )
    run_p.add_argument(
        "--from-github-event",
        action="store_true",
        help="Read normalized PR event JSON from stdin (`peanuts-bot-github-pr`) and enforce [security] allowlist + outside-repo config.",
    )
    run_p.add_argument(
        "--no-verify-github-api",
        action="store_true",
        help="Skip independent `gh api` PR verification under --from-github-event (for offline testing only).",
    )
    run_p.add_argument(
        "--fetch",
        action="store_true",
        help="Run `git fetch` if the requested commit SHA is not yet present locally (auto-enabled with --from-github-event AFTER security gate).",
    )
    run_p.add_argument(
        "--report-github",
        action="store_true",
        help="Report per-job pending/success/failure Commit Statuses to GitHub via host `gh api`.",
    )
    run_p.add_argument(
        "--comment-pr",
        action="store_true",
        help="Create or update a single CI summary & coverage comment on the target GitHub PR via host `gh api`.",
    )
    run_p.add_argument(
        "-R", "--repo", help="GitHub `owner/repo` for --report-github/--comment-pr (inferred from event when set)."
    )
    run_p.add_argument("--sha", help="Commit SHA for --report-github (inferred from snapshot or event).")
    run_p.add_argument("--pr", type=int, help="GitHub PR number for --comment-pr (inferred from event when set).")
    run_p.add_argument(
        "--base-ref", help="Base branch/ref for diff-scoped coverage in PR comments (inferred from event when set)."
    )
    run_p.add_argument(
        "--dry-run", action="store_true", help="Print resolved hardened commands without executing them."
    )
    run_p.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown).",
    )

    # poll
    poll_p = sub.add_parser(
        "poll",
        help="Outbound-only PR poller (no inbound webhook/tunnel required): polls open PRs and runs isolated CI.",
    )
    poll_p.add_argument("-c", "--config", required=True, help="Trusted CI config path OUTSIDE --repo-root.")
    poll_p.add_argument("--repo-root", default=".", help="Local git repository checkout path.")
    poll_p.add_argument(
        "-R", "--repo", help="GitHub `owner/repo` to poll (inferred from [security].allowed_repos when unambiguous)."
    )
    poll_p.add_argument("--interval", type=int, default=60, help="Polling interval in seconds (default: 60, min: 5).")
    poll_p.add_argument("--once", action="store_true", help="Run a single poll cycle and exit.")
    poll_p.add_argument("--state-file", help="Path to local dedup state JSON (default: <log_dir>/poll-state.json).")
    poll_p.add_argument(
        "--no-report-github", action="store_true", help="Disable posting Commit Statuses back to GitHub."
    )
    poll_p.add_argument(
        "--comment-pr", action="store_true", help="Force posting/updating PR summary & coverage comment."
    )
    poll_p.add_argument(
        "--dry-run", action="store_true", help="Evaluate open PRs and security policy without executing CI."
    )

    # guide
    gd_p = sub.add_parser(
        "guide",
        help="Generate a copy-pasteable Markdown guide for wiring `github_pr` Bot + Docker / Local VM / GCP VM.",
    )
    gd_p.add_argument("--repo", default="owner/repo", help="GitHub repository (`owner/repo`).")
    gd_p.add_argument("--repo-root", default=".", help="Local repository checkout path.")
    gd_p.add_argument("--allowed-user", default="YOUR_GITHUB_LOGIN", help="Allowed GitHub login.")
    gd_p.add_argument(
        "-c",
        "--config",
        default="~/.config/peanuts/local-ci.toml",
        help="Trusted CI config path OUTSIDE the repository (default: ~/.config/peanuts/local-ci.toml).",
    )
    gd_p.add_argument("-o", "--output", help="Write guide to file instead of stdout.")

    # install-skill
    inst_p = sub.add_parser(
        "install-skill",
        help="Install the bundled `local-ci-run` skill for agy / Claude Code / Codex CLI.",
    )
    inst_p.add_argument("--providers", default="agy,claude,codex", help="agy, claude, codex, comma-separated, or all.")
    inst_p.add_argument("--scope", choices=["global", "project"], default="global", help="Install scope.")
    inst_p.add_argument("--project-root", help="Project root when --scope project is used.")
    inst_p.add_argument("--symlink", action="store_true", help="Create symlinks instead of copying.")
    inst_p.add_argument("--force", action="store_true", help="Overwrite existing skill directories.")
    inst_p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk.")
    inst_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")

    return parser


def _cmd_init(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve()
    out_path = Path(args.output).expanduser() if args.output else (repo_root / DEFAULT_CONFIG_FILENAME)
    if out_path.exists() and not args.force:
        print(f"Error: {out_path} already exists (pass --force to overwrite)", file=sys.stderr)
        return 2
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_starter_toml(repo_root, allowed_user=args.allowed_user), encoding="utf-8")
    print(f"Created {out_path}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve()
    cfg_path = resolve_config_path(args.config, repo_root=repo_root)
    cfg = load_config(cfg_path)
    if cfg.jobs_from_repo is not None:
        cfg = resolve_repo_jobs(cfg, repo_root=repo_root)
    ordered = resolve_job_order(cfg.jobs)
    print(f"Config OK: {cfg.source_path}")
    if cfg.jobs_from_repo is not None:
        print(f"  jobs_from_repo:   {cfg.jobs_from_repo} (ref={cfg.jobs_ref})")
    print(f"  default backend:  {cfg.runner.backend}")
    print(f"  checkout mode:    {cfg.security.checkout_mode} (ignore_forks={cfg.security.ignore_forks})")
    print(f"  allowed_authors:  {list(cfg.security.allowed_authors)}")
    print(f"  allowed_senders:  {list(cfg.security.allowed_senders)}")
    print(f"  enabled jobs ({len(ordered)}): {', '.join(j.name for j in ordered)}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve()
    cfg_path = resolve_config_path(args.config, repo_root=repo_root)
    cfg = load_config(cfg_path)
    if cfg.jobs_from_repo is not None:
        cfg = resolve_repo_jobs(cfg, repo_root=repo_root)
    ordered = resolve_job_order(cfg.jobs)
    if args.as_json:
        print(
            json.dumps(
                {
                    "config": str(cfg.source_path),
                    "jobs": [
                        {
                            "name": j.name,
                            "backend": j.backend,
                            "image": j.image,
                            "network": j.network,
                            "depends_on": list(j.depends_on),
                            "command": list(j.command),
                        }
                        for j in ordered
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    for j in ordered:
        deps = f" (after: {', '.join(j.depends_on)})" if j.depends_on else ""
        target = " ".join(j.command)
        print(f"- {j.name} [{j.backend}, net={j.network}]{deps}: {target}")
    return 0


def _cmd_run(
    args: argparse.Namespace,
    *,
    stdin_text: str | None,
    executor: CommandExecutor,
    gh_status_runner: GHStatusRunner | None,
) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve()
    cfg_path = resolve_config_path(args.config, repo_root=repo_root)
    cfg = load_config(cfg_path)

    # LOCAL_CI-01 + F-01 + F-03: Even on manual `run`, an in-repo `.peanuts-ci.toml` is untrusted repo data
    # and MUST NOT define `[vm]`, `jobs.env`, `pass_env`, `network="bridge"`, `gpus`, `read_only_root=false`,
    # `run_as_non_root=false`, `checkout_mode="worktree"`, custom `log_dir`, or `--report-github`.
    in_repo_cfg = _is_config_inside_untrusted_repo(cfg_path, cfg.source_path, repo_root)
    if in_repo_cfg:
        if cfg.vm.command_prefix or any(j.backend == "vm" for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: [vm] / backend='vm' executes command_prefix on the host and MUST be loaded "
                f"from a trusted config file OUTSIDE --repo-root (got {cfg.source_path})."
            )
        if not cfg.runner.run_as_non_root:
            raise LocalCIRunError(
                "Security policy: run_as_non_root=false is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if not cfg.runner.read_only_root or any(not j.read_only_root for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: read_only_root=false is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if any(j.pass_env for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: pass_env (host environment forwarding) is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if any(j.env for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: [jobs.env] is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if cfg.runner.network != "none" or any(j.network != "none" for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: network != 'none' is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if cfg.runner.gpus is not None or any(j.gpus is not None for j in cfg.jobs):
            raise LocalCIRunError(
                "Security policy: gpus access is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if cfg.runner.max_parallel_jobs > 1:
            raise LocalCIRunError(
                "Security policy: runner.max_parallel_jobs > 1 is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if cfg.security.checkout_mode != "snapshot" or (
            args.checkout_mode is not None and args.checkout_mode != "snapshot"
        ):
            raise LocalCIRunError(
                "Security policy: checkout_mode other than 'snapshot' ('worktree' / 'working_tree') is prohibited "
                "with an in-repo config file; use 'snapshot' or a trusted config OUTSIDE --repo-root."
            )
        default_log_dir = Path(DEFAULT_LOG_DIR).expanduser().resolve()
        if cfg.runner.log_dir.expanduser().resolve() != default_log_dir:
            raise LocalCIRunError(
                "Security policy: custom runner.log_dir is prohibited in an in-repo config file; "
                "use a trusted config OUTSIDE --repo-root."
            )
        if cfg.jobs_from_repo is not None or cfg.job_overrides:
            raise LocalCIRunError(
                "Security policy: jobs_from_repo and [job_overrides] require a trusted host config OUTSIDE --repo-root."
            )
        if (
            args.report_github
            or args.comment_pr
            or cfg.github.status_context_prefix != "peanuts-ci"
            or cfg.github.target_url_template is not None
            or cfg.github.post_pr_comment
            or cfg.github.pr_comment_include_failure_logs
            or cfg.github.pr_comment_use_tester
            or bool(cfg.github.watch_branches)
            or cfg.github.pr_comment_marker != "peanuts-local-ci-summary"
            or any(j.coverage_xml is not None or j.junit_xml is not None for j in cfg.jobs)
        ):
            raise LocalCIRunError(
                "Security policy: --report-github, --comment-pr, coverage_xml, and custom [github] settings require "
                "a trusted config file OUTSIDE --repo-root so untrusted PRs cannot spoof GitHub statuses or PR comments."
            )

    trigger: GitHubTriggerContext | None = None
    if args.from_github_event:
        if in_repo_cfg:
            raise LocalCIRunError(
                f"Security policy: --from-github-event requires a trusted config file OUTSIDE --repo-root "
                f"(got {cfg.source_path} inside {repo_root}). Pass --config ~/.config/peanuts/local-ci.toml."
            )
        raw_stdin = stdin_text if stdin_text is not None else sys.stdin.read()
        if not raw_stdin.strip():
            raise CliError("--from-github-event requires a JSON payload on stdin")
        trigger = GitHubTriggerContext.from_json_text(raw_stdin)

        # Enforce authorization (and optional GitHub API check) BEFORE any `git fetch` on the host!
        if not args.no_verify_github_api and not args.dry_run:
            ver = (
                verify_github_pr_trigger(trigger, runner=gh_status_runner)
                if gh_status_runner is not None
                else verify_github_pr_trigger(trigger)
            )
            if not ver.ok or ver.verified_context is None:
                raise LocalCIRunError(f"GitHub PR verification failed: {ver.reason}")
            trigger = ver.verified_context

        # LOCAL_CI-04: Reject CLI overrides that diverge from the verified GitHub PR event!
        if args.ref and args.ref.strip().lower() != trigger.head_sha.lower():
            raise LocalCIRunError(
                f"Refusing conflicting --ref {args.ref!r} under --from-github-event (verified head_sha={trigger.head_sha})."
            )
        if args.sha and args.sha.strip().lower() != trigger.head_sha.lower():
            raise LocalCIRunError(
                f"Refusing conflicting --sha {args.sha!r} under --from-github-event (verified head_sha={trigger.head_sha})."
            )
        if args.repo and args.repo.strip().lower() != trigger.repository.lower():
            raise LocalCIRunError(
                f"Refusing conflicting --repo {args.repo!r} under --from-github-event (verified repo={trigger.repository})."
            )
        if args.pr is not None and trigger.pr_number is not None and args.pr != trigger.pr_number:
            raise LocalCIRunError(
                f"Refusing conflicting --pr {args.pr!r} under --from-github-event (verified pr_number={trigger.pr_number})."
            )

        decision = evaluate_trigger_security(cfg.security, trigger)
        if not decision.allowed:
            raise LocalCIRunError(decision.reason)

        if not args.dry_run:
            _verify_origin_matches_repository(repo_root, trigger.repository, allowed_repos=cfg.security.allowed_repos)

    checkout_override: CheckoutMode | None = None
    if args.from_working_tree:
        checkout_override = "working_tree"
    elif args.checkout_mode:
        mode = str(args.checkout_mode)
        checkout_override = "snapshot" if mode == "snapshot" else ("worktree" if mode == "worktree" else "working_tree")

    target_ref = trigger.head_sha if trigger is not None else args.ref
    if (args.fetch or args.from_github_event) and target_ref and not args.dry_run:
        fetched_ref = _fetch_sha_if_missing(
            repo_root,
            target_ref,
            require_hex_sha=bool(args.from_github_event),
            pr_number=trigger.pr_number if trigger is not None else None,
        )
        if isinstance(fetched_ref, str) and fetched_ref:
            target_ref = fetched_ref

    if args.jobs_from_working_tree and (args.from_github_event or args.report_github or args.comment_pr):
        raise LocalCIRunError(
            "Security policy: --jobs-from-working-tree is prohibited with --from-github-event, --report-github, or --comment-pr."
        )
    if cfg.jobs_from_repo is not None:
        cfg = resolve_repo_jobs(cfg, repo_root=repo_root, use_working_tree=bool(args.jobs_from_working_tree))

    summary = run_ci(
        cfg,
        repo_root=repo_root,
        selected_jobs=args.jobs,
        include_dependencies=not bool(args.no_deps),
        checkout_mode_override=checkout_override,
        commit_ref=target_ref,
        trigger=trigger,
        verify_github_trigger=False,  # Already verified above when --from-github-event is set
        report_github=bool(args.report_github),
        comment_pr=bool(args.comment_pr),
        github_repo=trigger.repository if trigger is not None else args.repo,
        github_sha=trigger.head_sha if trigger is not None else args.sha,
        github_pr_number=trigger.pr_number if trigger is not None else args.pr,
        base_ref=args.base_ref,
        dry_run=bool(args.dry_run),
        executor=executor,
        gh_status_runner=gh_status_runner,
    )

    if args.format == "json":
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_run_summary_markdown(summary), end="")

    # LOCAL_CI-05 + F-06: If --report-github was requested and any status post was skipped or failed, never exit 0.
    has_report_failure = bool(args.report_github and not args.dry_run) and any(
        j.github_status_reported is None or j.github_status_reported.startswith("error:") for j in summary.jobs
    )
    has_comment_failure = bool(args.comment_pr and not args.dry_run) and (
        summary.pr_comment_reported is None or summary.pr_comment_reported.startswith("error:")
    )
    if has_report_failure or has_comment_failure:
        return 1
    return 0 if summary.overall in ("passed", "dry_run") else 1


def _cmd_poll(
    args: argparse.Namespace,
    *,
    executor: CommandExecutor,
    gh_status_runner: GHStatusRunner | None,
) -> int:
    repo_root = Path(args.repo_root).expanduser().resolve()
    cfg_path = resolve_config_path(args.config, repo_root=repo_root)
    cfg = load_config(cfg_path)

    if _is_config_inside_untrusted_repo(cfg_path, cfg.source_path, repo_root):
        raise LocalCIRunError(
            f"Security policy: `poll` requires a trusted config file OUTSIDE --repo-root "
            f"(got {cfg.source_path} inside {repo_root})."
        )

    repo_slug = args.repo.strip() if args.repo else None
    if not repo_slug:
        concrete = [r for r in cfg.security.allowed_repos if "*" not in r and "?" not in r and is_valid_repo_slug(r)]
        if len(concrete) == 1:
            repo_slug = concrete[0]
        else:
            raise CliError(
                "Specify --repo owner/repo (or configure exactly one concrete repo in [security].allowed_repos)."
            )
    if not is_valid_repo_slug(repo_slug):
        raise CliError(f"Invalid --repo slug: {repo_slug!r}")

    if not args.dry_run:
        _verify_origin_matches_repository(repo_root, repo_slug, allowed_repos=cfg.security.allowed_repos)

    state_file = (
        Path(args.state_file).expanduser() if args.state_file else cfg.runner.log_dir.expanduser() / "poll-state.json"
    )
    runner_fn = gh_status_runner if gh_status_runner is not None else _default_gh_runner

    def _fetch(root: Path, sha: str, pr_num: int | None) -> str:
        return _fetch_sha_if_missing(root, sha, require_hex_sha=True, pr_number=pr_num)

    def _on_cycle(cycle: PollCycleResult) -> None:
        if cycle.error:
            return
        for dec in cycle.decisions:
            if dec.action == "skipped_seen" and not args.once:
                continue
            extra = f" overall={dec.overall} run={dec.run_id}" if dec.run_id else ""
            target_label = f"{cycle.repository}@{dec.branch}" if dec.branch else f"{cycle.repository}#{dec.pr_number}"
            sha_label = dec.head_sha[:7] if dec.head_sha else "-"
            print(
                f"[poll] {target_label} ({sha_label}, by {dec.pr_author}): {dec.action}{extra} — {dec.reason}",
                flush=True,
            )
        if args.once and not cycle.decisions:
            print(f"[poll] {cycle.repository}: 0 open PRs", flush=True)

    return run_poll_loop(
        cfg,
        repository=repo_slug,
        repo_root=repo_root,
        state_file=state_file,
        interval_seconds=max(5, int(args.interval)),
        once=bool(args.once),
        fetch_fn=_fetch,
        report_github=not bool(args.no_report_github),
        comment_pr=bool(args.comment_pr or cfg.github.post_pr_comment),
        dry_run=bool(args.dry_run),
        executor=executor,
        gh_runner=runner_fn,
        on_cycle=_on_cycle,
    )


def _cmd_guide(args: argparse.Namespace) -> int:
    repo_root = str(Path(args.repo_root).expanduser().resolve())
    md = generate_self_hosted_guide(
        repo=args.repo,
        repo_root=repo_root,
        allowed_user=args.allowed_user,
        config_path=args.config,
    )
    if args.output:
        out = Path(args.output).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        print(f"Wrote guide to {out.resolve()}")
    else:
        print(md, end="")
    return 0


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


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin_text: str | None = None,
    executor: CommandExecutor = default_command_executor,
    gh_status_runner: GHStatusRunner | None = None,
) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "init":
            return _cmd_init(args)
        if args.subcommand == "validate":
            return _cmd_validate(args)
        if args.subcommand == "list":
            return _cmd_list(args)
        if args.subcommand == "run":
            return _cmd_run(args, stdin_text=stdin_text, executor=executor, gh_status_runner=gh_status_runner)
        if args.subcommand == "poll":
            return _cmd_poll(args, executor=executor, gh_status_runner=gh_status_runner)
        if args.subcommand == "guide":
            return _cmd_guide(args)
        if args.subcommand == "install-skill":
            return _cmd_install_skill(args)
        parser.error(f"Unknown subcommand: {args.subcommand}")
    except (
        CliError,
        LocalCIConfigError,
        LocalCIRunError,
        SandboxError,
        SkillInstallError,
        ValueError,
        OSError,
        shutil.Error,
        tarfile.TarError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0
