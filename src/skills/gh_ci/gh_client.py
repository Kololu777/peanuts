"""GitHub (`gh` CLI) and optional Buildkite REST API client for PR CI inspection (stdlib only)."""

from __future__ import annotations

import fnmatch
import http.client
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, TypeVar

from skills.gh_ci.models import (
    Annotation,
    CheckItem,
    CIProvider,
    CIReport,
    PRListEntry,
    PRSummary,
    StepStatus,
    classify_check_bucket,
    compute_counts,
    compute_overall_status,
    strip_ansi,
)

_F = TypeVar("_F", bound=Callable[..., object])
if TYPE_CHECKING:
    from typing import override
else:
    try:
        from typing import override
    except ImportError:  # Python 3.11 compatibility (PEP 698 added in 3.12)

        def override(func: _F, /) -> _F:  # noqa: UP047
            return func


DEFAULT_GH_TIMEOUT_SECONDS = 30.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_GH_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_LOG_LINE_CHARS = 4000

_GH_ACTIONS_URL_RE = re.compile(
    r"^https?://([^/]+)/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/actions/runs/(\d{1,18})(?:/jobs?/(\d{1,18}))?(?:/|$|\?|#)",
    re.IGNORECASE,
)
_GH_PR_URL_RE = re.compile(
    r"^https?://([^/]+)/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/(\d{1,18})(?:/|$|\?|#)",
    re.IGNORECASE,
)
_BUILDKITE_URL_RE = re.compile(
    r"^https://buildkite\.com/([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)/builds/(\d{1,18})(?:#([A-Za-z0-9-]+))?$",
    re.IGNORECASE,
)
_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:error|fail(?:ed|ure)?|exception|traceback|assertionerror|panic|fatal|##\[error\])",
    re.IGNORECASE,
)


def _is_valid_repo_slug(slug: str) -> bool:
    if not _REPO_SLUG_RE.match(slug):
        return False
    owner, repo = slug.split("/", 1)
    return owner not in (".", "..") and repo not in (".", "..")


def _extract_owner_repo(repo_arg: str) -> str:
    """Strip optional URL or `HOST/` prefix from `HOST/OWNER/REPO` so REST paths & repo comparisons work."""
    cleaned = repo_arg.strip()
    if "://" in cleaned:
        try:
            parsed = urllib.parse.urlsplit(cleaned)
            url_parts = [p for p in parsed.path.strip("/").split("/") if p]
            if len(url_parts) >= 2:
                return f"{url_parts[0]}/{url_parts[1].removesuffix('.git')}"
        except ValueError:
            return ""
    parts = [p for p in cleaned.strip("/").split("/") if p]
    if len(parts) == 3:
        return f"{parts[1]}/{parts[2].removesuffix('.git')}"
    if len(parts) == 2:
        return f"{parts[0]}/{parts[1].removesuffix('.git')}"
    return cleaned


class GHCIError(RuntimeError):
    """Raised when `gh` CLI or CI inspection fails."""


@dataclass(frozen=True)
class CommandResult:
    """Output of a subprocess invocation."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], Path | None, float], CommandResult]
HttpFetcher = Callable[[str, dict[str, str], float], tuple[int, str]]


@dataclass(frozen=True)
class GitHubActionsRef:
    """Parsed owner/repo, run_id, and optional job_id from a GitHub Actions URL."""

    repository: str
    run_id: int
    job_id: int | None = None


@dataclass(frozen=True)
class BuildkiteRef:
    """Parsed org, pipeline, build_number, and optional job_id from a Buildkite URL."""

    organization: str
    pipeline: str
    build_number: int
    job_id: str | None = None


def _drain_pipe_bounded(stream: IO[bytes] | None, max_bytes: int, dest: list[bytes]) -> None:
    if stream is None:
        return
    half = max(1, max_bytes // 2)
    head = bytearray()
    tail = bytearray()
    dropped = 0
    try:
        while True:
            chunk = stream.read(16_384)
            if not chunk:
                break
            if len(head) < half:
                need = half - len(head)
                head.extend(chunk[:need])
                chunk = chunk[need:]
            if chunk:
                if len(chunk) >= half:
                    dropped += len(tail) + (len(chunk) - half)
                    tail = bytearray(chunk[-half:])
                else:
                    tail.extend(chunk)
                    overflow = len(tail) - half
                    if overflow > 0:
                        dropped += overflow
                        del tail[:overflow]
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass
    if dropped > 0:
        dest.append(bytes(head) + f"\n... ({dropped} bytes truncated) ...\n".encode("ascii") + bytes(tail))
    else:
        dest.append(bytes(head) + bytes(tail))


def default_command_runner(
    cmd: Sequence[str],
    cwd: Path | None = None,
    timeout: float = DEFAULT_GH_TIMEOUT_SECONDS,
) -> CommandResult:
    """Execute a command directly without a shell, capping memory buffered from stdout/stderr."""
    if cwd is not None and not cwd.is_dir():
        raise GHCIError(f"Working directory not found: {cwd}")
    env = os.environ.copy()
    raw_path = env.get("PATH")
    if raw_path:
        clean = [seg for seg in raw_path.split(os.pathsep) if seg and os.path.isabs(seg)]
        env["PATH"] = os.pathsep.join(clean) if clean else "/usr/local/bin:/usr/bin:/bin"
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GHCIError(f"Command not found: {cmd[0]!r}. Please install GitHub CLI (`gh`) and authenticate.") from exc
    except OSError as exc:
        raise GHCIError(f"Failed to execute {' '.join(cmd)}: {exc}") from exc

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    t_out = threading.Thread(
        target=_drain_pipe_bounded, args=(proc.stdout, MAX_GH_OUTPUT_BYTES, out_chunks), daemon=True
    )
    t_err = threading.Thread(target=_drain_pipe_bounded, args=(proc.stderr, 1 * 1024 * 1024, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise GHCIError(f"Command timed out after {timeout:.0f}s: {' '.join(cmd)}") from exc
    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    if t_out.is_alive() or t_err.is_alive():
        proc.kill()
        raise GHCIError(f"Command output stream did not close cleanly: {' '.join(cmd)}")
    stdout_text = (out_chunks[0] if out_chunks else b"").decode("utf-8", errors="replace")
    stderr_text = (err_chunks[0] if err_chunks else b"").decode("utf-8", errors="replace")
    return CommandResult(returncode=proc.returncode, stdout=stdout_text, stderr=stderr_text)


class _SameOriginHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disallow cross-origin redirects or HTTPS downgrades so Bearer tokens cannot leak."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        orig = urllib.parse.urlsplit(req.full_url)
        dest = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        if dest.scheme.lower() != "https" or dest.netloc.lower() != orig.netloc.lower():
            raise urllib.error.URLError(f"Refusing cross-origin or non-HTTPS redirect to {dest.scheme}://{dest.netloc}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_http_fetcher(
    url: str,
    headers: dict[str, str],
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> tuple[int, str]:
    """Perform an HTTPS GET request using urllib (stdlib only) with size & redirect guards."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise GHCIError(f"Refusing non-HTTPS URL: {url!r}")
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_SameOriginHttpsRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw_body: bytes = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw_body) > MAX_HTTP_RESPONSE_BYTES:
                raw_body = raw_body[:MAX_HTTP_RESPONSE_BYTES]
            body = raw_body.decode("utf-8", errors="replace")
            return status, body
    except urllib.error.HTTPError as exc:
        err_bytes: bytes = exc.read(MAX_HTTP_RESPONSE_BYTES) if exc.fp is not None else b""
        body = err_bytes.decode("utf-8", errors="replace")
        return int(exc.code), body
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        raise GHCIError(f"HTTP request failed for {url}: {exc}") from exc


