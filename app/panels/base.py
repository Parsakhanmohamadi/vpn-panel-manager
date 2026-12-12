from abc import ABC, abstractmethod
from collections.abc import Sequence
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
    ADMINS = "admins"
    ADMIN_TRAFFIC = "admin_traffic"


class AdminScope(StrEnum):
    ALL = "all"
    VISIBLE = "visible"
    CURRENT_ONLY = "current_only"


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


@dataclass(frozen=True)
class PanelAdmin:
    id: int
    username: str
    status: str | None = None


@dataclass(frozen=True)
class AdminDirectory:
    admins: tuple[PanelAdmin, ...]
    scope: AdminScope


@dataclass(frozen=True)
class AdminTraffic:
    admin: PanelAdmin
    used_bytes: int | None
    lifetime_used_bytes: int | None
    retrieved_at: datetime


@dataclass(frozen=True)
class AdminTrafficReport:
    samples: tuple[AdminTraffic, ...]
    missing_admin_ids: tuple[int, ...]
    scope: AdminScope


class BasePanelAdapter(ABC):
    capabilities: frozenset[PanelCapability] = frozenset()

    @abstractmethod
    async def authenticate(self, *, two_factor_code: SecretStr | None = None) -> None:
        raise NotImplementedError

    @abstractmethod
    async def health_check(self) -> PanelHealth:
        raise NotImplementedError

    async def download_backup(self) -> tuple[bytes, str]:
        raise UnsupportedCapability("دانلود پشتیبان برای این پنل در دسترس نیست.")

    async def reset_payment_counter(self, identifier: str) -> None:
        raise UnsupportedCapability("صفرسازی شمارنده برای این پنل در دسترس نیست.")

    async def get_server_stats(self) -> ServerStats:
        raise UnsupportedCapability("آمار سرور در دسترس نیست.")

    async def get_outbounds(self) -> tuple[str, ...]:
        raise UnsupportedCapability("فهرست خروجی‌های دارای آمار در دسترس نیست.")

    async def get_outbound_traffic(self) -> tuple[OutboundTraffic, ...]:
        raise UnsupportedCapability("آمار خروجی‌های پنل در دسترس نیست.")

    async def get_users(self) -> tuple[object, ...]:
        raise UnsupportedCapability("فهرست کاربران در دسترس نیست.")

    async def get_admins(self) -> AdminDirectory:
        raise UnsupportedCapability("فهرست مدیران پنل در دسترس نیست.")

    async def get_admin_traffic(self, admin_ids: Sequence[int]) -> AdminTrafficReport:
        raise UnsupportedCapability("آمار مصرف مدیران پنل در دسترس نیست.")

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    async def __aenter__(self) -> "BasePanelAdapter":
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback) -> None:
        await self.close()
