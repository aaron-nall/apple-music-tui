from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, ClassVar, Tuple, Type

from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings, JsonConfigSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

CONFIG_DIR = Path.home() / ".config" / "apple-music-tui"
CONFIG_FILE = CONFIG_DIR / "config.json"


class AppConfig(BaseSettings):
    theme: str = "textual-dark"
    # Path to a gpg-encrypted file: line 1 username, line 2 password. When
    # unset, the SiriusXM provider isn't registered at all.
    siriusxm_credentials_file: str | None = None
    # Favorite item names per collection id (e.g. "siriusxm.channels"), in the
    # order they're pinned to the top of that tab.
    favorites: dict[str, list[str]] = Field(default_factory=dict)

    model_config: ClassVar[SettingsConfigDict] = SettingsConfigDict(
        env_prefix="APPLE_MUSIC_TUI_",
        json_file=str(CONFIG_FILE),
        json_file_encoding="utf-8",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: Type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, env_settings, JsonConfigSettingsSource(settings_cls))

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    def toggle_favorite(self, collection_id: str, name: str) -> None:
        """Add ``name`` to a collection's favorites (at the end), or remove it."""
        names = self.favorites.setdefault(collection_id, [])
        if name in names:
            names.remove(name)
        else:
            names.append(name)
        if not names:
            del self.favorites[collection_id]


_READ_ERRORS = (json.JSONDecodeError, ValidationError, OSError)


def load_config() -> AppConfig:
    try:
        return AppConfig()
    except _READ_ERRORS:
        return AppConfig.model_construct(theme="textual-dark")


def edit_config(current: AppConfig, change: Callable[[AppConfig], None]) -> tuple[AppConfig, bool]:
    """Apply ``change`` to the config file as it is now, and save it.

    The file is re-read first so edits made while the app runs aren't lost.
    Nothing is written if the file can't be read (it would be replaced by
    defaults); the change then applies in memory only.

    Returns:
        The config to use from now on, and whether it was saved.
    """
    try:
        fresh = AppConfig()
    except _READ_ERRORS:
        change(current)
        return current, False
    change(fresh)
    fresh.save()
    return fresh, True
