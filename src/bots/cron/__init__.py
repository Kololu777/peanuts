"""Cron-like scheduler microservice bot (Python standard library only)."""

from __future__ import annotations

from bots.cron.config import ConfigError, CronBotConfig, JobConfig, OverlapPolicy, load_config
from bots.cron.memory import JobMemoryPaths, JobMemoryStore
from bots.cron.outputs import OutputConfig, OutputDeliveryResult, OutputType, OutputWhen, build_event_payload
from bots.cron.runner import CronBot, JobResult
from bots.cron.schedule import CronExpression, CronParseError

__all__ = [
    "__version__",
    "ConfigError",
    "CronBot",
    "CronBotConfig",
    "CronExpression",
    "CronParseError",
    "JobConfig",
    "JobMemoryPaths",
    "JobMemoryStore",
    "JobResult",
    "OutputConfig",
    "OutputDeliveryResult",
    "OutputType",
    "OutputWhen",
    "OverlapPolicy",
    "build_event_payload",
    "load_config",
]

__version__ = "0.1.0"
