from collections.abc import Generator
from pathlib import Path

import pytest

from canban.backend.config import init_save_path
from canban.backend.store import CanbanStore


@pytest.fixture
def board_path(tmp_path: Path) -> Path:
    init_save_path(tmp_path)
    return tmp_path


@pytest.fixture
def store(board_path: Path) -> Generator[CanbanStore, None, None]:
    with CanbanStore(board_path) as board:
        yield board
