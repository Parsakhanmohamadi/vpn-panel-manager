from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, PositiveInt, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    @field_validator("database_path", mode="before")
    @classmethod
    def validate_database_path(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Expected a database file path")
        return value
