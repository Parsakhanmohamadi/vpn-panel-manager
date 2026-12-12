import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import Panel, PanelTag, PasarGuardAdminTag
from app.database.repositories.panels import PanelCredentials, PanelRepository
from app.panels.base import (
    AuthenticationFailed, BasePanelAdapter, PanelHealth, PanelProtocolError, PanelTimeout, PanelUnavailable,
    TrafficUnavailable, TwoFactorRequired, UnsafePanelAddress, UnsupportedCapability,
)
from app.panels.factory import create_panel_adapter
from app.services.security import CredentialCipher, CredentialProtectionError

PANEL_KINDS = {
    "s2": ("sanaei", "2", "ثنایی نسخهٔ ۲"),
    "s3": ("sanaei", "3", "ثنایی نسخهٔ ۳"),
    "pg": ("pasarguard", "auto", "پاسارگارد"),
}
STATUS_TEXT = {
    PanelHealth.ONLINE: "🟢 آنلاین",
    PanelHealth.OFFLINE: "🔴 آفلاین",
    PanelHealth.AUTHENTICATION_FAILED: "🔐 خطای احراز هویت",
    PanelHealth.TIMEOUT: "⏳ عدم دریافت پاسخ",
    PanelHealth.UNKNOWN: "⚪ وضعیت نامشخص",
}


class PanelChanged(Exception):
    """The selected panel was deleted or its settings changed."""


@dataclass(frozen=True)
class Connection:
    panel_type: str
    panel_version: str
    base_url: str
    credentials: PanelCredentials


@dataclass(frozen=True)
class PanelInput:
    name: str
    connection: Connection
    tariffs: tuple[int, int, int]
    tag_id: int | None = None


@dataclass(frozen=True)
class EditSnapshot:
    panel: Panel
    data: PanelInput
    sources: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class ConnectionCheck:
    connection: Connection
    status: PanelHealth
    checked_at: datetime
    error: str | None = None
    needs_2fa: bool = False
    valid_sources: frozenset[tuple[str, str]] = frozenset()


