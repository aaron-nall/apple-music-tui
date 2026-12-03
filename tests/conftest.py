"""Shared pytest fixtures."""
from __future__ import annotations

from pathlib import Path

import pytest

from apple_music_tui.library_cache import LibraryCache


@pytest.fixture
def cache(tmp_path: Path) -> LibraryCache:
    """An empty library cache in a temp directory."""
    return LibraryCache(db_path=tmp_path / "test.db")
