"""Tests for AppConfig persistence."""
from __future__ import annotations

from pathlib import Path

import json

from apple_music_tui.config import AppConfig, edit_config, load_config


class TestLoadConfig:
    def test_missing_file_uses_defaults(self, config_file: Path) -> None:
        config = load_config()
        assert config.theme == "textual-dark"

    def test_corrupt_json_falls_back_to_defaults(self, config_file: Path) -> None:
        config_file.write_text("{not valid json", encoding="utf-8")
        config = load_config()
        assert config.theme == "textual-dark"

    def test_save_load_roundtrip(self, config_file: Path) -> None:
        config = load_config()
        config.theme = "amber-terminal"
        config.save()
        assert config_file.exists()
        assert load_config().theme == "amber-terminal"


class TestFavorites:
    def test_toggle_appends_then_removes(self) -> None:
        config = AppConfig.model_construct()
        config.toggle_favorite("c", "a")
        config.toggle_favorite("c", "b")
        assert config.favorites == {"c": ["a", "b"]}
        config.toggle_favorite("c", "a")
        assert config.favorites == {"c": ["b"]}
        config.toggle_favorite("c", "b")
        assert config.favorites == {}  # no empty lists left behind

    def test_edit_saves_on_top_of_external_changes(self, config_file: Path) -> None:
        config_file.write_text(json.dumps({"theme": "amber-terminal"}), encoding="utf-8")
        config = load_config()
        # Edited by hand while the app runs:
        config_file.write_text(
            json.dumps({"theme": "amber-terminal", "siriusxm_credentials_file": "/x/auth"}), encoding="utf-8"
        )
        config, saved = edit_config(config, lambda c: c.toggle_favorite("siriusxm.channels", "Classic Vinyl"))
        assert saved
        on_disk = json.loads(config_file.read_text(encoding="utf-8"))
        assert on_disk["siriusxm_credentials_file"] == "/x/auth"
        assert on_disk["favorites"] == {"siriusxm.channels": ["Classic Vinyl"]}
        assert config.siriusxm_credentials_file == "/x/auth"

    def test_unreadable_file_is_never_overwritten(self, config_file: Path) -> None:
        config_file.write_text("{not valid json", encoding="utf-8")
        config = load_config()
        config, saved = edit_config(config, lambda c: c.toggle_favorite("c", "a"))
        assert not saved
        assert config.favorites == {"c": ["a"]}  # still applies for this session
        assert config_file.read_text(encoding="utf-8") == "{not valid json"

    def test_file_broken_after_start_is_not_overwritten(self, config_file: Path) -> None:
        config = load_config()
        config_file.write_text('{"theme": ', encoding="utf-8")
        _config, saved = edit_config(config, lambda c: setattr(c, "theme", "amber-terminal"))
        assert not saved
        assert config_file.read_text(encoding="utf-8") == '{"theme": '
