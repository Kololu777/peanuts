"""Async tests for `bots.cron.runner`."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from bots.cron.config import parse_config_dict
from bots.cron.runner import CronBot, JobResult


async def test_run_job_exec_and_shell_and_env_cwd(tmp_path: Path) -> None:
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "jobs": [
                {
                    "name": "exec-job",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import os; print(os.environ['GREETING'], os.getcwd())"],
                    "cwd": str(tmp_path),
                    "env": {"GREETING": "hello-bot"},
                },
                {
                    "name": "shell-job",
                    "schedule": "* * * * *",
                    "command": "echo shell-ok && exit 0",
                },
                {
                    "name": "failing-job",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
                },
            ],
        }
    )

    bot = CronBot(cfg)

    res_exec = await bot.run_job(cfg.jobs[0])
    assert res_exec.succeeded is True
    assert res_exec.returncode == 0
    assert "hello-bot" in res_exec.stdout
    assert str(tmp_path) in res_exec.stdout

    res_shell = await bot.run_job(cfg.jobs[1])
    assert res_shell.succeeded is True
    assert res_shell.stdout.strip() == "shell-ok"

    res_fail = await bot.run_job(cfg.jobs[2])
    assert res_fail.succeeded is False
    assert res_fail.returncode == 3
    assert "boom" in res_fail.stderr


async def test_run_job_timeout() -> None:
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "jobs": [
                {
                    "name": "slow",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import time; time.sleep(10)"],
                    "timeout_seconds": 0.15,
                }
            ],
        }
    )
    bot = CronBot(cfg)
    result = await bot.run_job(cfg.jobs[0])
    assert result.timed_out is True
    assert result.succeeded is False


async def test_run_job_missing_executable_does_not_crash() -> None:
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "jobs": [
                {
                    "name": "missing-bin",
                    "schedule": "* * * * *",
                    "command": ["definitely-nonexistent-binary-peanuts-xyz"],
                }
            ],
        }
    )
    bot = CronBot(cfg)
    result = await bot.run_job(cfg.jobs[0])
    assert result.succeeded is False
    assert result.returncode is None
    assert result.error is not None


async def test_scheduler_fires_and_respects_overlap_skip() -> None:
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "tick_seconds": 0.02,
            "jobs": [
                {
                    "name": "skip-overlap",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import time; time.sleep(0.25); print('done')"],
                    "overlap": "skip",
                },
                {
                    "name": "disabled-job",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "print('should-not-run')"],
                    "enabled": False,
                },
            ],
        }
    )

    utc = ZoneInfo("UTC")
    current = datetime(2026, 6, 1, 10, 0, 30, tzinfo=utc)

    def clock(tz: tzinfo) -> datetime:
        return current.astimezone(tz)

    results: list[JobResult] = []
    stop_event = asyncio.Event()
    bot = CronBot(cfg, now_fn=clock, on_result=results.append)

    runner_task = asyncio.create_task(bot.run_forever(stop_event=stop_event))
    await asyncio.sleep(0.05)
    assert results == []

    # Advance to 10:01 -> triggers run #1 (takes ~0.25s)
    current = current + timedelta(seconds=35)
    await asyncio.sleep(0.06)

    # Advance to 10:02 while run #1 is still active -> should be skipped due to overlap="skip"
    current = current + timedelta(minutes=1)
    await asyncio.sleep(0.06)

    # Wait for run #1 to finish, then stop gracefully
    await asyncio.sleep(0.25)
    stop_event.set()
    await runner_task

    assert len(results) == 1
    assert results[0].job_name == "skip-overlap"
    assert results[0].succeeded is True
    assert results[0].stdout.strip() == "done"


async def test_scheduler_overlap_allow_runs_concurrently() -> None:
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "tick_seconds": 0.02,
            "jobs": [
                {
                    "name": "allow-overlap",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", "import time; time.sleep(0.2); print('ok')"],
                    "overlap": "allow",
                }
            ],
        }
    )

    utc = ZoneInfo("UTC")
    current = datetime(2026, 6, 1, 10, 0, 30, tzinfo=utc)

    def clock(tz: tzinfo) -> datetime:
        return current.astimezone(tz)

    results: list[JobResult] = []
    stop_event = asyncio.Event()
    bot = CronBot(cfg, now_fn=clock, on_result=results.append)

    runner_task = asyncio.create_task(bot.run_forever(stop_event=stop_event))
    await asyncio.sleep(0.04)

    current = current + timedelta(seconds=35)  # 10:01
    await asyncio.sleep(0.05)

    current = current + timedelta(minutes=1)  # 10:02 (concurrent with 10:01 run)
    await asyncio.sleep(0.05)

    stop_event.set()
    await runner_task  # Graceful shutdown waits for both running tasks

    assert len(results) == 2
    assert all(r.succeeded for r in results)
