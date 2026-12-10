from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import SecretStr


class PanelError(Exception):
    """A panel operation failed."""


class AuthenticationFailed(PanelError):
    pass


class TwoFactorRequired(AuthenticationFailed):
    pass


class PanelProtocolError(PanelError):
    pass


class PanelUnavailable(PanelError):
    pass


class PanelTimeout(PanelError):
    pass


class UnsafePanelAddress(PanelError):
    pass


class TrafficUnavailable(PanelError):
    pass


class UnsupportedCapability(PanelError):
    pass


class PanelHealth(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    AUTHENTICATION_FAILED = "authentication_failed"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


class PanelCapability(StrEnum):
    SERVER_STATS = "server_stats"
    OUTBOUND_TRAFFIC = "outbound_traffic"


@dataclass(frozen=True)
class ServerStats:
    cpu_percent: float
    memory_bytes: int
    memory_total_bytes: int
    uptime_seconds: int
    xray_state: str
    panel_version: str | None = None


@dataclass(frozen=True)
class OutboundTraffic:
    tag: str
    upload_bytes: int
    download_bytes: int
    total_bytes: int
    retrieved_at: datetime


class BasePanelAdapter(ABC):
    capabilities: frozenset[PanelCapability] = frozenset()

    @abstractmethod
    async def authenticate(self, *, two_factor_code: SecretStr | None = None) -> None:
        raise NotImplementedError

    @abstractmethod
    async def health_check(self) -> PanelHealth:
        raise NotImplementedError

    async def get_server_stats(self) -> ServerStats:
        raise UnsupportedCapability("آمار سرور در دسترس نیست.")

    async def get_outbounds(self) -> tuple[str, ...]:
        raise UnsupportedCapability("فهرست خروجی‌های دارای آمار در دسترس نیست.")

    async def get_outbound_traffic(self) -> tuple[OutboundTraffic, ...]:
        raise UnsupportedCapability("آمار خروجی‌های پنل در دسترس نیست.")

    async def get_users(self) -> tuple[object, ...]:
        raise UnsupportedCapability("فهرست کاربران در دسترس نیست.")

    async def get_admins(self) -> tuple[object, ...]:
        raise UnsupportedCapability("فهرست مدیران پنل در دسترس نیست.")

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    async def __aenter__(self) -> "BasePanelAdapter":
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback) -> None:
        await self.close()
