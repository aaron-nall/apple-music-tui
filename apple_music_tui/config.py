from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar, Tuple, Type

from pydantic import ValidationError
from pydantic_settings import BaseSettings, JsonConfigSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

CONFIG_DIR = Path.home() / ".config" / "apple-music-tui"
CONFIG_FILE = CONFIG_DIR / "config.json"


class AppConfig(BaseSettings):
    theme: str = "textual-dark"
    # Path to a gpg-encrypted file: line 1 username, line 2 password. When
    # unset, the SiriusXM provider isn't registered at all.
    siriusxm_credentials_file: str | None = None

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


def load_config() -> AppConfig:
    try:
        return AppConfig()
    except (json.JSONDecodeError, ValidationError, OSError):
        return AppConfig.model_construct(theme="textual-dark")