def parse_host_from_pr_url(url: str | None) -> str:
    """Extract lowercase host from a GitHub Pull Request URL."""
    if not url:
        return "github.com"
    m = _GH_PR_URL_RE.match(url.strip())
    return str(m.group(1)).lower() if m else "github.com"


def parse_github_actions_url(url: str | None, *, allowed_host: str = "github.com") -> GitHubActionsRef | None:
    """Extract repository, run_id, and optional job_id from a GitHub Actions details URL."""
    if not url:
        return None
    m = _GH_ACTIONS_URL_RE.match(url.strip())
    if not m:
        return None
    host = m.group(1).lower()
    if allowed_host and host != allowed_host.lower():
        return None
    repo = m.group(2)
    run_id = int(m.group(3))
    job_id = int(m.group(4)) if m.group(4) else None
    return GitHubActionsRef(repository=repo, run_id=run_id, job_id=job_id)


def parse_buildkite_url(url: str | None) -> BuildkiteRef | None:
    """Extract org, pipeline, build_number, and optional job UUID from a Buildkite URL."""
    if not url:
        return None
    m = _BUILDKITE_URL_RE.match(url.strip())
    if not m:
        return None
    org, pipe = m.group(1), m.group(2)
    if org in (".", "..") or pipe in (".", ".."):
        return None
    return BuildkiteRef(
        organization=org,
        pipeline=pipe,
        build_number=int(m.group(3)),
        job_id=m.group(4) or None,
    )


def parse_repo_from_pr_url(url: str | None) -> str:
    """Extract `owner/repo` from a GitHub Pull Request URL."""
    if not url:
        return ""
    m = _GH_PR_URL_RE.match(url.strip())
    return str(m.group(2)) if m else ""


def parse_iso_duration(started_at: str | None, completed_at: str | None) -> float | None:
    """Compute elapsed seconds between two ISO-8601 timestamps."""
    if not started_at or not completed_at:
        return None
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        delta = (end - start).total_seconds()
    except (ValueError, TypeError):
        return None
    return round(delta, 2) if delta >= 0 else None


def _render_selected_lines(lines: list[str], ordered: list[int]) -> list[str]:
    out: list[str] = []
    prev: int | None = None
    if ordered[0] > 0:
        out.append(f"... ({ordered[0]} earlier line(s) omitted) ...")
    for cur in ordered:
        if prev is not None and cur > prev + 1:
            out.append(f"... ({cur - prev - 1} line(s) omitted) ...")
        out.append(lines[cur])
        prev = cur
    return out


