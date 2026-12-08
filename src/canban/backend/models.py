"""Board views shared by the embedded store and HTTP server."""

from dataclasses import dataclass

from canban.backend.config import CanbanConfig, StageConfig
from canban.backend.kernel import CardRecord


@dataclass(frozen=True)
class StageStatus(StageConfig):
    active_count: int = 0


@dataclass(frozen=True)
class BoardSnapshot:
    config: CanbanConfig
    stages: list[StageStatus]
    cards: list[CardRecord]
    latest_seq: int
