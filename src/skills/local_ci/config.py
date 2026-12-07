"""TOML configuration loader and validator for `skills.local_ci` (Docker + VM only, stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from skills.local_ci.models import BackendName, CheckoutMode, SecurityPolicy

DEFAULT_CONFIG_FILENAME = ".peanuts-ci.toml"
DEFAULT_LOG_DIR = "~/.cache/peanuts-local-ci/logs"
DEFAULT_DOCKER_IMAGE = "python:3.12-slim"

VALID_BACKENDS: frozenset[str] = frozenset({"docker", "vm"})
VALID_CHECKOUT_MODES: frozenset[str] = frozenset({"snapshot", "worktree", "working_tree"})
VALID_NETWORKS: frozenset[str] = frozenset({"none", "bridge"})

_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MEM_RE = re.compile(r"^\d+(?:\.\d+)?[bBkKmMgG]?$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")
_GPUS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9=,:._-]{0,127}$")
_REMOTE_WORKDIR_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")

# Environment variables that must NEVER be forwarded blindly into untrusted CI containers/VMs.
FORBIDDEN_PASS_ENV_NAMES: frozenset[str] = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITHUB_WEBHOOK_SECRET",
        "BUILDKITE_API_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GCP_SERVICE_ACCOUNT_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "CLAUDE_API_KEY",
        "NPM_TOKEN",
        "PYPI_TOKEN",
        "HF_TOKEN",
        "SLACK_WEBHOOK_URL",
        "DOCKER_AUTH_CONFIG",
        "DOCKER_CONFIG",
        "DOCKER_HOST",
        "SSH_AUTH_SOCK",
        "GIT_ASKPASS",
        "PGPASSWORD",
        "DATABASE_URL",
        "KUBECONFIG",
        "TS_AUTHKEY",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "ENV",
    }
)

_SSH_VALUE_OPTS: frozenset[str] = frozenset(
    {
        "-b",
        "-B",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)


def has_ssh_agent_forwarding(prefix: tuple[str, ...]) -> bool:
    """Detect any SSH agent forwarding option (`-A`, `-At`, `--ssh-flag=-A`, `ForwardAgent=yes/true/ask`)."""
    expect_opt_value = False
    expect_ssh_opt_kv = False
    for tok in prefix:
        if tok == "--":
            break
        if expect_ssh_opt_kv:
            expect_ssh_opt_kv = False
            norm = " ".join(tok.lower().replace("=", " ").split())
            if norm.startswith("forwardagent ") and norm.split(" ", 1)[1] not in ("no", "false"):
                return True
            continue
        if expect_opt_value:
            expect_opt_value = False
            continue

        low = tok.lower()
        compact = " ".join(low.replace("=", " ").split())
        if "forwardagent " in f"{compact} ":
            after = compact.split("forwardagent ", 1)[1].split(" ", 1)[0]
            if after not in ("no", "false"):
                return True
        if low.startswith("--ssh-flag="):
            flag_val = tok.split("=", 1)[1]
            if has_ssh_agent_forwarding((flag_val,)):
                return True
            continue
        if tok == "-o":
            expect_ssh_opt_kv = True
            continue
        if tok.startswith("-o") and len(tok) > 2:
            kv = " ".join(tok[2:].lower().replace("=", " ").split())
            if kv.startswith("forwardagent ") and kv.split(" ", 1)[1] not in ("no", "false"):
                return True
            continue
        if tok in _SSH_VALUE_OPTS:
            expect_opt_value = True
            continue
        if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
            # Walk bundled short flags; stop if an option consuming the rest of the token as its value appears.
            for ch in tok[1:]:
                if f"-{ch}" in _SSH_VALUE_OPTS:
                    break
                if ch == "A":
                    return True
    return False


_TOP_KEYS = frozenset({"runner", "security", "github", "vm", "jobs", "jobs_from_repo", "jobs_ref", "job_overrides"})
_REPO_JOBS_TOP_KEYS = frozenset({"jobs"})
_RUNNER_KEYS = frozenset(
    {
        "backend",
        "default_image",
        "network",
        "memory",
        "cpus",
        "pids_limit",
        "read_only_root",
        "run_as_non_root",
        "tmpfs_size",
        "timeout_seconds",
        "log_dir",
        "gpus",
        "max_parallel_jobs",
    }
)
_SECURITY_KEYS = frozenset(
    {
        "allowed_authors",
        "allowed_senders",
        "allowed_author_associations",
        "allowed_repos",
        "ignore_forks",
        "checkout_mode",
        "approval_labels",
        "allow_approved_forks",
    }
)
_GITHUB_KEYS = frozenset(
    {
        "status_context_prefix",
        "report_on_start",
        "target_url_template",
        "post_pr_comment",
        "pr_comment_marker",
        "pr_comment_include_failure_logs",
        "pr_comment_max_log_chars",
        "pr_comment_use_tester",
        "watch_branches",
    }
)
_VM_KEYS = frozenset({"command_prefix", "remote_workdir", "keep_remote_workdir", "use_ssh_agent"})
_JOB_KEYS = frozenset(
    {
        "name",
        "command",
        "backend",
        "image",
        "workdir",
        "network",
        "memory",
        "cpus",
        "pids_limit",
        "read_only_root",
        "timeout_seconds",
        "env",
        "pass_env",
        "depends_on",
        "gpus",
        "coverage_xml",
        "junit_xml",
        "enabled",
    }
)
# Public repo-side `.github/peanuts-ci.toml` can ONLY declare non-privileged job definitions.
# Host security boundaries (gpus, network, memory/cpus/pids, read_only_root, pass_env, backend)
# MUST live in the trusted host config (`[runner]` / `[job_overrides]`).
_REPO_JOB_KEYS = frozenset(
    {
        "name",
        "command",
        "image",
        "workdir",
        "timeout_seconds",
        "env",
        "depends_on",
        "coverage_xml",
        "junit_xml",
        "enabled",
    }
)
_JOB_OVERRIDE_KEYS = frozenset(
    {
        "backend",
        "image",
        "network",
        "memory",
        "cpus",
        "pids_limit",
        "read_only_root",
        "timeout_seconds",
        "env",
        "pass_env",
        "gpus",
        "coverage_xml",
        "junit_xml",
        "enabled",
    }
)


class LocalCIConfigError(ValueError):
    """Raised when `.peanuts-ci.toml` is invalid or violates security invariants."""


@dataclass(frozen=True)
class RunnerDefaults:
    """Default execution & hardening settings for isolated CI jobs (Docker / VM only)."""

    backend: BackendName = "docker"
    default_image: str = DEFAULT_DOCKER_IMAGE
    network: str = "none"
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: int = 256
    read_only_root: bool = True
    run_as_non_root: bool = True
    tmpfs_size: str = "512m"
    timeout_seconds: int = 600
    log_dir: Path = Path(DEFAULT_LOG_DIR)
    gpus: str | None = None
    max_parallel_jobs: int = 1


@dataclass(frozen=True)
class GitHubReportConfig:
    """Configuration for reporting results back to GitHub Commit Status and PR Comments."""

    status_context_prefix: str = "peanuts-ci"
    report_on_start: bool = True
    target_url_template: str | None = None
    post_pr_comment: bool = False
    pr_comment_marker: str = "peanuts-local-ci-summary"
    pr_comment_include_failure_logs: bool = False
    pr_comment_max_log_chars: int = 4000
    pr_comment_use_tester: bool = False
    watch_branches: tuple[str, ...] = ()


@dataclass(frozen=True)
class VMBackendConfig:
    """Configuration for executing jobs inside a local VM (Lima/Multipass) or remote GCP VM via SSH."""

    command_prefix: tuple[str, ...] = ()
    remote_workdir: str = "/tmp/peanuts-ci"
    keep_remote_workdir: bool = False
    use_ssh_agent: bool = False


@dataclass(frozen=True)
class JobSpec:
    """Single declared CI job."""

    name: str
    backend: BackendName
    command: tuple[str, ...] = ()
    image: str | None = None
    workdir: str | None = None
    network: str = "none"
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: int = 256
    read_only_root: bool = True
    timeout_seconds: int = 600
    env: tuple[tuple[str, str], ...] = ()
    pass_env: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    gpus: str | None = None
    coverage_xml: str | None = None
    junit_xml: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class JobOverride:
    """Host-side per-job override matched by glob pattern (e.g. `test-gpu-*`)."""

    pattern: str
    backend: BackendName | None = None
    image: str | None = None
    network: str | None = None
    memory: str | None = None
    cpus: str | None = None
    pids_limit: int | None = None
    read_only_root: bool | None = None
    timeout_seconds: int | None = None
    env: tuple[tuple[str, str], ...] = ()
    pass_env: tuple[str, ...] | None = None
    gpus: str | None = None
    coverage_xml: str | None = None
    junit_xml: str | None = None
    enabled: bool | None = None


@dataclass(frozen=True)
class LocalCIConfig:
    """Validated top-level `.peanuts-ci.toml` configuration."""

    runner: RunnerDefaults
    security: SecurityPolicy
    github: GitHubReportConfig
    vm: VMBackendConfig
    jobs: tuple[JobSpec, ...]
    source_path: Path | None = None
    jobs_from_repo: str | None = None
    jobs_ref: str = "origin/main"
    job_overrides: tuple[JobOverride, ...] = ()


def _require_table(parent: dict[str, object], key: str, allowed_keys: frozenset[str]) -> dict[str, object]:
    raw = parent.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise LocalCIConfigError(f"[{key}] must be a TOML table")
    table: dict[str, object] = {str(k): v for k, v in raw.items()}
    unknown = set(table.keys()) - allowed_keys
    if unknown:
        raise LocalCIConfigError(f"[{key}] has unknown keys: {sorted(unknown)}")
    return table


def _str_list(raw: object, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise LocalCIConfigError(f"{field_name} must be a list of non-empty strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise LocalCIConfigError(f"{field_name} must be a list of non-empty strings")
        out.append(item.strip())
    return tuple(out)


def _bool_val(table: dict[str, object], key: str, default: bool, scope: str) -> bool:
    raw = table.get(key, default)
    if not isinstance(raw, bool):
        raise LocalCIConfigError(f"{scope}.{key} must be a boolean")
    return raw


def _int_val(table: dict[str, object], key: str, default: int, scope: str, *, minimum: int = 1) -> int:
    raw = table.get(key, default)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < minimum:
        raise LocalCIConfigError(f"{scope}.{key} must be an integer >= {minimum}")
    return raw


def _str_val(table: dict[str, object], key: str, default: str, scope: str) -> str:
    raw = table.get(key, default)
    if not isinstance(raw, str) or not raw.strip():
        raise LocalCIConfigError(f"{scope}.{key} must be a non-empty string")
    return raw.strip()


def _opt_str(table: dict[str, object], key: str, scope: str) -> str | None:
    raw = table.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise LocalCIConfigError(f"{scope}.{key} must be a non-empty string when set")
    return raw.strip()


def _parse_backend(raw: str, scope: str) -> BackendName:
    lowered = raw.strip().lower()
    if lowered == "docker":
        return "docker"
    if lowered == "vm":
        return "vm"
    raise LocalCIConfigError(
        f"{scope} only permits isolated backends {sorted(VALID_BACKENDS)} ('act' and 'host' are prohibited), got {raw!r}"
    )


def _parse_checkout_mode(raw: str) -> CheckoutMode:
    lowered = raw.strip().lower()
    if lowered == "snapshot":
        return "snapshot"
    if lowered == "worktree":
        return "worktree"
    if lowered == "working_tree":
        return "working_tree"
    raise LocalCIConfigError(f"security.checkout_mode must be one of {sorted(VALID_CHECKOUT_MODES)}, got {raw!r}")


def _validate_network(network: str, scope: str) -> str:
    lowered = network.strip().lower()
    if lowered not in VALID_NETWORKS:
        raise LocalCIConfigError(
            f"{scope} must be one of {sorted(VALID_NETWORKS)} ('host' network is prohibited), got {network!r}"
        )
    return lowered


def _validate_memory(memory: str, scope: str) -> str:
    if not _MEM_RE.match(memory):
        raise LocalCIConfigError(f"{scope} has invalid memory limit {memory!r} (e.g. '4g', '512m')")
    num_part = memory.rstrip("bBkKmMgG")
    try:
        val = float(num_part)
    except ValueError as exc:
        raise LocalCIConfigError(f"{scope} has invalid memory limit {memory!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise LocalCIConfigError(f"{scope} memory limit must be > 0 (0 disables Docker memory limit), got {memory!r}")
    return memory


def _validate_cpus(cpus: str, scope: str) -> str:
    try:
        val = float(cpus)
    except ValueError as exc:
        raise LocalCIConfigError(f"{scope} must be a positive finite number string (e.g. '2', '1.5')") from exc
    if not math.isfinite(val) or val <= 0:
        raise LocalCIConfigError(f"{scope} must be a finite number > 0")
    return cpus


def _validate_image(image: str, scope: str) -> str:
    if not _IMAGE_RE.match(image) or ".." in image:
        raise LocalCIConfigError(f"{scope} has invalid Docker image reference: {image!r}")
    return image


def _validate_gpus(gpus: str | None, scope: str) -> str | None:
    if gpus is None:
        return None
    if not _GPUS_RE.match(gpus):
        raise LocalCIConfigError(f"{scope} has invalid gpus specification: {gpus!r}")
    return gpus


def _validate_remote_workdir(path: str) -> str:
    if not _REMOTE_WORKDIR_RE.match(path) or ".." in path.split("/"):
        raise LocalCIConfigError(
            f"vm.remote_workdir must be a clean absolute POSIX path without spaces or '..', got {path!r}"
        )
    return path


def _validate_dag(jobs: tuple[JobSpec, ...]) -> None:
    by_name = {j.name: j for j in jobs}
    for job in jobs:
        for dep in job.depends_on:
            if dep not in by_name:
                raise LocalCIConfigError(f"Job {job.name!r} depends_on unknown job {dep!r}")
            if dep == job.name:
                raise LocalCIConfigError(f"Job {job.name!r} cannot depend on itself")
            if job.enabled and not by_name[dep].enabled:
                raise LocalCIConfigError(f"Enabled job {job.name!r} cannot depend on disabled job {dep!r}")

    # Cycle detection via 3-color DFS
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def _visit(name: str) -> None:
        st = state.get(name, 0)
        if st == 1:
            raise LocalCIConfigError(f"Circular job dependency detected involving {name!r}")
        if st == 2:
            return
        state[name] = 1
        for dep in by_name[name].depends_on:
            _visit(dep)
        state[name] = 2

    for job in jobs:
        _visit(job.name)


def parse_config_dict(
    data: dict[str, object],
    *,
    base_dir: Path | None = None,
    source_path: Path | None = None,
) -> LocalCIConfig:
    """Validate raw TOML dictionary into a `LocalCIConfig`."""
    unknown_top = set(data.keys()) - _TOP_KEYS
    if unknown_top:
        raise LocalCIConfigError(f"Unknown top-level keys in config: {sorted(unknown_top)}")

    runner_tbl = _require_table(data, "runner", _RUNNER_KEYS)
    sec_tbl = _require_table(data, "security", _SECURITY_KEYS)
    gh_tbl = _require_table(data, "github", _GITHUB_KEYS)
    vm_tbl = _require_table(data, "vm", _VM_KEYS)

    raw_log_dir = _str_val(runner_tbl, "log_dir", DEFAULT_LOG_DIR, "runner")
    log_dir = Path(raw_log_dir).expanduser()
    if base_dir is not None and not log_dir.is_absolute():
        log_dir = (base_dir / log_dir).resolve()

    default_backend = _parse_backend(_str_val(runner_tbl, "backend", "docker", "runner"), "runner.backend")

    raw_max_parallel = _int_val(runner_tbl, "max_parallel_jobs", 1, "runner", minimum=1)
    if raw_max_parallel > 16:
        raise LocalCIConfigError(f"runner.max_parallel_jobs must be <= 16, got {raw_max_parallel}")

    runner = RunnerDefaults(
        backend=default_backend,
        default_image=_validate_image(
            _str_val(runner_tbl, "default_image", DEFAULT_DOCKER_IMAGE, "runner"),
            "runner.default_image",
        ),
        network=_validate_network(_str_val(runner_tbl, "network", "none", "runner"), "runner.network"),
        memory=_validate_memory(_str_val(runner_tbl, "memory", "4g", "runner"), "runner.memory"),
        cpus=_validate_cpus(str(runner_tbl.get("cpus", "2")).strip(), "runner.cpus"),
        pids_limit=_int_val(runner_tbl, "pids_limit", 256, "runner", minimum=16),
        read_only_root=_bool_val(runner_tbl, "read_only_root", True, "runner"),
        run_as_non_root=_bool_val(runner_tbl, "run_as_non_root", True, "runner"),
        tmpfs_size=_validate_memory(_str_val(runner_tbl, "tmpfs_size", "512m", "runner"), "runner.tmpfs_size"),
        timeout_seconds=_int_val(runner_tbl, "timeout_seconds", 600, "runner", minimum=1),
        log_dir=log_dir,
        gpus=_validate_gpus(_opt_str(runner_tbl, "gpus", "runner"), "runner.gpus"),
        max_parallel_jobs=raw_max_parallel,
    )

    security = SecurityPolicy(
        allowed_authors=_str_list(sec_tbl.get("allowed_authors"), "security.allowed_authors"),
        allowed_senders=_str_list(sec_tbl.get("allowed_senders"), "security.allowed_senders"),
        allowed_author_associations=tuple(
            a.upper()
            for a in _str_list(sec_tbl.get("allowed_author_associations"), "security.allowed_author_associations")
        ),
        allowed_repos=_str_list(sec_tbl.get("allowed_repos"), "security.allowed_repos"),
        ignore_forks=_bool_val(sec_tbl, "ignore_forks", True, "security"),
        checkout_mode=_parse_checkout_mode(_str_val(sec_tbl, "checkout_mode", "snapshot", "security")),
        approval_labels=_str_list(sec_tbl.get("approval_labels"), "security.approval_labels"),
        allow_approved_forks=_bool_val(sec_tbl, "allow_approved_forks", False, "security"),
    )

    raw_marker = _str_val(gh_tbl, "pr_comment_marker", "peanuts-local-ci-summary", "github")
    if not _JOB_NAME_RE.match(raw_marker):
        raise LocalCIConfigError(f"github.pr_comment_marker {raw_marker!r} must match {_JOB_NAME_RE.pattern}")
    raw_max_log_chars = _int_val(gh_tbl, "pr_comment_max_log_chars", 4000, "github", minimum=200)
    if raw_max_log_chars > 20000:
        raise LocalCIConfigError(f"github.pr_comment_max_log_chars must be <= 20000, got {raw_max_log_chars}")
    raw_watch_branches = _str_list(gh_tbl.get("watch_branches"), "github.watch_branches")
    validated_watch_branches: list[str] = []
    for br in raw_watch_branches:
        if (
            br.startswith("-")
            or br.startswith("/")
            or br.endswith("/")
            or ".." in br
            or "\x00" in br
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in br)
        ):
            raise LocalCIConfigError(f"Invalid branch name in github.watch_branches: {br!r}")
        if br not in validated_watch_branches:
            validated_watch_branches.append(br)

    github = GitHubReportConfig(
        status_context_prefix=_str_val(gh_tbl, "status_context_prefix", "peanuts-ci", "github"),
        report_on_start=_bool_val(gh_tbl, "report_on_start", True, "github"),
        target_url_template=_opt_str(gh_tbl, "target_url_template", "github"),
        post_pr_comment=_bool_val(gh_tbl, "post_pr_comment", False, "github"),
        pr_comment_marker=raw_marker,
        pr_comment_include_failure_logs=_bool_val(gh_tbl, "pr_comment_include_failure_logs", False, "github"),
        pr_comment_max_log_chars=raw_max_log_chars,
        pr_comment_use_tester=_bool_val(gh_tbl, "pr_comment_use_tester", False, "github"),
        watch_branches=tuple(validated_watch_branches),
    )

    vm_prefix = _str_list(vm_tbl.get("command_prefix"), "vm.command_prefix")
    for tok in vm_prefix:
        low_tok = tok.lower()
        if low_tok == "--command" or low_tok.startswith("--command="):
            raise LocalCIConfigError(
                "vm.command_prefix must not include '--command'; use '--' instead (e.g. ['gcloud', 'compute', 'ssh', 'vm', '--'])"
            )
    if has_ssh_agent_forwarding(vm_prefix):
        raise LocalCIConfigError("vm.command_prefix must not enable SSH agent forwarding (-A / -At / ForwardAgent=yes)")
    vm = VMBackendConfig(
        command_prefix=vm_prefix,
        remote_workdir=_validate_remote_workdir(_str_val(vm_tbl, "remote_workdir", "/tmp/peanuts-ci", "vm")),
        keep_remote_workdir=_bool_val(vm_tbl, "keep_remote_workdir", False, "vm"),
        use_ssh_agent=_bool_val(vm_tbl, "use_ssh_agent", False, "vm"),
    )

    raw_jobs_from_repo = _opt_str(data, "jobs_from_repo", "config")
    if raw_jobs_from_repo is not None:
        if "\x00" in raw_jobs_from_repo or "\r" in raw_jobs_from_repo or "\n" in raw_jobs_from_repo:
            raise LocalCIConfigError("jobs_from_repo must not contain NUL or newline characters")
        jfr_p = Path(raw_jobs_from_repo)
        if jfr_p.is_absolute() or ".." in jfr_p.parts:
            raise LocalCIConfigError(
                f"jobs_from_repo must be a relative path inside the repository, got {raw_jobs_from_repo!r}"
            )

    raw_jobs_ref = _str_val(data, "jobs_ref", "origin/main", "config")
    if (
        raw_jobs_ref.startswith("-")
        or any(ch.isspace() for ch in raw_jobs_ref)
        or "\x00" in raw_jobs_ref
        or ".." in raw_jobs_ref
    ):
        raise LocalCIConfigError(f"Invalid jobs_ref: {raw_jobs_ref!r}")

    job_overrides = _parse_job_overrides(data.get("job_overrides"), vm=vm)

    raw_jobs = data.get("jobs")
    if raw_jobs is None and raw_jobs_from_repo is not None:
        jobs_tuple: tuple[JobSpec, ...] = ()
    else:
        if not isinstance(raw_jobs, list) or not raw_jobs:
            raise LocalCIConfigError("Config must define at least one [[jobs]] entry (or set jobs_from_repo)")
        jobs_tuple = _parse_job_list(raw_jobs, runner=runner, vm=vm, allowed_keys=_JOB_KEYS)
        if job_overrides:
            jobs_tuple = apply_job_overrides(jobs_tuple, job_overrides, runner=runner, vm=vm)
        _validate_dag(jobs_tuple)

    return LocalCIConfig(
        runner=runner,
        security=security,
        github=github,
        vm=vm,
        jobs=jobs_tuple,
        source_path=source_path,
        jobs_from_repo=raw_jobs_from_repo,
        jobs_ref=raw_jobs_ref,
        job_overrides=job_overrides,
    )


def _parse_env_table(raw_env: object, scope: str) -> tuple[tuple[str, str], ...]:
    env_pairs: list[tuple[str, str]] = []
    if raw_env is None:
        return ()
    if not isinstance(raw_env, dict):
        raise LocalCIConfigError(f"{scope}.env must be a table of string key/value pairs")
    for k, v in raw_env.items():
        k_str = str(k)
        if not _ENV_NAME_RE.match(k_str):
            raise LocalCIConfigError(f"{scope}.env has invalid env var name: {k_str!r}")
        if not isinstance(v, str):
            raise LocalCIConfigError(f"{scope}.env.{k_str} must be a string")
        if "\x00" in v or "\r" in v or "\n" in v:
            raise LocalCIConfigError(f"{scope}.env.{k_str} must not contain NUL or newline characters")
        env_pairs.append((k_str, v))
    return tuple(env_pairs)


def _parse_pass_env_list(raw_pass_env: object, scope: str) -> tuple[str, ...]:
    pass_env = _str_list(raw_pass_env, f"{scope}.pass_env")
    for var in pass_env:
        if not _ENV_NAME_RE.match(var):
            raise LocalCIConfigError(f"{scope}.pass_env has invalid env var name: {var!r}")
        if var.upper() in FORBIDDEN_PASS_ENV_NAMES:
            raise LocalCIConfigError(
                f"{scope}.pass_env forbids forwarding sensitive host credential {var!r} into CI runner"
            )
    return pass_env


def _validate_coverage_xml_path(coverage_xml: str | None, scope: str) -> str | None:
    if coverage_xml is None:
        return None
    if "\x00" in coverage_xml or "\r" in coverage_xml or "\n" in coverage_xml:
        raise LocalCIConfigError(f"{scope}.coverage_xml must not contain NUL or newline characters")
    cov_p = Path(coverage_xml)
    if cov_p.is_absolute() or ".." in cov_p.parts:
        raise LocalCIConfigError(
            f"{scope}.coverage_xml must be a relative path inside the repository, got {coverage_xml!r}"
        )
    return coverage_xml


def _parse_job_list(
    raw_jobs: list[object],
    *,
    runner: RunnerDefaults,
    vm: VMBackendConfig,
    allowed_keys: frozenset[str],
) -> tuple[JobSpec, ...]:
    parsed_jobs: list[JobSpec] = []
    seen_names: set[str] = set()
    for idx, raw_job in enumerate(raw_jobs):
        scope = f"jobs[{idx}]"
        if not isinstance(raw_job, dict):
            raise LocalCIConfigError(f"{scope} must be a TOML table")
        jtbl = {str(k): v for k, v in raw_job.items()}
        unknown_j = set(jtbl.keys()) - allowed_keys
        if unknown_j:
            raise LocalCIConfigError(f"{scope} has disallowed/unknown keys: {sorted(unknown_j)}")

        name = _str_val(jtbl, "name", "", scope)
        if not _JOB_NAME_RE.match(name):
            raise LocalCIConfigError(f"{scope}.name {name!r} must match {_JOB_NAME_RE.pattern}")
        if name in seen_names:
            raise LocalCIConfigError(f"Duplicate job name: {name!r}")
        seen_names.add(name)

        job_backend = _parse_backend(str(jtbl["backend"]), f"{scope}.backend") if "backend" in jtbl else runner.backend
        if job_backend == "vm" and not vm.command_prefix:
            raise LocalCIConfigError(f"{scope} uses backend='vm', but [vm].command_prefix is empty")

        raw_cmd = jtbl.get("command")
        if isinstance(raw_cmd, list) and all(isinstance(x, str) for x in raw_cmd) and raw_cmd:
            if "=" in raw_cmd[0]:
                raise LocalCIConfigError(
                    f"{scope}.command[0] ({raw_cmd[0]!r}) must not contain '=' (ambiguous with POSIX env assignments)"
                )
            command = tuple(raw_cmd)
        else:
            raise LocalCIConfigError(f"{scope}.command must be a non-empty array of strings (exec without shell)")

        env_pairs = _parse_env_table(jtbl.get("env"), scope)
        pass_env = _parse_pass_env_list(jtbl.get("pass_env"), scope) if "pass_env" in allowed_keys else ()

        workdir = _opt_str(jtbl, "workdir", scope)
        if workdir is not None and (Path(workdir).is_absolute() or ".." in Path(workdir).parts):
            raise LocalCIConfigError(f"{scope}.workdir must be a relative path inside the repository, got {workdir!r}")

        raw_image = _opt_str(jtbl, "image", scope)
        job_image: str | None = None
        if raw_image is not None:
            job_image = _validate_image(raw_image, f"{scope}.image")
        elif job_backend == "docker":
            job_image = runner.default_image

        raw_gpus = _opt_str(jtbl, "gpus", scope) if "gpus" in allowed_keys else None
        job_gpus = _validate_gpus(raw_gpus, f"{scope}.gpus") if raw_gpus is not None else runner.gpus
        coverage_xml = _validate_coverage_xml_path(_opt_str(jtbl, "coverage_xml", scope), scope)
        junit_xml = _validate_coverage_xml_path(_opt_str(jtbl, "junit_xml", scope), scope)

        parsed_jobs.append(
            JobSpec(
                name=name,
                backend=job_backend,
                command=command,
                image=job_image,
                workdir=workdir,
                network=_validate_network(
                    _str_val(jtbl, "network", runner.network, scope) if "network" in allowed_keys else runner.network,
                    f"{scope}.network",
                ),
                memory=_validate_memory(
                    _str_val(jtbl, "memory", runner.memory, scope) if "memory" in allowed_keys else runner.memory,
                    f"{scope}.memory",
                ),
                cpus=_validate_cpus(
                    str(jtbl.get("cpus", runner.cpus)).strip() if "cpus" in allowed_keys else runner.cpus,
                    f"{scope}.cpus",
                ),
                pids_limit=(
                    _int_val(jtbl, "pids_limit", runner.pids_limit, scope, minimum=16)
                    if "pids_limit" in allowed_keys
                    else runner.pids_limit
                ),
                read_only_root=(
                    _bool_val(jtbl, "read_only_root", runner.read_only_root, scope)
                    if "read_only_root" in allowed_keys
                    else runner.read_only_root
                ),
                timeout_seconds=_int_val(jtbl, "timeout_seconds", runner.timeout_seconds, scope, minimum=1),
                env=env_pairs,
                pass_env=pass_env,
                depends_on=_str_list(jtbl.get("depends_on"), f"{scope}.depends_on"),
                gpus=job_gpus,
                coverage_xml=coverage_xml,
                junit_xml=junit_xml,
                enabled=_bool_val(jtbl, "enabled", True, scope),
            )
        )
    return tuple(parsed_jobs)


def _parse_job_overrides(raw: object, *, vm: VMBackendConfig) -> tuple[JobOverride, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise LocalCIConfigError("[job_overrides] must be a TOML table mapping glob patterns to override tables")
    overrides: list[JobOverride] = []
    for raw_pat, raw_tbl in raw.items():
        pat = str(raw_pat).strip()
        if not pat:
            raise LocalCIConfigError("[job_overrides] pattern must be non-empty")
        scope = f"job_overrides[{pat!r}]"
        if not isinstance(raw_tbl, dict):
            raise LocalCIConfigError(f"{scope} must be a TOML table")
        tbl = {str(k): v for k, v in raw_tbl.items()}
        unknown = set(tbl.keys()) - _JOB_OVERRIDE_KEYS
        if unknown:
            raise LocalCIConfigError(f"{scope} has unknown keys: {sorted(unknown)}")

        ov_backend: BackendName | None = (
            _parse_backend(str(tbl["backend"]), f"{scope}.backend") if "backend" in tbl else None
        )
        if ov_backend == "vm" and not vm.command_prefix:
            raise LocalCIConfigError(f"{scope} sets backend='vm', but [vm].command_prefix is empty")

        ov_image = _validate_image(_str_val(tbl, "image", "", scope), f"{scope}.image") if "image" in tbl else None
        ov_network = (
            _validate_network(_str_val(tbl, "network", "", scope), f"{scope}.network") if "network" in tbl else None
        )
        ov_memory = _validate_memory(_str_val(tbl, "memory", "", scope), f"{scope}.memory") if "memory" in tbl else None
        ov_cpus = _validate_cpus(str(tbl["cpus"]).strip(), f"{scope}.cpus") if "cpus" in tbl else None
        ov_pids = _int_val(tbl, "pids_limit", 256, scope, minimum=16) if "pids_limit" in tbl else None
        ov_ro = _bool_val(tbl, "read_only_root", True, scope) if "read_only_root" in tbl else None
        ov_timeout = _int_val(tbl, "timeout_seconds", 600, scope, minimum=1) if "timeout_seconds" in tbl else None
        ov_env = _parse_env_table(tbl.get("env"), scope) if "env" in tbl else ()
        ov_pass_env = _parse_pass_env_list(tbl.get("pass_env"), scope) if "pass_env" in tbl else None
        ov_gpus = _validate_gpus(_opt_str(tbl, "gpus", scope), f"{scope}.gpus") if "gpus" in tbl else None
        ov_cov = (
            _validate_coverage_xml_path(_opt_str(tbl, "coverage_xml", scope), scope) if "coverage_xml" in tbl else None
        )
        ov_junit = _validate_coverage_xml_path(_opt_str(tbl, "junit_xml", scope), scope) if "junit_xml" in tbl else None
        ov_enabled = _bool_val(tbl, "enabled", True, scope) if "enabled" in tbl else None

        overrides.append(
            JobOverride(
                pattern=pat,
                backend=ov_backend,
                image=ov_image,
                network=ov_network,
                memory=ov_memory,
                cpus=ov_cpus,
                pids_limit=ov_pids,
                read_only_root=ov_ro,
                timeout_seconds=ov_timeout,
                env=ov_env,
                pass_env=ov_pass_env,
                gpus=ov_gpus,
                coverage_xml=ov_cov,
                junit_xml=ov_junit,
                enabled=ov_enabled,
            )
        )
    return tuple(overrides)


def apply_job_overrides(
    jobs: tuple[JobSpec, ...],
    overrides: tuple[JobOverride, ...],
    *,
    runner: RunnerDefaults,
    vm: VMBackendConfig,
) -> tuple[JobSpec, ...]:
    """Apply host-side `[job_overrides.<pattern>]` overrides onto parsed jobs."""
    if not overrides:
        return jobs
    out: list[JobSpec] = []
    for job in jobs:
        cur = job
        for ov in overrides:
            if not fnmatch.fnmatchcase(cur.name, ov.pattern):
                continue
            merged_env = dict(cur.env)
            for k, v in ov.env:
                merged_env[k] = v
            next_backend = ov.backend if ov.backend is not None else cur.backend
            if next_backend == "vm" and not vm.command_prefix:
                raise LocalCIConfigError(
                    f"Job {cur.name!r} overridden to backend='vm', but [vm].command_prefix is empty"
                )
            next_image = ov.image if ov.image is not None else cur.image
            if next_backend == "docker" and next_image is None:
                next_image = runner.default_image
            cur = replace(
                cur,
                backend=next_backend,
                image=next_image,
                network=ov.network if ov.network is not None else cur.network,
                memory=ov.memory if ov.memory is not None else cur.memory,
                cpus=ov.cpus if ov.cpus is not None else cur.cpus,
                pids_limit=ov.pids_limit if ov.pids_limit is not None else cur.pids_limit,
                read_only_root=ov.read_only_root if ov.read_only_root is not None else cur.read_only_root,
                timeout_seconds=ov.timeout_seconds if ov.timeout_seconds is not None else cur.timeout_seconds,
                env=tuple(merged_env.items()),
                pass_env=ov.pass_env if ov.pass_env is not None else cur.pass_env,
                gpus=ov.gpus if ov.gpus is not None else cur.gpus,
                coverage_xml=ov.coverage_xml if ov.coverage_xml is not None else cur.coverage_xml,
                junit_xml=ov.junit_xml if ov.junit_xml is not None else cur.junit_xml,
                enabled=ov.enabled if ov.enabled is not None else cur.enabled,
            )
        out.append(cur)
    return tuple(out)


def parse_repo_jobs_dict(
    data: dict[str, object],
    *,
    runner: RunnerDefaults,
    vm: VMBackendConfig,
) -> tuple[JobSpec, ...]:
    """Parse a public repo-side `.github/peanuts-ci.toml` (restricted strictly to non-privileged `[[jobs]]`)."""
    unknown_top = set(data.keys()) - _REPO_JOBS_TOP_KEYS
    if unknown_top:
        raise LocalCIConfigError(
            f"Repo jobs file may only define [[jobs]] (disallowed top-level sections: {sorted(unknown_top)}). "
            "Keep [security], [runner], [github], and [vm] in the private host config."
        )
    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        raise LocalCIConfigError("Repo jobs file must define at least one [[jobs]] entry")
    return _parse_job_list(raw_jobs, runner=runner, vm=vm, allowed_keys=_REPO_JOB_KEYS)


def resolve_repo_jobs(
    cfg: LocalCIConfig,
    *,
    repo_root: Path,
    use_working_tree: bool = False,
) -> LocalCIConfig:
    """Resolve `jobs_from_repo` from trusted `jobs_ref` (e.g. `origin/main`) and apply host `[job_overrides]`."""
    if cfg.jobs_from_repo is None:
        return cfg

    rel_posix = Path(cfg.jobs_from_repo).as_posix()
    while rel_posix.startswith("./"):
        rel_posix = rel_posix[2:]
    resolved_root = repo_root.expanduser().resolve()

    if use_working_tree:
        cur = resolved_root
        for part in Path(rel_posix).parts:
            cur = cur / part
            if cur.is_symlink():
                raise LocalCIConfigError(f"Refusing symlink in jobs_from_repo path: {cfg.jobs_from_repo!r}")
        if not is_path_inside(cur, resolved_root) or not cur.is_file():
            raise LocalCIConfigError(f"jobs_from_repo file not found in working tree: {cur}")
        try:
            raw_text = cur.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LocalCIConfigError(f"Failed to read {cur}: {exc}") from exc
    else:
        env = os.environ.copy()
        raw_path = env.get("PATH")
        if raw_path:
            clean = [seg for seg in raw_path.split(os.pathsep) if seg and os.path.isabs(seg)]
            env["PATH"] = os.pathsep.join(clean) if clean else "/usr/local/bin:/usr/bin:/bin"
        env["LC_ALL"] = "C"
        env["GIT_TERMINAL_PROMPT"] = "0"
        spec = f"{cfg.jobs_ref}:{rel_posix}"
        try:
            proc = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "show", spec],
                cwd=resolved_root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise LocalCIConfigError(f"Failed to load {spec!r} via git show: {exc}") from exc
        if proc.returncode != 0:
            raise LocalCIConfigError(
                f"Could not read jobs_from_repo {spec!r} from {resolved_root}: {proc.stderr.strip()}"
            )
        raw_text = proc.stdout

    try:
        raw_dict = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise LocalCIConfigError(f"Failed to parse repo jobs file {cfg.jobs_from_repo!r}: {exc}") from exc

    repo_jobs = parse_repo_jobs_dict(raw_dict, runner=cfg.runner, vm=cfg.vm)
    merged_jobs = apply_job_overrides(repo_jobs, cfg.job_overrides, runner=cfg.runner, vm=cfg.vm)
    _validate_dag(merged_jobs)
    return replace(cfg, jobs=merged_jobs)


def load_config(path: Path) -> LocalCIConfig:
    """Load and validate a `.peanuts-ci.toml` file from disk."""
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise LocalCIConfigError(f"CI config file not found: {resolved}")
    try:
        raw = tomllib.loads(resolved.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise LocalCIConfigError(f"Failed to parse {resolved}: {exc}") from exc
    return parse_config_dict(raw, base_dir=resolved.parent, source_path=resolved)


def resolve_config_path(explicit: str | None, *, repo_root: Path) -> Path:
    """Resolve config path from CLI arg > PEANUTS_LOCAL_CI_CONFIG > `<repo>/.peanuts-ci.toml`."""
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_absolute() and not candidate.exists():
            in_repo = repo_root / candidate
            if in_repo.exists():
                return in_repo
        return candidate
    env_cfg = os.environ.get("PEANUTS_LOCAL_CI_CONFIG")
    if env_cfg and env_cfg.strip():
        return Path(env_cfg.strip()).expanduser()
    return repo_root / DEFAULT_CONFIG_FILENAME


def is_path_inside(child: Path, parent: Path) -> bool:
    """Return True if `child` resolves inside `parent` (or equals `parent`)."""
    try:
        child.expanduser().resolve().relative_to(parent.expanduser().resolve())
        return True
    except ValueError:
        return False


def render_starter_toml(repo_root: Path, *, allowed_user: str = "YOUR_GITHUB_LOGIN") -> str:
    """Generate a hardened starter `.peanuts-ci.toml` (Docker + VM only; properly TOML-escaped)."""
    del repo_root
    safe_user = json.dumps(allowed_user.strip() or "YOUR_GITHUB_LOGIN")
    return f'''# Peanuts Local / Self-Hosted CI configuration (isolated Docker / VM only)
# Run locally:  peanuts-skill-local-ci run
# Dry run:      peanuts-skill-local-ci run --dry-run
# Bot wiring:   peanuts-skill-local-ci guide

[runner]
backend = "docker"                  # Only isolated backends allowed: "docker" (recommended) | "vm"
default_image = "ghcr.io/astral-sh/uv:python3.12-bookworm-slim"
network = "none"                    # Default offline; override per job (e.g. "bridge") when fetching deps
memory = "4g"
cpus = "2"
pids_limit = 256
read_only_root = true
run_as_non_root = true
timeout_seconds = 600
log_dir = "{DEFAULT_LOG_DIR}"

[security]
# Required for --from-github-event (fail-closed if empty; store config OUTSIDE the repo for webhook CI):
allowed_authors = [{safe_user}]
allowed_senders = [{safe_user}]
allowed_author_associations = ["OWNER"]
ignore_forks = true                 # Always reject unapproved fork PRs
checkout_mode = "snapshot"          # "snapshot" strips .git/ and host credentials before mounting
# Optional maintainer ChatOps / label approval (`ok-to-test` on third-party or fork PRs):
# approval_labels = ["ok-to-test"]
# allow_approved_forks = true

[github]
status_context_prefix = "peanuts-ci"
report_on_start = true

[vm]
# Used only when backend = "vm" (e.g., Lima VM with `mounts: []`, or dedicated GCP VM via SSH)
# command_prefix = ["limactl", "shell", "peanuts-ci", "--"]
# command_prefix = ["gcloud", "compute", "ssh", "peanuts-ci-vm", "--zone", "asia-northeast1-a", "--"]
command_prefix = []
remote_workdir = "/tmp/peanuts-ci"

[[jobs]]
name = "lint"
command = ["uv", "run", "ruff", "check", "src", "tests"]
# network = "bridge"                # Uncomment only if this job must fetch packages at runtime
timeout_seconds = 180

[[jobs]]
name = "test"
command = ["uv", "run", "pytest"]
# network = "bridge"                # Uncomment only if this job must fetch packages at runtime
depends_on = ["lint"]
timeout_seconds = 600
'''
