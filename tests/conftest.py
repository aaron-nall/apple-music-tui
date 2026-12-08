"""Shared pytest fixtures."""
from __future__ import annotations

from pathlib import Path

import pytest

from apple_music_tui import config as config_mod
from apple_music_tui.config import AppConfig
from apple_music_tui.library_cache import LibraryCache


@pytest.fixture
def cache(tmp_path: Path) -> LibraryCache:
    """An empty library cache in a temp directory."""
    return LibraryCache(db_path=tmp_path / "test.db")


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the config module (and the pydantic json source) at a temp file."""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setitem(AppConfig.model_config, "json_file", str(cfg_file))
    return cfg_file