def trim_log_excerpt(raw_log: str, *, max_lines: int = 80) -> str:
    """Compact raw CI logs to the most diagnostic lines strictly within `max_lines`.

    Preserves lines around matched error/failure markers plus the tail of the log so agents
    and humans see the real failure without blowing up context windows. Omission counts always
    match the exact number of omitted lines (no silent line drops).
    """
    cleaned = strip_ansi(raw_log).strip("\n")
    if not cleaned:
        return ""
    effective_max = max(1, max_lines)
    lines = [
        (ln[:MAX_LOG_LINE_CHARS] + "... (line truncated)") if len(ln) > MAX_LOG_LINE_CHARS else ln
        for ln in cleaned.splitlines()
    ]
    if len(lines) <= effective_max:
        return "\n".join(lines)
    if effective_max == 1:
        return lines[-1]

    # Identify error lines and keep a window around the last several matches + tail.
    error_indices = [idx for idx, line in enumerate(lines) if _ERROR_LINE_RE.search(line)]
    selected: set[int] = set()

    tail_count = min(effective_max, max(1, effective_max // 2))
    for idx in range(max(0, len(lines) - tail_count), len(lines)):
        selected.add(idx)

    # Add windows around error lines (prioritizing later errors, which are usually the actual failure).
    for err_idx in reversed(error_indices):
        if len(selected) >= effective_max:
            break
        start = max(0, err_idx - 2)
        end = min(len(lines), err_idx + 4)
        for idx in range(start, end):
            if len(selected) >= effective_max:
                break
            selected.add(idx)

    # If still under budget (e.g., no keyword hits), fill from the tail backwards.
    idx = len(lines) - 1
    while len(selected) < effective_max and idx >= 0:
        selected.add(idx)
        idx -= 1

    ordered = sorted(selected)
    out = _render_selected_lines(lines, ordered)
    # Trim earliest indices until rendered output (including omission markers) fits `effective_max` exactly.
    while len(out) > effective_max and len(ordered) > 1:
        ordered.pop(0)
        out = _render_selected_lines(lines, ordered)
    return "\n".join(out)


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, list):
        return list(value)
    return []


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _run_gh_json(
    args: Sequence[str],
    *,
    cwd: Path | None,
    runner: CommandRunner,
    timeout: float = DEFAULT_GH_TIMEOUT_SECONDS,
) -> object:
    cmd = ["gh", *args]
    res = runner(cmd, cwd, timeout)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise GHCIError(f"`{' '.join(cmd)}` failed (exit {res.returncode}): {detail}")
    try:
        return json.loads(res.stdout or "null")
    except json.JSONDecodeError as exc:
        raise GHCIError(f"Failed to parse JSON from `{' '.join(cmd)}`: {exc}") from exc


def _validate_repo_arg(repo: str | None) -> str | None:
    if repo is None:
        return None
    cleaned = repo.strip()
    if not cleaned:
        return None
    if cleaned.startswith("-"):
        raise GHCIError(f"Invalid repository value: {repo!r}")
    return cleaned


def _detect_provider(
    kind: str,
    url: str | None,
    name: str,
    workflow_name: str | None,
    *,
    allowed_gh_host: str = "github.com",
) -> CIProvider:
    if parse_github_actions_url(url, allowed_host=allowed_gh_host) is not None:
        return "github_actions"
    if parse_buildkite_url(url) is not None or name.lower().startswith("buildkite/"):
        return "buildkite"
    if kind == "check_run" and workflow_name:
        return "github_actions"
    return "external"


def _parse_rollup_item(
    raw: dict[str, object],
    *,
    allowed_gh_host: str = "github.com",
) -> CheckItem | None:
    typename = _as_str(raw.get("__typename"))
    # Handle CheckRun (explicit __typename or presence of conclusion/detailsUrl)
    if typename == "CheckRun" or ("detailsUrl" in raw and "context" not in raw):
        name = _as_str(raw.get("name")) or "unnamed-check"
        workflow_name = _as_str(raw.get("workflowName")) or None
        status = _as_str(raw.get("status")).lower() or "queued"
        conclusion = _as_str(raw.get("conclusion")).lower() or None
        url = _as_str(raw.get("detailsUrl")) or None
        started_at = _as_str(raw.get("startedAt")) or None
        completed_at = _as_str(raw.get("completedAt")) or None
        gh_ref = parse_github_actions_url(url, allowed_host=allowed_gh_host)
        provider = _detect_provider("check_run", url, name, workflow_name, allowed_gh_host=allowed_gh_host)
        return CheckItem(
            name=name,
            kind="check_run",
            provider=provider,
            workflow_name=workflow_name,
            status=status,
            conclusion=conclusion,
            bucket=classify_check_bucket(status, conclusion),
            url=url,
            run_id=gh_ref.run_id if gh_ref else None,
            job_id=gh_ref.job_id if gh_ref else None,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=parse_iso_duration(started_at, completed_at),
        )

    # Handle StatusContext (Commit Status API — Buildkite, CircleCI, etc.)
    if typename == "StatusContext" or "context" in raw:
        context = _as_str(raw.get("context")) or "unnamed-status"
        state = _as_str(raw.get("state")).lower() or "pending"
        url = _as_str(raw.get("targetUrl")) or None
        description = _as_str(raw.get("description")) or None
        status = "in_progress" if state in ("pending", "expected") else "completed"
        conclusion = None if state in ("pending", "expected") else state
        provider = _detect_provider("status_context", url, context, None, allowed_gh_host=allowed_gh_host)
        return CheckItem(
            name=context,
            kind="status_context",
            provider=provider,
            status=status,
            conclusion=conclusion,
            bucket=classify_check_bucket(status, conclusion),
            url=url,
            started_at=_as_str(raw.get("startedAt")) or None,
            description=description,
        )

    return None


def _parse_rollup(raw_rollup: object, *, allowed_gh_host: str = "github.com") -> tuple[CheckItem, ...]:
    items: list[CheckItem] = []
    for entry in _as_list(raw_rollup):
        parsed = _parse_rollup_item(_as_dict(entry), allowed_gh_host=allowed_gh_host)
        if parsed is not None:
            items.append(parsed)
    # Sort failing first, then cancel, pending, pass, skipping (stable by name).
    order = {"fail": 0, "cancel": 1, "pending": 2, "pass": 3, "skipping": 4}
    items.sort(key=lambda c: (order.get(c.bucket, 9), c.workflow_name or "", c.name.lower()))
    return tuple(items)


def _fetch_workflow_run_details(
    run_id: int,
    *,
    repo: str | None,
    allowed_gh_host: str = "github.com",
    cwd: Path | None,
    runner: CommandRunner,
) -> tuple[str | None, str | None, dict[int, tuple[StepStatus, ...]], dict[str, tuple[StepStatus, ...]]]:
    """Fetch workflow file path, headSha (`None` if omitted by mock, `""` if missing), and per-job steps."""
    args = ["run", "view", str(run_id), "--json", "workflowName,headSha,jobs"]
    if repo:
        args.extend(["--repo", repo])
    data = _as_dict(_run_gh_json(args, cwd=cwd, runner=runner))
    run_head_sha: str | None = _as_str(data.get("headSha")).strip().lower() if "headSha" in data else None

    # Fetch workflow path via REST API (lightweight single call; falls back gracefully).
    workflow_path: str | None = None
    owner_repo = _extract_owner_repo(repo) if repo else ""
    if owner_repo and _is_valid_repo_slug(owner_repo):
        api_cmd = ["gh", "api", f"repos/{owner_repo}/actions/runs/{run_id}", "--jq", ".path"]
        if allowed_gh_host and allowed_gh_host.lower() != "github.com":
            api_cmd.extend(["--hostname", allowed_gh_host])
        try:
            api_res = runner(api_cmd, cwd, 15.0)
            if api_res.returncode == 0 and api_res.stdout.strip():
                raw_path = api_res.stdout.strip().strip('"')
                if raw_path and raw_path != "null":
                    workflow_path = raw_path
        except GHCIError:
            workflow_path = None

    by_job_id: dict[int, tuple[StepStatus, ...]] = {}
    by_job_name: dict[str, tuple[StepStatus, ...]] = {}
    for raw_job in _as_list(data.get("jobs")):
        job = _as_dict(raw_job)
        job_id = _as_int(job.get("databaseId"))
        job_name = _as_str(job.get("name"))
        steps: list[StepStatus] = []
        for raw_step in _as_list(job.get("steps")):
            step = _as_dict(raw_step)
            s_start = _as_str(step.get("startedAt")) or None
            s_end = _as_str(step.get("completedAt")) or None
            steps.append(
                StepStatus(
                    name=_as_str(step.get("name")) or "unnamed-step",
                    number=_as_int(step.get("number")),
                    status=_as_str(step.get("status")).lower() or "queued",
                    conclusion=_as_str(step.get("conclusion")).lower() or None,
                    started_at=s_start,
                    completed_at=s_end,
                    duration_seconds=parse_iso_duration(s_start, s_end),
                )
            )
        step_tuple = tuple(steps)
        if job_id is not None:
            by_job_id[job_id] = step_tuple
        if job_name:
            by_job_name[job_name] = step_tuple

    return workflow_path, run_head_sha, by_job_id, by_job_name


def _decode_json_array_pages(raw_stdout: str) -> list[object]:
    """Decode single JSON array, `--paginate --slurp` 2D array, or concatenated `--paginate` arrays (F-14)."""
    decoder = json.JSONDecoder()
    pos = 0
    length = len(raw_stdout)
    items: list[object] = []
    while pos < length:
        while pos < length and raw_stdout[pos].isspace():
            pos += 1
        if pos >= length:
            break
        val, next_pos = decoder.raw_decode(raw_stdout, pos)
        pos = next_pos
        if not isinstance(val, list):
            raise json.JSONDecodeError("Expected JSON array", raw_stdout, pos)
        for elem in val:
            if isinstance(elem, list):
                items.extend(elem)
            else:
                items.append(elem)
    return items


def _fetch_check_run_annotations(
    repo: str,
    job_id: int,
    *,
    allowed_gh_host: str = "github.com",
    cwd: Path | None,
    runner: CommandRunner,
) -> tuple[Annotation, ...]:
    """Fetch Check Run annotations via `gh api --paginate --slurp` (including GHES `--hostname` support)."""
    cmd = ["gh", "api", f"repos/{repo}/check-runs/{job_id}/annotations", "--paginate", "--slurp"]
    if allowed_gh_host and allowed_gh_host.lower() != "github.com":
        cmd.extend(["--hostname", allowed_gh_host])
    res = runner(cmd, cwd, 15.0)
    if res.returncode != 0:
        raise GHCIError(f"`gh api` annotations failed (exit {res.returncode}): {res.stderr.strip()}")
    if not res.stdout.strip():
        return ()
    try:
        raw_list = _decode_json_array_pages(res.stdout)
    except json.JSONDecodeError as exc:
        raise GHCIError(f"Invalid annotations JSON: {exc}") from exc
    annotations: list[Annotation] = []
    for item in _as_list(raw_list):
        d = _as_dict(item)
        msg = _as_str(d.get("message")).strip()
        if not msg:
            continue
        annotations.append(
            Annotation(
                path=_as_str(d.get("path")) or "<unknown>",
                start_line=_as_int(d.get("start_line")),
                end_line=_as_int(d.get("end_line")),
                annotation_level=_as_str(d.get("annotation_level")).lower() or "failure",
                title=_as_str(d.get("title")) or None,
                message=msg,
            )
        )
    return tuple(annotations)


def _fetch_github_job_log(
    run_id: int,
    job_id: int | None,
    *,
    repo: str | None,
    cwd: Path | None,
    runner: CommandRunner,
    max_lines: int,
) -> str | None:
    """Fetch failed log output for a GitHub Actions job (or run)."""
    args = ["run", "view", str(run_id)]
    if job_id is not None:
        args.extend(["--job", str(job_id)])
    args.append("--log-failed")
    if repo:
        args.extend(["--repo", repo])

    res = runner(["gh", *args], cwd, DEFAULT_GH_TIMEOUT_SECONDS)
    if res.returncode == 0 and res.stdout.strip():
        return trim_log_excerpt(res.stdout, max_lines=max_lines)

    # Fallback: `--log` when `--log-failed` returns nothing (e.g. cancelled / timed-out job).
    if job_id is not None:
        fallback_args = ["run", "view", str(run_id), "--job", str(job_id), "--log"]
        if repo:
            fallback_args.extend(["--repo", repo])
        fb = runner(["gh", *fallback_args], cwd, DEFAULT_GH_TIMEOUT_SECONDS)
        if fb.returncode == 0 and fb.stdout.strip():
            return trim_log_excerpt(fb.stdout, max_lines=max_lines)

    return None


def _extract_truncated_buildkite_log_content(raw_body: str) -> tuple[str, bool]:
    """Decode Buildkite `/log` JSON or safely recover `"content"` when 2 MiB truncation clipped the JSON (F-16)."""
    try:
        return _as_str(_as_dict(json.loads(raw_body)).get("content")), False
    except json.JSONDecodeError:
        stripped = raw_body.lstrip()
        if stripped.startswith("{"):
            m = re.search(r'"content"\s*:\s*"', stripped)
            if not m:
                return "", True
            # Scan JSON string literal char-by-char: stop at unescaped closing `"` (so trailing fields like
            # `"size"` / `"header_times"` never leak into log!) and decode `\uXXXX` / standard JSON escapes!
            out_chars: list[str] = []
            idx = m.end()
            n = len(stripped)
            simple_esc = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
            while idx < n:
                ch = stripped[idx]
                if ch == '"':
                    # `"content"` string finished cleanly before the outer JSON object was truncated!
                    break
                if ch != "\\":
                    out_chars.append(ch)
                    idx += 1
                    continue
                if idx + 1 >= n:
                    # Truncated right after trailing `\`
                    break
                nxt = stripped[idx + 1]
                if nxt == "u":
                    hex_part = stripped[idx + 2 : idx + 6]
                    if len(hex_part) == 4 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                        code_pt = int(hex_part, 16)
                        # Guard against lone UTF-16 surrogates that cannot be UTF-8 encoded later
                        if 0xD800 <= code_pt <= 0xDFFF:
                            out_chars.append("\ufffd")
                        else:
                            out_chars.append(chr(code_pt))
                        idx += 6
                        continue
                    break
                if nxt in simple_esc:
                    out_chars.append(simple_esc[nxt])
                    idx += 2
                    continue
                out_chars.append(nxt)
                idx += 2
            recovered = "".join(out_chars).replace("\r\n", "\n").replace("\r", "\n")
            return recovered, True
        return raw_body, False


def _parse_allowed_buildkite_pipelines(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(p.strip().lower() for p in raw.split(",") if p.strip())


def _enrich_buildkite_check(
    item: CheckItem,
    *,
    buildkite_token: str | None,
    include_failed_logs: bool,
    max_log_lines: int,
    expected_sha: str | None = None,
    allowed_pipelines: Sequence[str] = (),
    http_fetcher: HttpFetcher,
) -> tuple[CheckItem, str | None]:
    """Optionally enrich a Buildkite StatusContext/CheckRun using Buildkite REST API."""
    bk_ref = parse_buildkite_url(item.url)
    if bk_ref is None:
        return item, None

    if not buildkite_token:
        hint = "Set BUILDKITE_API_TOKEN to fetch Buildkite step details and failed job logs."
        return replace(item, external_hint=hint), None

    effective_allowed = (
        tuple(p.lower() for p in allowed_pipelines)
        if allowed_pipelines
        else _parse_allowed_buildkite_pipelines(os.environ.get("BUILDKITE_ALLOWED_PIPELINES"))
    )
    if effective_allowed:
        target_pipe = f"{bk_ref.organization}/{bk_ref.pipeline}".lower()
        if not any(fnmatch.fnmatchcase(target_pipe, pat) for pat in effective_allowed):
            return (
                item,
                f"Skipped Buildkite details for {item.name}: pipeline {target_pipe!r} is not in BUILDKITE_ALLOWED_PIPELINES",
            )

    headers = {
        "Authorization": f"Bearer {buildkite_token}",
        "Accept": "application/json",
        "User-Agent": "peanuts-skill-gh-ci",
    }
    org_q = urllib.parse.quote(bk_ref.organization, safe="")
    pipe_q = urllib.parse.quote(bk_ref.pipeline, safe="")
    build_url = f"https://api.buildkite.com/v2/organizations/{org_q}/pipelines/{pipe_q}/builds/{bk_ref.build_number}"
    try:
        status_code, body = http_fetcher(build_url, headers, DEFAULT_HTTP_TIMEOUT_SECONDS)
    except GHCIError as exc:
        return item, f"Buildkite API error for {item.name}: {exc}"

    if status_code != 200:
        return item, f"Buildkite API returned HTTP {status_code} for {item.name}"

    try:
        build_data = _as_dict(json.loads(body))
    except json.JSONDecodeError as exc:
        return item, f"Buildkite API returned invalid JSON for {item.name}: {exc}"

    # GH_CI-01 + MED-07: Fail-closed when PR head SHA is missing OR Buildkite build commit is missing/mismatched!
    build_commit = _as_str(build_data.get("commit")).strip().lower()
    expected_lower = (expected_sha or "").strip().lower()
    if not expected_lower:
        return (
            item,
            f"Skipped Buildkite details for {item.name}: PR head commit SHA is missing (fail-closed)",
        )
    if not build_commit:
        return (
            item,
            f"Skipped Buildkite details for {item.name}: build commit is missing (expected PR head {expected_lower[:12]})",
        )
    if _FULL_HEX_SHA_RE.match(expected_lower):
        sha_ok = build_commit == expected_lower
    else:
        sha_ok = (
            len(build_commit) >= 7
            and len(expected_lower) >= 7
            and (
                build_commit == expected_lower
                or build_commit.startswith(expected_lower)
                or expected_lower.startswith(build_commit)
            )
        )
    if not sha_ok:
        return (
            item,
            f"Skipped Buildkite details for {item.name}: build commit {build_commit[:12]} does not match PR head {expected_lower[:12]}",
        )

    steps: list[StepStatus] = []
    failed_job_ids: list[tuple[str, str]] = []
    for raw_job in _as_list(build_data.get("jobs")):
        job = _as_dict(raw_job)
        if _as_str(job.get("type")) == "waiter":
            continue
        j_name = _as_str(job.get("name")) or _as_str(job.get("step_key")) or _as_str(job.get("command")) or "job"
        j_state = _as_str(job.get("state")).lower() or "scheduled"
        j_start = _as_str(job.get("started_at")) or None
        j_end = _as_str(job.get("finished_at")) or None
        j_url = _as_str(job.get("web_url")) or None
        j_id = _as_str(job.get("id"))
        step = StepStatus(
            name=j_name,
            status="completed"
            if j_state in ("passed", "failed", "canceled", "skipped", "broken", "timed_out")
            else j_state,
            conclusion=j_state
            if j_state in ("passed", "failed", "canceled", "skipped", "broken", "timed_out")
            else None,
            started_at=j_start,
            completed_at=j_end,
            duration_seconds=parse_iso_duration(j_start, j_end),
            url=j_url,
        )
        steps.append(step)
        if j_id and _SAFE_SEGMENT_RE.match(j_id) and j_state in ("failed", "broken", "timed_out"):
            failed_job_ids.append((j_id, j_name))

    log_parts: list[str] = []
    bk_warnings: list[str] = []
    if include_failed_logs and failed_job_ids:
        if bk_ref.job_id:
            target_jobs = [pair for pair in failed_job_ids if pair[0] == bk_ref.job_id]
        else:
            target_jobs = failed_job_ids[:3]
        if target_jobs:
            per_job_budget = max(1, max_log_lines // len(target_jobs))
            for j_id, j_name in target_jobs:
                log_url = f"{build_url}/jobs/{urllib.parse.quote(j_id, safe='')}/log"
                try:
                    l_status, l_body = http_fetcher(log_url, headers, DEFAULT_HTTP_TIMEOUT_SECONDS)
                except GHCIError:
                    continue
                if l_status != 200:
                    continue
                content, was_truncated_json = _extract_truncated_buildkite_log_content(l_body)
                if was_truncated_json:
                    bk_warnings.append(
                        f"Buildkite log for {j_name!r} exceeded {MAX_HTTP_RESPONSE_BYTES // (1024 * 1024)} MiB and was truncated."
                    )
                excerpt = trim_log_excerpt(content, max_lines=per_job_budget)
                if excerpt:
                    log_parts.append(f"=== Buildkite job: {j_name} ===\n{excerpt}")

    return (
        replace(
            item,
            steps=tuple(steps),
            log_excerpt="\n\n".join(log_parts) if log_parts else item.log_excerpt,
        ),
        "; ".join(bk_warnings) if bk_warnings else None,
    )


def _qualify_gh_cli_repo(resolved_repo: str, allowed_gh_host: str) -> str:
    """Preserve `HOST/OWNER/REPO` for `gh run view --repo` on GitHub Enterprise Server (F-16)."""
    if not resolved_repo:
        return ""
    if allowed_gh_host and allowed_gh_host.lower() != "github.com" and resolved_repo.count("/") == 1:
        return f"{allowed_gh_host}/{resolved_repo}"
    return resolved_repo


def _enrich_checks(
    checks: Sequence[CheckItem],
    *,
    resolved_repo: str,
    allowed_gh_host: str,
    head_sha: str,
    cwd: Path | None,
    include_failed_logs: bool,
    include_all_steps: bool,
    max_log_lines: int,
    buildkite_token: str | None,
    runner: CommandRunner,
    http_fetcher: HttpFetcher,
) -> tuple[tuple[CheckItem, ...], list[str]]:
    """Enrich normalized CheckItems with step details, annotations, and failed log excerpts."""
    warnings: list[str] = []
    run_cache: dict[
        int,
        tuple[bool, str | None, str | None, dict[int, tuple[StepStatus, ...]], dict[str, tuple[StepStatus, ...]]],
    ] = {}
    enriched: list[CheckItem] = []
    gh_cli_repo = _qualify_gh_cli_repo(resolved_repo, allowed_gh_host)
    fail_detail_count = 0
    max_fail_details = 12

    for item in checks:
        needs_detail = include_all_steps or item.bucket in ("fail", "cancel", "pending")

        if item.provider == "github_actions" and item.run_id is not None and needs_detail:
            gh_ref = parse_github_actions_url(item.url, allowed_host=allowed_gh_host)
            expected_owner_repo = _extract_owner_repo(resolved_repo) if resolved_repo else ""
            if gh_ref is not None and expected_owner_repo and gh_ref.repository.lower() != expected_owner_repo.lower():
                warnings.append(
                    f"Skipped Actions details for {item.name}: URL repo {gh_ref.repository!r} != PR repo {expected_owner_repo!r}"
                )
                enriched.append(item)
                continue

            if item.run_id not in run_cache:
                if len(run_cache) >= 20:
                    warnings.append(f"Skipped Actions details for {item.name}: exceeded 20 distinct workflow runs.")
                    enriched.append(item)
                    continue
                try:
                    wf_p, r_sha, by_id, by_name = _fetch_workflow_run_details(
                        item.run_id,
                        repo=gh_cli_repo or None,
                        allowed_gh_host=allowed_gh_host,
                        cwd=cwd,
                        runner=runner,
                    )
                    run_cache[item.run_id] = (True, wf_p, r_sha, by_id, by_name)
                except GHCIError as exc:
                    warnings.append(f"Could not fetch steps for run {item.run_id}: {exc}")
                    run_cache[item.run_id] = (False, None, None, {}, {})

            fetch_ok, wf_path, run_head_sha, by_job_id, by_job_name = run_cache[item.run_id]
            # F-16 + MED-07: Fail-closed whenever run metadata fetch failed, PR `head_sha` or run `headSha`
            # is missing/empty/mismatched, OR `item.job_id` is absent from the run's verified job list!
            if not fetch_ok:
                enriched.append(item)
                continue
            if not head_sha or not run_head_sha or run_head_sha != head_sha.strip().lower():
                warnings.append(
                    f"Skipped Actions details for {item.name}: run {item.run_id} headSha "
                    f"{(run_head_sha[:12] if run_head_sha else '<missing>')} != PR head {(head_sha[:12] if head_sha else '<missing>')}"
                )
                enriched.append(item)
                continue
            if item.job_id is not None and item.job_id not in by_job_id:
                warnings.append(
                    f"Skipped Actions details for {item.name}: job {item.job_id} does not belong to run {item.run_id}"
                )
                enriched.append(item)
                continue

            steps: tuple[StepStatus, ...] = ()
            if item.job_id is not None and item.job_id in by_job_id:
                steps = by_job_id[item.job_id]
            elif item.name in by_job_name:
                steps = by_job_name[item.name]

            annotations: tuple[Annotation, ...] = item.annotations
            log_excerpt: str | None = item.log_excerpt
            if item.bucket in ("fail", "cancel") and fail_detail_count < max_fail_details:
                fail_detail_count += 1
                if expected_owner_repo and _is_valid_repo_slug(expected_owner_repo) and item.job_id is not None:
                    try:
                        annotations = _fetch_check_run_annotations(
                            expected_owner_repo,
                            item.job_id,
                            allowed_gh_host=allowed_gh_host,
                            cwd=cwd,
                            runner=runner,
                        )
                    except GHCIError as exc:
                        warnings.append(f"Could not fetch annotations for {item.name}: {exc}")
                if include_failed_logs:
                    try:
                        log_excerpt = _fetch_github_job_log(
                            item.run_id,
                            item.job_id,
                            repo=gh_cli_repo or None,
                            cwd=cwd,
                            runner=runner,
                            max_lines=max_log_lines,
                        )
                    except GHCIError as exc:
                        warnings.append(f"Could not fetch failed log for {item.name}: {exc}")

            item = replace(
                item,
                workflow_path=wf_path or item.workflow_path,
                steps=steps or item.steps,
                annotations=annotations,
                log_excerpt=log_excerpt,
            )
        elif item.provider == "buildkite" and (include_all_steps or item.bucket in ("fail", "cancel", "pending")):
            item, warn = _enrich_buildkite_check(
                item,
                buildkite_token=buildkite_token,
                include_failed_logs=include_failed_logs,
                max_log_lines=max_log_lines,
                expected_sha=head_sha,
                http_fetcher=http_fetcher,
            )
            if warn:
                warnings.append(warn)

        enriched.append(item)

    return tuple(enriched), warnings


def fetch_pr_ci_report(
    pr_ref: str | None = None,
    *,
    repo: str | None = None,
    cwd: Path | None = None,
    include_failed_logs: bool = True,
    include_all_steps: bool = False,
    enrich_details: bool = True,
    max_log_lines: int = 80,
    buildkite_token: str | None = None,
    runner: CommandRunner = default_command_runner,
    http_fetcher: HttpFetcher = default_http_fetcher,
) -> CIReport:
    """Fetch PR metadata, all CI checks, step breakdowns, annotations, and failed logs."""
    validated_repo = _validate_repo_arg(repo)
    fields = "number,title,url,state,isDraft,baseRefName,headRefName,headRefOid,author,statusCheckRollup"
    args = ["pr", "view", "--json", fields]
    if validated_repo:
        args.extend(["--repo", validated_repo])
    if pr_ref:
        args.extend(["--", pr_ref])

    raw = _as_dict(_run_gh_json(args, cwd=cwd, runner=runner))
    pr_number = _as_int(raw.get("number"))
    if pr_number is None:
        raise GHCIError("Could not resolve a Pull Request. Specify a PR number/URL or switch to a PR branch.")

    pr_url = _as_str(raw.get("url"))
    allowed_gh_host = parse_host_from_pr_url(pr_url)
    resolved_repo = validated_repo or parse_repo_from_pr_url(pr_url)
    author_login = _as_str(_as_dict(raw.get("author")).get("login"))

    pr = PRSummary(
        number=pr_number,
        title=_as_str(raw.get("title")),
        url=pr_url,
        state=_as_str(raw.get("state")).lower() or "open",
        is_draft=bool(raw.get("isDraft")),
        base_ref=_as_str(raw.get("baseRefName")),
        head_ref=_as_str(raw.get("headRefName")),
        head_sha=_as_str(raw.get("headRefOid")),
        author=author_login,
        repository=resolved_repo,
    )

    checks = _parse_rollup(raw.get("statusCheckRollup"), allowed_gh_host=allowed_gh_host)
    bk_token = buildkite_token if buildkite_token is not None else os.environ.get("BUILDKITE_API_TOKEN")

    if enrich_details:
        final_checks, warnings = _enrich_checks(
            checks,
            resolved_repo=resolved_repo,
            allowed_gh_host=allowed_gh_host,
            head_sha=pr.head_sha,
            cwd=cwd,
            include_failed_logs=include_failed_logs,
            include_all_steps=include_all_steps,
            max_log_lines=max_log_lines,
            buildkite_token=bk_token,
            runner=runner,
            http_fetcher=http_fetcher,
        )
    else:
        final_checks, warnings = checks, []
    return CIReport(
        pr=pr,
        overall=compute_overall_status(final_checks),
        counts=compute_counts(final_checks),
        checks=final_checks,
        collected_at=datetime.now(UTC).isoformat(),
        warnings=tuple(warnings),
    )


def list_open_prs_ci(
    *,
    repo: str | None = None,
    author: str | None = None,
    state: str = "open",
    limit: int = 20,
    only: str | None = None,
    cwd: Path | None = None,
    runner: CommandRunner = default_command_runner,
) -> list[PRListEntry]:
    """List Pull Requests in a repository along with their rolled-up CI status."""
    validated_repo = _validate_repo_arg(repo)
    if author and author.strip().startswith("-"):
        raise GHCIError(f"Invalid author value: {author!r}")
    fields = "number,title,url,state,isDraft,headRefName,headRefOid,author,statusCheckRollup"
    args = ["pr", "list", "--state", state, "--limit", str(max(1, limit)), "--json", fields]
    if validated_repo:
        args.extend(["--repo", validated_repo])
    if author:
        args.extend(["--author", author])

    raw_list = _as_list(_run_gh_json(args, cwd=cwd, runner=runner))
    entries: list[PRListEntry] = []
    for raw_item in raw_list:
        d = _as_dict(raw_item)
        num = _as_int(d.get("number"))
        if num is None:
            continue
        pr_url = _as_str(d.get("url"))
        checks = _parse_rollup(d.get("statusCheckRollup"), allowed_gh_host=parse_host_from_pr_url(pr_url))
        overall = compute_overall_status(checks)
        if only and overall != only:
            continue
        failing = tuple(c.name for c in checks if c.bucket in ("fail", "cancel"))
        entries.append(
            PRListEntry(
                number=num,
                title=_as_str(d.get("title")),
                url=pr_url,
                state=_as_str(d.get("state")).lower() or state,
                is_draft=bool(d.get("isDraft")),
                head_ref=_as_str(d.get("headRefName")),
                head_sha=_as_str(d.get("headRefOid")),
                author=_as_str(_as_dict(d.get("author")).get("login")),
                overall=overall,
                counts=compute_counts(checks),
                failing_checks=failing,
            )
        )
    return entries


def watch_pr_ci(
    pr_ref: str | None = None,
    *,
    repo: str | None = None,
    cwd: Path | None = None,
    interval_seconds: float = 15.0,
    timeout_seconds: float = 900.0,
    none_grace_seconds: float = 30.0,
    include_failed_logs: bool = True,
    max_log_lines: int = 80,
    buildkite_token: str | None = None,
    on_poll: Callable[[CIReport, int], None] | None = None,
    runner: CommandRunner = default_command_runner,
    http_fetcher: HttpFetcher = default_http_fetcher,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[CIReport, bool]:
    """Poll PR CI until all checks settle (no pending checks remain) or timeout expires.

    Waits up to `none_grace_seconds` when no checks are registered yet (`overall == 'none'`)
    so immediately-pushed PRs do not prematurely exit with code 0. Enriches failing checks
    in place on the settled snapshot to prevent head_sha drift between poll and log fetch.

    Returns `(final_report, timed_out)`.
    """
    start = monotonic_fn()
    none_grace_start = start
    effective_none_grace = min(none_grace_seconds, timeout_seconds) if timeout_seconds > 0 else none_grace_seconds
    attempt = 0
    consecutive_errors = 0
    pinned_sha: str | None = None
    pinned_pr_ref: str | None = pr_ref
    pinned_repo: str | None = repo
    persistent_warnings: list[str] = []
    last_report: CIReport | None = None
    bk_token = buildkite_token if buildkite_token is not None else os.environ.get("BUILDKITE_API_TOKEN")

    def _enrich_final(rep: CIReport) -> CIReport:
        enriched_checks, extra_warnings = _enrich_checks(
            rep.checks,
            resolved_repo=rep.pr.repository,
            allowed_gh_host=parse_host_from_pr_url(rep.pr.url),
            head_sha=rep.pr.head_sha,
            cwd=cwd,
            include_failed_logs=include_failed_logs and rep.overall == "failing",
            include_all_steps=False,
            max_log_lines=max_log_lines,
            buildkite_token=bk_token,
            runner=runner,
            http_fetcher=http_fetcher,
        )
        merged_warnings: list[str] = []
        for w in (*persistent_warnings, *rep.warnings, *extra_warnings):
            if w not in merged_warnings:
                merged_warnings.append(w)
        return replace(
            rep,
            checks=enriched_checks,
            warnings=tuple(merged_warnings),
        )

    while True:
        attempt += 1
        try:
            # Lightweight poll: only query `gh pr view` during polling; enrich details/logs once on exit.
            report = fetch_pr_ci_report(
                pinned_pr_ref,
                repo=pinned_repo,
                cwd=cwd,
                include_failed_logs=False,
                include_all_steps=False,
                enrich_details=False,
                max_log_lines=max_log_lines,
                buildkite_token=bk_token,
                runner=runner,
                http_fetcher=http_fetcher,
            )
            consecutive_errors = 0
        except GHCIError:
            consecutive_errors += 1
            elapsed = monotonic_fn() - start
            if consecutive_errors >= 3 or (timeout_seconds > 0 and elapsed >= timeout_seconds):
                if last_report is not None and timeout_seconds > 0 and elapsed >= timeout_seconds:
                    return _enrich_final(last_report), True
                raise
            remaining = (timeout_seconds - elapsed) if timeout_seconds > 0 else interval_seconds
            sleep_fn(min(interval_seconds, max(0.0, remaining)))
            continue

        # F-15 (1): Pin resolved PR number & repository on Poll 1 when `pr_ref` was omitted so switching
        # local git branches mid-watch can never silently swap the watched PR!
        if pr_ref is None and pinned_pr_ref is None:
            pinned_pr_ref = str(report.pr.number)
            if pinned_repo is None and report.pr.repository:
                allow_host = parse_host_from_pr_url(report.pr.url)
                pinned_repo = _qualify_gh_cli_repo(report.pr.repository, allow_host)

        now_mono = monotonic_fn()
        sha_changed_this_poll = False
        if pinned_sha is None and report.pr.head_sha:
            pinned_sha = report.pr.head_sha
        elif pinned_sha and report.pr.head_sha and report.pr.head_sha != pinned_sha:
            sha_changed_this_poll = True
            sha_warn = (
                f"PR head_sha changed during watch ({pinned_sha[:7]} -> {report.pr.head_sha[:7]}); "
                "tracking latest commit."
            )
            persistent_warnings.append(sha_warn)
            report = replace(report, warnings=(*report.warnings, sha_warn))
            pinned_sha = report.pr.head_sha
            # Reset none_grace window so a newly pushed commit gets time for checks to register.
            none_grace_start = now_mono

        # F-15 (3): If the PR is no longer open (closed or merged), terminate watch cleanly even when
        # `--timeout 0` and stale pending checks remain (prevents infinite watch loop)!
        if report.pr.state.lower() != "open":
            closed_warn = f"PR #{report.pr.number} is {report.pr.state}; stopping watch."
            persistent_warnings.append(closed_warn)
            report = replace(report, warnings=(*report.warnings, closed_warn))
            last_report = report
            if on_poll is not None:
                on_poll(report, attempt)
            return _enrich_final(report), False

        last_report = report
        if on_poll is not None:
            on_poll(report, attempt)

        elapsed = now_mono - start
        none_elapsed = now_mono - none_grace_start
        has_pending = report.counts.get("pending", 0) > 0
        waiting_for_first_check = report.overall == "none" and none_elapsed < effective_none_grace
        # F-15 (2): On the exact poll where a new commit SHA just appeared with `passing` (e.g. fast external
        # status before GitHub Actions registers CheckRuns), wait one confirmation poll within grace!
        needs_post_push_confirm = (
            sha_changed_this_poll and report.overall == "passing" and none_elapsed < effective_none_grace
        )

        # GH_CI-04: If overall timeout expired while still pending OR still `none` (no checks appeared),
        # ALWAYS report `timed_out=True` (exit 3) rather than masking timeout as `none` (exit 4).
        if timeout_seconds > 0 and elapsed >= timeout_seconds and (has_pending or report.overall == "none"):
            return _enrich_final(report), True

        if not has_pending and not waiting_for_first_check and not needs_post_push_confirm:
            return _enrich_final(report), False

        if timeout_seconds > 0 and elapsed >= timeout_seconds:
            return _enrich_final(report), True

        remaining = (timeout_seconds - elapsed) if timeout_seconds > 0 else interval_seconds
        sleep_fn(min(interval_seconds, max(0.0, remaining)))