class PanelManager:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: CredentialCipher,
        *,
        timeout: float = 10,
        concurrency: int = 5,
        allowed_private_networks: Sequence[str] = (),
        ca_file: Path | None = None,
        adapter_factory: Callable[..., BasePanelAdapter] = create_panel_adapter,
    ) -> None:
        self.sessions = sessions
        self.cipher = cipher
        self.timeout = timeout
        self.allowed_private_networks = allowed_private_networks
        self.ca_file = ca_file
        self.adapter_factory = adapter_factory
        self.check_slots = asyncio.Semaphore(concurrency)
        self.error_reporter: Callable[[str], Awaitable[None]] | None = None

    async def report_error(self, description: str) -> None:
        if self.error_reporter is not None:
            await self.error_reporter(description)

    async def page(self, page: int, size: int) -> tuple[list[Panel], int, int]:
        async with self.sessions() as session:
            repo = PanelRepository(session, self.cipher)
            total = await repo.count()
            page = max(0, min(page, (total - 1) // size))
            return await repo.list(offset=page * size, limit=size), total, page

    async def list_panels(self, *, tag_id: int | None = None) -> list[Panel]:
        async with self.sessions() as session:
            return await PanelRepository(session, self.cipher).list(tag_id=tag_id)

    async def panel(self, panel_id: int) -> tuple[Panel, tuple[int, int, int]]:
        async with self.sessions() as session:
            repo = PanelRepository(session, self.cipher)
            panel = await repo.get(panel_id)
            if panel is None:
                raise PanelChanged
            return panel, await repo.tariffs(panel_id)

    async def edit_snapshot(self, panel_id: int) -> EditSnapshot:
        async with self.sessions() as session:
            repo = PanelRepository(session, self.cipher)
            panel = await repo.get(panel_id)
            credentials = await repo.get_credentials(panel_id)
            if panel is None or credentials is None:
                raise PanelChanged
            connection = Connection(panel.panel_type, panel.panel_version, panel.base_url, credentials)
            return EditSnapshot(panel, PanelInput(panel.name, connection, await repo.tariffs(panel_id), panel.tag_id if panel.panel_type == "sanaei" else None),
                                await repo.sources(panel_id))

    def make_adapter(self, connection: Connection) -> BasePanelAdapter:
        return self.adapter_factory(
            connection.panel_type, connection.panel_version, connection.base_url,
            connection.credentials.username, connection.credentials.password,
            timeout=self.timeout, allowed_private_networks=self.allowed_private_networks, ca_file=self.ca_file,
        )

    @asynccontextmanager
    async def open_adapter(
        self, connection: Connection, *, adapter: BasePanelAdapter | None = None,
    ) -> AsyncIterator[BasePanelAdapter]:
        async with self.check_slots:
            async with (nullcontext(adapter) if adapter is not None else self.make_adapter(connection)) as selected:
                yield selected

    async def check(
        self,
        connection: Connection,
        *,
        sources: frozenset[tuple[str, str]] = frozenset(),
        code: SecretStr | None = None,
        adapter: BasePanelAdapter | None = None,
        panel_id: int | None = None,
    ) -> ConnectionCheck:
        status = PanelHealth.UNKNOWN
        error = None
        needs_2fa = False
        valid = frozenset()
        try:
            async with self.open_adapter(connection, adapter=adapter) as active:
                await active.authenticate(two_factor_code=code)
                expected_type = "admin" if connection.panel_type == "pasarguard" else "outbound"
                if any(source_type == expected_type for source_type, _ in sources):
                    try:
                        if expected_type == "admin":
                            directory = await active.get_admins()
                            identifiers = {str(admin.id) for admin in directory.admins}
                        else:
                            identifiers = set(await active.get_outbounds())
                    except TrafficUnavailable:
                        identifiers = set()
                    valid = frozenset((expected_type, identifier) for identifier in identifiers) & sources
                status = PanelHealth.ONLINE
        except TwoFactorRequired as exc:
            status, error, needs_2fa = PanelHealth.AUTHENTICATION_FAILED, str(exc), True
        except AuthenticationFailed as exc:
            status, error = PanelHealth.AUTHENTICATION_FAILED, str(exc)
        except PanelTimeout as exc:
            status, error = PanelHealth.TIMEOUT, str(exc)
        except PanelUnavailable as exc:
            status, error = PanelHealth.OFFLINE, str(exc)
        except PanelProtocolError as exc:
            error = f"پاسخ API با نوع یا نسخهٔ انتخاب‌شدهٔ پنل سازگار نیست. آدرس و گزینهٔ پنل را بررسی کنید.\n{exc}"
        except (UnsafePanelAddress, UnsupportedCapability) as exc:
            error = str(exc)
        except (OSError, ValueError):
            error = "آدرس یا تنظیمات امنیتی اتصال معتبر نیست."
        checked_at = datetime.now(UTC)
        if status is not PanelHealth.ONLINE and not needs_2fa:
            target = f"پنل {panel_id}" if panel_id is not None else "تنظیمات پیشنهادی پنل"
            await self.report_error(f"{target} — بررسی اتصال: {STATUS_TEXT[status]}")
        return ConnectionCheck(connection, status, checked_at, error, needs_2fa, valid)

    async def save(
        self, draft: PanelInput, check: ConnectionCheck | None, *, original: EditSnapshot | None = None
    ) -> int:
        connection = draft.connection
        tag_id = draft.tag_id if connection.panel_type == "sanaei" else None
        changed = original is None or connection != original.data.connection
        if changed and (check is None or check.status is not PanelHealth.ONLINE or check.connection != connection):
            raise ValueError("پیش از ذخیره، اتصال تنظیمات جدید باید تأیید شود.")
        async with self.sessions.begin() as session:
            repo = PanelRepository(session, self.cipher)
            if tag_id is not None and await session.get(PanelTag, tag_id) is None:
                raise ValueError("تگ انتخاب‌شده در دسترس نیست.")
            if original is None:
                panel = await repo.add(
                    name=draft.name, panel_type=connection.panel_type, panel_version=connection.panel_version,
                    base_url=connection.base_url, credentials=connection.credentials, tag_id=tag_id,
                )
            else:
                panel = original.panel
                values = {}
                if changed:
                    values = repo.connection_values(
                        connection.panel_type, connection.panel_version, connection.base_url, connection.credentials
                    )
                    assert check is not None
                    values.update(status=check.status.value, last_checked_at=check.checked_at,
                                  last_online_at=check.checked_at, last_error=None)
                if not await repo.update_settings(panel, name=draft.name, connection=values, tag_id=tag_id):
                    raise PanelChanged
                if changed:
                    await repo.reset_monitor(panel.id)
                if (original.data.connection.panel_type, original.data.connection.base_url) != (
                    connection.panel_type, connection.base_url,
                ):
                    await session.execute(delete(PasarGuardAdminTag).where(PasarGuardAdminTag.panel_id == panel.id))
                if changed and original.sources:
                    assert check is not None
                    await repo.keep_sources(panel.id, check.valid_sources)
            if original is None:
                assert check is not None
                panel.status = check.status.value
                panel.last_checked_at = panel.last_online_at = check.checked_at
            await repo.set_tariffs(panel.id, draft.tariffs)
        return panel.id

    async def delete(self, panel: Panel) -> None:
        async with self.sessions.begin() as session:
            if not await PanelRepository(session, self.cipher).delete(panel):
                raise PanelChanged

    async def check_saved(
        self, panel_id: int, *, code: SecretStr | None = None, expected_connection: Connection | None = None
    ) -> ConnectionCheck:
        original = await self.edit_snapshot(panel_id)
        if expected_connection is not None and original.data.connection != expected_connection:
            raise PanelChanged
        result = await self.check(original.data.connection, code=code, panel_id=panel_id)
        async with self.sessions.begin() as session:
            changed = await PanelRepository(session, self.cipher).update_check(
                original.panel, status=result.status.value, checked_at=result.checked_at, error=result.error
            )
            if not changed:
                raise PanelChanged
        return result

    async def refresh_all(self) -> Counter[PanelHealth]:
        panels = await self.list_panels()

        async def refresh(panel: Panel) -> PanelHealth:
            try:
                return (await self.check_saved(panel.id)).status
            except (PanelChanged, CredentialProtectionError, SQLAlchemyError):
                await self.report_error(f"پنل {panel.id} — نتیجهٔ تست گروهی اتصال در دسترس نیست.")
                return PanelHealth.UNKNOWN

        return Counter(await asyncio.gather(*(refresh(panel) for panel in panels)))

    async def status_counts(self) -> Counter[PanelHealth]:
        return Counter(PanelHealth(panel.status) for panel in await self.list_panels())
