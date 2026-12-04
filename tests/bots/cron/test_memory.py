"""Tests for per-job persistent memory, run-log rotation, reset, and orphan cleanup."""

from __future__ import annotations

import asyncio
import shutil
import sys
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from bots.cron.config import parse_config_dict
from bots.cron.memory import JobMemoryStore
from bots.cron.runner import CronBot, JobResult


def _make_result(job_name: str, when: datetime, *, stdout: str = "ok\n", rc: int = 0) -> JobResult:
    return JobResult(
        job_name=job_name,
        scheduled_for=when,
        started_at=when,
        finished_at=when + timedelta(seconds=1),
        returncode=rc,
        stdout=stdout,
        stderr="",
    )


def test_memory_layout_and_rotation(tmp_path: Path) -> None:
    store = JobMemoryStore(tmp_path / "memory", max_run_logs=2)
    paths = store.prepare_job("daily-digest")

    assert paths.root == tmp_path / "memory" / "daily-digest"
    assert paths.memory_file == paths.root / "MEMORY.md"
    assert paths.latest_file == paths.root / "latest.md"
    assert paths.runs_dir == paths.root / "runs"
    assert paths.memory_file.is_file()

    # Existing MEMORY.md content must be preserved across prepare_job calls
    paths.memory_file.write_text("# Memory\nremember this\n", encoding="utf-8")
    store.prepare_job("daily-digest")
    assert paths.memory_file.read_text(encoding="utf-8") == "# Memory\nremember this\n"

    tz = ZoneInfo("Asia/Tokyo")
    t1 = datetime(2026, 12, 4, 9, 0, 0, tzinfo=tz)
    t2 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=tz)
    t3 = datetime(2026, 12, 4, 11, 0, 0, tzinfo=tz)

    r1 = store.record_run("daily-digest", _make_result("daily-digest", t1, stdout="run-1\n"))
    r2 = store.record_run("daily-digest", _make_result("daily-digest", t2, stdout="run-2\n"))
    r3 = store.record_run("daily-digest", _make_result("daily-digest", t3, stdout="```py\nprint(3)\n```\n"))

    assert not r1.exists()  # Rotated out because max_run_logs=2
    assert r2.is_file()
    assert r3.is_file()
    assert r3.name == "2026-12-04T11-00-00.md"

    latest = paths.latest_file.read_text(encoding="utf-8")
    assert "````text" in latest  # Nested triple backticks safely fenced
    assert "print(3)" in latest


def test_same_second_runs_do_not_collide(tmp_path: Path) -> None:
    store = JobMemoryStore(tmp_path / "memory", max_run_logs=0)
    when = datetime(2026, 12, 4, 9, 0, 0, tzinfo=ZoneInfo("UTC"))
    p1 = store.record_run("fast", _make_result("fast", when, stdout="first\n"))
    p2 = store.record_run("fast", _make_result("fast", when, stdout="second\n"))
    assert p1.name == "2026-12-04T09-00-00.md"
    assert p2.name == "2026-12-04T09-00-00-2.md"
    assert p1.is_file() and p2.is_file()


def test_manual_memory_deletion_is_normal_fresh_start(tmp_path: Path) -> None:
    store = JobMemoryStore(tmp_path / "memory")
    paths = store.prepare_job("agent-job")
    paths.memory_file.write_text("old stale context", encoding="utf-8")

    # User deletes only MEMORY.md -> recreated cleanly on next run
    paths.memory_file.unlink()
    store.prepare_job("agent-job")
    assert paths.memory_file.is_file()
    assert "old stale context" not in paths.memory_file.read_text(encoding="utf-8")

    # User deletes entire memory/<job-name> directory -> recreated cleanly on next run
    shutil.rmtree(paths.root)
    assert not paths.root.exists()
    store.prepare_job("agent-job")
    assert paths.memory_file.is_file()
    assert paths.runs_dir.is_dir()


