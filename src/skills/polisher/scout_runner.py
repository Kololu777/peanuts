"""Parallel `agy` subscription CLI scout runner (stdlib only, zero workspace write access)."""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from skills.polisher.lenses import ScoutJob
from skills.polisher.models import SCOUT_OUTPUT_SCHEMA, ScoutCandidate

# Diverse lightweight models available on the user's Antigravity (`agy`) subscription:
# - Gemini 4 Hydrogen (Medium & High): fast, high-fanout micro-pattern & structural scouts
# - Gemini 4 Neon (Low): intermediate reasoning tier
# - Claude Sonnet 5.5 (Low): cross-family diversity to eliminate Gemini-only blind spots
DEFAULT_AGY_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-neon-low",
    "claude-sonnet-5-5-low",
)

ScoutExecFn = Callable[[ScoutJob, Path, float], dict[str, Any]]


def _extract_json_payload(stdout_text: str) -> dict[str, Any] | None:
    text = stdout_text.strip()
    if not text:
        return None
    # `agy --output-format json` prints a single JSON object (possibly after spinner/warning lines if any)
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if isinstance(parsed.get("structured_output"), dict):
                return parsed["structured_output"]
            if isinstance(parsed.get("candidates"), list):
                return parsed
            resp_str = parsed.get("response")
            if isinstance(resp_str, str):
                try:
                    inner = json.loads(resp_str)
                    if isinstance(inner, dict):
                        return inner
                except json.JSONDecodeError:
                    pass
    try:
        whole = json.loads(text)
        if isinstance(whole, dict):
            if isinstance(whole.get("structured_output"), dict):
                return whole["structured_output"]
            return whole
    except json.JSONDecodeError:
        return None
    return None


def run_single_agy_scout(
    job: ScoutJob,
    isolated_cwd: Path,
    timeout_seconds: float,
    *,
    agy_bin: str = "agy",
) -> dict[str, Any]:
    """Execute one stateless read-only scout via `agy --model ... --output-format json --json-schema ... -p ...`."""
    binary = shutil.which(agy_bin)
    if binary is None:
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "error",
            "error": f"'{agy_bin}' binary not found on PATH",
            "candidates": [],
        }

    schema_str = json.dumps(SCOUT_OUTPUT_SCHEMA, separators=(",", ":"), ensure_ascii=False)
    argv = [
        binary,
        "--model",
        job.model,
        "--disable-slash-commands",
        "--settings",
        '{"hooks":{}}',
        "--output-format",
        "json",
        "--json-schema",
        schema_str,
        "-p",
        job.prompt,
    ]

    try:
        proc = subprocess.run(
            argv,
            cwd=isolated_cwd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "error",
            "error": f"timed out after {timeout_seconds}s",
            "candidates": [],
        }
    except OSError as exc:
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "error",
            "error": str(exc),
            "candidates": [],
        }

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "error",
            "error": err_msg[:400],
            "candidates": [],
        }

    payload = _extract_json_payload(proc.stdout)
    if payload is None or not isinstance(payload.get("candidates"), list):
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "error",
            "error": "failed to parse structured JSON candidates from agy output",
            "candidates": [],
        }

    return {
        "job_id": job.job_id,
        "file": job.file,
        "lens": job.lens,
        "model": job.model,
        "status": "ok",
        "candidates": payload["candidates"],
    }


def run_parallel_scouts(
    jobs: list[ScoutJob],
    *,
    max_workers: int = 8,
    timeout_seconds: float = 90.0,
    agy_bin: str = "agy",
    executor_fn: ScoutExecFn | None = None,
) -> dict[str, Any]:
    """Run all `ScoutJob`s concurrently in an empty isolated temp directory and return raw run records."""
    if not jobs:
        return {"runs": []}

    runner: ScoutExecFn = (
        executor_fn if executor_fn is not None else lambda j, cwd, t: run_single_agy_scout(j, cwd, t, agy_bin=agy_bin)
    )

    workers = max(1, min(max_workers, len(jobs)))
    results_by_id: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="peanuts-polisher-scout-") as tmp_dir:
        isolated_path = Path(tmp_dir)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(runner, job, isolated_path, timeout_seconds): job for job in jobs}
            for fut in concurrent.futures.as_completed(future_map):
                job = future_map[fut]
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {
                        "job_id": job.job_id,
                        "file": job.file,
                        "lens": job.lens,
                        "model": job.model,
                        "status": "error",
                        "error": str(exc),
                        "candidates": [],
                    }
                results_by_id[job.job_id] = res

    ordered = [results_by_id[j.job_id] for j in jobs if j.job_id in results_by_id]
    return {"runs": ordered}


def parse_raw_scout_runs(raw_payload: dict[str, Any]) -> list[ScoutCandidate]:
    """Convert `{"runs": [...]}` or `{"candidates": [...]}` JSON payload into `ScoutCandidate` instances."""
    candidates: list[ScoutCandidate] = []

    runs = raw_payload.get("runs")
    if isinstance(runs, list):
        for run in runs:
            if not isinstance(run, dict):
                continue
            job_id = str(run.get("job_id") or "")
            default_file = str(run.get("file") or "")
            lens = str(run.get("lens") or "")
            model = str(run.get("model") or "")
            raw_list = run.get("candidates")
            if not isinstance(raw_list, list):
                continue
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                parsed = ScoutCandidate.from_dict(
                    item,
                    default_file=default_file,
                    scout_id=job_id,
                    model=model,
                    lens=lens,
                )
                if parsed is not None:
                    candidates.append(parsed)
        return candidates

    direct = raw_payload.get("candidates")
    if isinstance(direct, list):
        for idx, item in enumerate(direct, start=1):
            if not isinstance(item, dict):
                continue
            parsed = ScoutCandidate.from_dict(item, scout_id=f"raw-{idx}")
            if parsed is not None:
                candidates.append(parsed)

    return candidates
