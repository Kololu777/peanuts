"""Async scheduler loop and subprocess runner for the cron bot (stdlib only)."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from pathlib import Path

from bots.cron.config import CronBotConfig, JobConfig
from bots.cron.memory import JobMemoryPaths, JobMemoryStore
from bots.cron.outputs import OutputConfig, OutputDeliveryResult, dispatch_outputs

NowFn = Callable[[tzinfo], datetime]
ResultCallback = Callable[["JobResult"], None]

_KILL_GRACE_SECONDS = 5.0


def _default_now(tz: tzinfo) -> datetime:
    return datetime.now(tz)


def _apply_placeholders(text: str, replacements: dict[str, str]) -> str:
    rendered = text
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)
    return rendered


@dataclass(frozen=True)
class JobResult:
    """Outcome of a single job execution."""

    job_name: str
    scheduled_for: datetime
    started_at: datetime
    finished_at: datetime
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str | None = None
    run_log_path: Path | None = None
    output_results: tuple[OutputDeliveryResult, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0 and not self.timed_out and self.error is None


class CronBot:
    """Standalone microservice-style cron scheduler bot."""

    def __init__(
        self,
        config: CronBotConfig,
        *,
        now_fn: NowFn | None = None,
        on_result: ResultCallback | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self._now_fn: NowFn = now_fn or _default_now
        self._on_result = on_result
        self._logger = logger or logging.getLogger("bots.cron")
        self._running_tasks: dict[str, set[asyncio.Task[JobResult]]] = {}
        self.memory_store: JobMemoryStore | None = (
            JobMemoryStore(config.memory_dir, max_run_logs=config.max_run_logs)
            if config.memory_dir is not None
            else None
        )

    def get_job(self, name: str) -> JobConfig | None:
        """Look up a configured job by name."""
        for job in self.config.jobs:
            if job.name == name:
                return job
        return None

    def effective_outputs_for(self, job: JobConfig) -> tuple[OutputConfig, ...]:
        """Return the combined outputs (global defaults + job-specific) for a job."""
        if job.inherit_outputs:
            return self.config.outputs + job.outputs
        return job.outputs

    def clean_orphan_memory(self, *, dry_run: bool = False) -> list[Path]:
        """Remove memory directories for jobs no longer listed in the config."""
        if self.memory_store is None:
            return []
        active_names = {job.name for job in self.config.jobs}
        return self.memory_store.clean_orphans(active_names, dry_run=dry_run)

    def _prepare_execution_context(
        self, job: JobConfig
    ) -> tuple[str | tuple[str, ...], dict[str, str] | None, JobMemoryPaths | None]:
        memory_paths: JobMemoryPaths | None = None
        injected_env: dict[str, str] = {"CRON_BOT_JOB_NAME": job.name}
        placeholders: dict[str, str] = {"{job_name}": job.name}

        if self.memory_store is not None:
            memory_paths = self.memory_store.prepare_job(job.name)
            injected_env.update(
                {
                    "CRON_BOT_MEMORY_DIR": str(memory_paths.root),
                    "CRON_BOT_MEMORY_FILE": str(memory_paths.memory_file),
                    "CRON_BOT_LATEST_FILE": str(memory_paths.latest_file),
                    "CRON_BOT_RUNS_DIR": str(memory_paths.runs_dir),
                }
            )
            placeholders.update(
                {
                    "{memory_dir}": str(memory_paths.root),
                    "{memory_file}": str(memory_paths.memory_file),
                    "{latest_file}": str(memory_paths.latest_file),
                    "{runs_dir}": str(memory_paths.runs_dir),
                }
            )

        env = os.environ.copy()
        env.update(injected_env)
        env.update(job.env)

        command: str | tuple[str, ...]
        if isinstance(job.command, str):
            command = _apply_placeholders(job.command, placeholders)
        else:
            command = tuple(_apply_placeholders(part, placeholders) for part in job.command)

        return command, env, memory_paths

    async def run_job(
        self,
        job: JobConfig,
        *,
        scheduled_for: datetime | None = None,
        emit_outputs: bool = True,
    ) -> JobResult:
        """Execute one job subprocess, persist its run log, and deliver outputs."""
        started_at = self._now_fn(job.timezone)
        slot = scheduled_for or started_at
        self._logger.info("job=%s event=start scheduled_for=%s", job.name, slot.isoformat())

        command, env, _memory_paths = self._prepare_execution_context(job)
        cwd = str(job.cwd) if job.cwd is not None else None
        stdout_text = ""
        stderr_text = ""
        returncode: int | None = None
        timed_out = False
        error_msg: str | None = None

        try:
            if isinstance(command, str):
                proc = await asyncio.create_subprocess_shell(
                    command,
                    cwd=cwd,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=cwd,
                    env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

            try:
                if job.timeout_seconds is not None:
                    raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=job.timeout_seconds)
                else:
                    raw_out, raw_err = await proc.communicate()
                stdout_text = raw_out.decode("utf-8", errors="replace")
                stderr_text = raw_err.decode("utf-8", errors="replace")
                returncode = proc.returncode
            except TimeoutError:
                timed_out = True
                proc.terminate()
                try:
                    raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=_KILL_GRACE_SECONDS)
                except TimeoutError:
                    proc.kill()
                    raw_out, raw_err = await proc.communicate()
                stdout_text = raw_out.decode("utf-8", errors="replace")
                stderr_text = raw_err.decode("utf-8", errors="replace")
                returncode = proc.returncode
        except OSError as exc:
            error_msg = str(exc)

        finished_at = self._now_fn(job.timezone)
        result = JobResult(
            job_name=job.name,
            scheduled_for=slot,
            started_at=started_at,
            finished_at=finished_at,
            returncode=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            timed_out=timed_out,
            error=error_msg,
        )

        if self.memory_store is not None:
            run_log_path = self.memory_store.record_run(job.name, result)
            result = replace(result, run_log_path=run_log_path)

        duration = (finished_at - started_at).total_seconds()
        if result.succeeded:
            self._logger.info("job=%s event=finish status=ok rc=0 duration=%.3fs", job.name, duration)
        elif result.timed_out:
            self._logger.error(
                "job=%s event=finish status=timeout timeout=%.3fs rc=%s duration=%.3fs",
                job.name,
                job.timeout_seconds,
                result.returncode,
                duration,
            )
        elif result.error is not None:
            self._logger.error(
                "job=%s event=finish status=error error=%r duration=%.3fs", job.name, result.error, duration
            )
        else:
            self._logger.warning(
                "job=%s event=finish status=failed rc=%s duration=%.3fs",
                job.name,
                result.returncode,
                duration,
            )

        if result.stdout.strip():
            self._logger.debug("job=%s stdout=%s", job.name, result.stdout.rstrip())
        if result.stderr.strip():
            self._logger.warning("job=%s stderr=%s", job.name, result.stderr.rstrip())

        if emit_outputs:
            outputs = self.effective_outputs_for(job)
            if outputs:
                deliveries = await dispatch_outputs(outputs, result, logger=self._logger)
                result = replace(result, output_results=tuple(deliveries))

        if self._on_result is not None:
            self._on_result(result)

        return result

    def _spawn_job(self, job: JobConfig, scheduled_for: datetime) -> bool:
        active = self._running_tasks.setdefault(job.name, set())
        if job.overlap == "skip" and active:
            self._logger.warning(
                "job=%s event=skip reason=overlap scheduled_for=%s active_runs=%d",
                job.name,
                scheduled_for.isoformat(),
                len(active),
            )
            return False

        task: asyncio.Task[JobResult] = asyncio.create_task(
            self.run_job(job, scheduled_for=scheduled_for),
            name=f"cron-job:{job.name}",
        )
        active.add(task)
        task.add_done_callback(active.discard)
        return True

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run the cron scheduler loop until `stop_event` is set."""
        stopper = stop_event or asyncio.Event()

        if self.config.clean_orphan_memory and self.memory_store is not None:
            removed = self.clean_orphan_memory()
            for orphan in removed:
                self._logger.info("event=clean_orphan_memory removed=%s", orphan)

        enabled_jobs = [job for job in self.config.jobs if job.enabled]

        if not enabled_jobs:
            self._logger.warning("No enabled jobs configured; waiting for stop signal.")

        next_runs: dict[str, datetime] = {}
        for job in enabled_jobs:
            now = self._now_fn(job.timezone)
            due = job.schedule.next_after(now)
            next_runs[job.name] = due
            self._logger.info(
                "job=%s event=scheduled cron=%r tz=%s next_run=%s",
                job.name,
                job.schedule.raw,
                job.timezone_name,
                due.isoformat(),
            )

        try:
            while not stopper.is_set():
                min_wait = self.config.tick_seconds

                for job in enabled_jobs:
                    now = self._now_fn(job.timezone)
                    due = next_runs[job.name]
                    if now >= due:
                        self._spawn_job(job, due)
                        next_due = job.schedule.next_after(now)
                        next_runs[job.name] = next_due
                        remaining = (next_due - now).total_seconds()
                    else:
                        remaining = (due - now).total_seconds()
                    if remaining < min_wait:
                        min_wait = remaining

                sleep_seconds = max(0.01, min(self.config.tick_seconds, min_wait))
                try:
                    await asyncio.wait_for(stopper.wait(), timeout=sleep_seconds)
                except TimeoutError:
                    continue
        finally:
            pending: list[asyncio.Task[JobResult]] = [
                task for tasks in self._running_tasks.values() for task in tasks if not task.done()
            ]
            if pending:
                self._logger.info("Shutting down: waiting for %d running job(s) to finish...", len(pending))
                await asyncio.gather(*pending, return_exceptions=True)
            self._logger.info("Cron bot stopped.")