def test_clean_orphans_and_single_job(tmp_path: Path) -> None:
    base = tmp_path / "memory"
    store = JobMemoryStore(base)
    store.prepare_job("keep-me")
    store.prepare_job("removed-job")
    (base / ".keep-hidden").mkdir(parents=True)
    (base / "README.txt").write_text("user note", encoding="utf-8")

    # Dry run lists orphan without deleting
    dry = store.clean_orphans({"keep-me"}, dry_run=True)
    assert dry == [base / "removed-job"]
    assert (base / "removed-job").is_dir()

    # Actual clean deletes only removed-job, leaving keep-me, hidden dir, and regular files untouched
    removed = store.clean_orphans({"keep-me"}, dry_run=False)
    assert removed == [base / "removed-job"]
    assert not (base / "removed-job").exists()
    assert (base / "keep-me").is_dir()
    assert (base / ".keep-hidden").is_dir()
    assert (base / "README.txt").is_file()

    # clean_job on existing vs already-deleted job
    assert store.clean_job("keep-me") is True
    assert not (base / "keep-me").exists()
    assert store.clean_job("keep-me") is False


async def test_runner_memory_persistence_reset_and_placeholders(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    script = (
        "import os, pathlib; "
        "p = pathlib.Path(os.environ['CRON_BOT_MEMORY_FILE']); "
        "prev = p.read_text(); "
        "print('dict_ok', {'k': 1}, 'arg_path', os.sys.argv[1]); "
        "print('had_prev', 'saved-marker' in prev); "
        "p.write_text(prev + 'saved-marker\\n')"
    )
    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "memory_dir": str(mem_dir),
            "max_run_logs": 5,
            "jobs": [
                {
                    "name": "stateful-agent",
                    "schedule": "* * * * *",
                    "command": [sys.executable, "-c", script, "{memory_file}"],
                }
            ],
        }
    )

    bot = CronBot(cfg)
    job = cfg.jobs[0]

    # Run #1: fresh memory
    res1 = await bot.run_job(job)
    assert res1.succeeded is True
    assert "had_prev False" in res1.stdout
    assert str(mem_dir / "stateful-agent" / "MEMORY.md") in res1.stdout
    assert res1.run_log_path is not None and res1.run_log_path.is_file()
    assert (mem_dir / "stateful-agent" / "latest.md").is_file()

    # Run #2: sees memory written in Run #1
    res2 = await bot.run_job(job)
    assert res2.succeeded is True
    assert "had_prev True" in res2.stdout

    # User deletes job memory directory manually ("didn't want previous memory")
    shutil.rmtree(mem_dir / "stateful-agent")

    # Run #3: succeeds normally as a clean fresh start
    res3 = await bot.run_job(job)
    assert res3.succeeded is True
    assert "had_prev False" in res3.stdout
    assert (mem_dir / "stateful-agent" / "MEMORY.md").is_file()
    assert (mem_dir / "stateful-agent" / "latest.md").is_file()


async def test_runner_auto_cleans_orphan_memory_on_startup(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memory"
    (mem_dir / "deleted-job").mkdir(parents=True)
    (mem_dir / "deleted-job" / "MEMORY.md").write_text("stale", encoding="utf-8")
    (mem_dir / "active-job").mkdir(parents=True)
    (mem_dir / "active-job" / "MEMORY.md").write_text("keep", encoding="utf-8")

    cfg = parse_config_dict(
        {
            "timezone": "UTC",
            "tick_seconds": 0.02,
            "memory_dir": str(mem_dir),
            "clean_orphan_memory": True,
            "jobs": [
                {
                    "name": "active-job",
                    "schedule": "0 0 1 1 *",
                    "command": ["echo", "hi"],
                }
            ],
        }
    )

    def clock(tz: tzinfo) -> datetime:
        return datetime(2026, 6, 1, 12, 0, tzinfo=tz)

    stop_event = asyncio.Event()
    bot = CronBot(cfg, now_fn=clock)
    task = asyncio.create_task(bot.run_forever(stop_event=stop_event))
    await asyncio.sleep(0.05)
    stop_event.set()
    await task

    assert not (mem_dir / "deleted-job").exists()
    assert (mem_dir / "active-job" / "MEMORY.md").read_text(encoding="utf-8") == "keep"
