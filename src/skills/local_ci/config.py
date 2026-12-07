"""TOML configuration loader and validator for `skills.local_ci` (Docker + VM only, stdlib only)."""

from __future__ import annotations

import json
import math
import os
import re
import tomllib
from dataclasses import dataclass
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


_TOP_KEYS = frozenset({"runner", "security", "github", "vm", "jobs"})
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
    enabled: bool = True


@dataclass(frozen=True)
class LocalCIConfig:
    """Validated top-level `.peanuts-ci.toml` configuration."""

    runner: RunnerDefaults
    security: SecurityPolicy
    github: GitHubReportConfig
    vm: VMBackendConfig
    jobs: tuple[JobSpec, ...]
    source_path: Path | None = None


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
    github = GitHubReportConfig(
        status_context_prefix=_str_val(gh_tbl, "status_context_prefix", "peanuts-ci", "github"),
        report_on_start=_bool_val(gh_tbl, "report_on_start", True, "github"),
        target_url_template=_opt_str(gh_tbl, "target_url_template", "github"),
        post_pr_comment=_bool_val(gh_tbl, "post_pr_comment", False, "github"),
        pr_comment_marker=raw_marker,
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

    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        raise LocalCIConfigError("Config must define at least one [[jobs]] entry")

    parsed_jobs: list[JobSpec] = []
    seen_names: set[str] = set()
    for idx, raw_job in enumerate(raw_jobs):
        scope = f"jobs[{idx}]"
        if not isinstance(raw_job, dict):
            raise LocalCIConfigError(f"{scope} must be a TOML table")
        jtbl = {str(k): v for k, v in raw_job.items()}
        unknown_j = set(jtbl.keys()) - _JOB_KEYS
        if unknown_j:
            raise LocalCIConfigError(f"{scope} has unknown keys: {sorted(unknown_j)}")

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

        raw_env = jtbl.get("env")
        env_pairs: list[tuple[str, str]] = []
        if raw_env is not None:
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

        pass_env = _str_list(jtbl.get("pass_env"), f"{scope}.pass_env")
        for var in pass_env:
            if not _ENV_NAME_RE.match(var):
                raise LocalCIConfigError(f"{scope}.pass_env has invalid env var name: {var!r}")
            if var.upper() in FORBIDDEN_PASS_ENV_NAMES:
                raise LocalCIConfigError(
                    f"{scope}.pass_env forbids forwarding sensitive host credential {var!r} into CI runner"
                )

        workdir = _opt_str(jtbl, "workdir", scope)
        if workdir is not None and (Path(workdir).is_absolute() or ".." in Path(workdir).parts):
            raise LocalCIConfigError(f"{scope}.workdir must be a relative path inside the repository, got {workdir!r}")

        raw_image = _opt_str(jtbl, "image", scope)
        job_image: str | None = None
        if raw_image is not None:
            job_image = _validate_image(raw_image, f"{scope}.image")
        elif job_backend == "docker":
            job_image = runner.default_image

        raw_gpus = _opt_str(jtbl, "gpus", scope)
        job_gpus = _validate_gpus(raw_gpus, f"{scope}.gpus") if raw_gpus is not None else runner.gpus

        coverage_xml = _opt_str(jtbl, "coverage_xml", scope)
        if coverage_xml is not None:
            if "\x00" in coverage_xml or "\r" in coverage_xml or "\n" in coverage_xml:
                raise LocalCIConfigError(f"{scope}.coverage_xml must not contain NUL or newline characters")
            cov_p = Path(coverage_xml)
            if cov_p.is_absolute() or ".." in cov_p.parts:
                raise LocalCIConfigError(
                    f"{scope}.coverage_xml must be a relative path inside the repository, got {coverage_xml!r}"
                )

        parsed_jobs.append(
            JobSpec(
                name=name,
                backend=job_backend,
                command=command,
                image=job_image,
                workdir=workdir,
                network=_validate_network(
                    _str_val(jtbl, "network", runner.network, scope),
                    f"{scope}.network",
                ),
                memory=_validate_memory(_str_val(jtbl, "memory", runner.memory, scope), f"{scope}.memory"),
                cpus=_validate_cpus(str(jtbl.get("cpus", runner.cpus)).strip(), f"{scope}.cpus"),
                pids_limit=_int_val(jtbl, "pids_limit", runner.pids_limit, scope, minimum=16),
                read_only_root=_bool_val(jtbl, "read_only_root", runner.read_only_root, scope),
                timeout_seconds=_int_val(jtbl, "timeout_seconds", runner.timeout_seconds, scope, minimum=1),
                env=tuple(env_pairs),
                pass_env=pass_env,
                depends_on=_str_list(jtbl.get("depends_on"), f"{scope}.depends_on"),
                gpus=job_gpus,
                coverage_xml=coverage_xml,
                enabled=_bool_val(jtbl, "enabled", True, scope),
            )
        )

    jobs_tuple = tuple(parsed_jobs)
    _validate_dag(jobs_tuple)

    return LocalCIConfig(
        runner=runner,
        security=security,
        github=github,
        vm=vm,
        jobs=jobs_tuple,
        source_path=source_path,
    )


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
