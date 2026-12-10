from enum import StrEnum
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class TrafficUnitMode(StrEnum):
    DECIMAL = "decimal"
    BINARY = "binary"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VPN_PANEL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    bot_token: SecretStr | None = None
    authorized_user_ids: Annotated[frozenset[PositiveInt], NoDecode] = frozenset()
    encryption_key_file: Path = Path("secrets/panel.key")
    private_networks: Annotated[tuple[str, ...], NoDecode] = ()
    ca_file: Path | None = None
    database_path: Path = Path("data/vpn-panel-manager.sqlite3")
    display_timezone: str = "UTC"
    traffic_unit_mode: TrafficUnitMode = TrafficUnitMode.DECIMAL
    monitoring_interval: PositiveInt = 60
    request_timeout: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    max_concurrent_requests: PositiveInt = 5
    failure_threshold: PositiveInt = 3
    notifications_enabled: bool = False

    @field_validator("display_timezone")
    @classmethod
    def validate_display_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError("Expected an IANA time zone name") from error
        return value

    @field_validator("bot_token", mode="before")
    @classmethod
    def normalize_bot_token(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("authorized_user_ids", mode="before")
    @classmethod
    def parse_authorized_user_ids(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if not value.strip():
            return frozenset()
        ids = [part.strip() for part in value.split(",")]
        if not all(part.isdecimal() for part in ids):
            raise ValueError("Expected comma-separated numeric Telegram user IDs")
        return [int(part) for part in ids]

    @field_validator("private_networks", mode="before")
    @classmethod
    def parse_private_networks(cls, value: object) -> object:
        return tuple(part.strip() for part in value.split(",") if part.strip()) if isinstance(value, str) else value

    @field_validator("ca_file", mode="before")
    @classmethod
    def parse_ca_file(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("database_path", "encryption_key_file", mode="before")
    @classmethod
    def validate_file_path(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Expected a file path")
        return value
