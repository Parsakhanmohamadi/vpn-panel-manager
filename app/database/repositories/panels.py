from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from pydantic import SecretStr
from sqlalchemy import and_, delete, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Panel, PanelMonitorState, PasarGuardAdminTag, Tariff, TrafficSource, utc_now
from app.panels.urls import validate_panel_base_url
from app.services.security import CredentialCipher

TARIFF_NAMES = ("تعرفه اول", "تعرفه دوم", "تعرفه سوم")


@dataclass(frozen=True)
class PanelCredentials:
    username: SecretStr
    password: SecretStr


class PanelRepository:
    def __init__(self, session: AsyncSession, cipher: CredentialCipher) -> None:
        self.session = session
        self.cipher = cipher

    async def add(
        self,
        *,
        name: str,
        panel_type: str,
        panel_version: str,
        base_url: str,
        credentials: PanelCredentials,
        tag_id: int | None = None,
    ) -> Panel:
        panel = Panel(
            name=name, tag_id=tag_id if panel_type == "sanaei" else None,
            **self.connection_values(panel_type, panel_version, base_url, credentials),
        )
        self.session.add(panel)
        await self.session.flush()
        return panel

    async def get_credentials(self, panel_id: int) -> PanelCredentials | None:
        result = await self.session.execute(
            select(Panel.encrypted_username, Panel.encrypted_password).where(Panel.id == panel_id)
        )
        row = result.one_or_none()
        if row is None:
            return None
        return PanelCredentials(self.cipher.decrypt(row.encrypted_username), self.cipher.decrypt(row.encrypted_password))

    async def get(self, panel_id: int) -> Panel | None:
        return await self.session.get(Panel, panel_id)

    async def count(self) -> int:
        return await self.session.scalar(select(func.count()).select_from(Panel)) or 0

    async def list(self, *, offset: int = 0, limit: int | None = None, tag_id: int | None = None) -> list[Panel]:
        query = select(Panel).order_by(Panel.id).offset(offset).limit(limit)
        if tag_id is not None:
            admin_member = select(PasarGuardAdminTag.panel_id).where(
                PasarGuardAdminTag.panel_id == Panel.id, PasarGuardAdminTag.tag_id == tag_id,
            ).exists()
            query = query.where(or_(
                and_(Panel.panel_type == "sanaei", Panel.tag_id == tag_id),
                and_(Panel.panel_type == "pasarguard", admin_member),
            ))
        return list(await self.session.scalars(query))

    async def tariffs(self, panel_id: int) -> tuple[int, int, int]:
        records = await self.session.scalars(select(Tariff).where(Tariff.panel_id == panel_id))
        prices = [0, 0, 0]
        for record in records:
            prices[record.tariff_number - 1] = record.price_per_gb if record.is_enabled else 0
        return prices[0], prices[1], prices[2]

    async def set_tariffs(self, panel_id: int, values: tuple[int, int, int]) -> None:
        records = await self.session.scalars(select(Tariff).where(Tariff.panel_id == panel_id))
        existing = {record.tariff_number: record for record in records}
        for number, (price, default_name) in enumerate(zip(values, TARIFF_NAMES, strict=True), start=1):
            record = existing.get(number)
            if record is None:
                record = Tariff(panel_id=panel_id, tariff_number=number, tariff_name=default_name)
                self.session.add(record)
            record.price_per_gb = price
            record.is_enabled = price > 0

    async def update_tariff(
        self, panel: Panel, number: int, *, name: str | None = None, price: int | None = None,
    ) -> bool:
        result = await self.session.execute(update(Panel).where(self._revision(panel)).values(updated_at=utc_now()))
        if not result.rowcount:
            return False
        record = await self.session.scalar(select(Tariff).where(
            Tariff.panel_id == panel.id, Tariff.tariff_number == number,
        ))
        if record is None:
            record = Tariff(
                panel_id=panel.id, tariff_number=number, tariff_name=TARIFF_NAMES[number - 1],
                price_per_gb=0, is_enabled=False,
            )
            self.session.add(record)
        if name is not None:
            record.tariff_name = name
        if price is not None:
            record.price_per_gb = price
            record.is_enabled = price > 0
        return True

    async def sources(self, panel_id: int) -> frozenset[tuple[str, str]]:
        rows = await self.session.execute(
            select(TrafficSource.source_type, TrafficSource.source_identifier).where(TrafficSource.panel_id == panel_id)
        )
        return frozenset((row.source_type, row.source_identifier) for row in rows)

    async def enabled_sources(self, panel_id: int, source_type: str) -> frozenset[str]:
        values = await self.session.scalars(select(TrafficSource.source_identifier).where(
            TrafficSource.panel_id == panel_id,
            TrafficSource.source_type == source_type,
            TrafficSource.is_enabled.is_(True),
        ))
        return frozenset(values)

    async def set_default_sources(self, panel: Panel, source_type: str, labels: Mapping[str, str]) -> bool:
        result = await self.session.execute(update(Panel).where(self._revision(panel)).values(updated_at=utc_now()))
        if not result.rowcount:
            return False
        await self.session.execute(delete(TrafficSource).where(
            TrafficSource.panel_id == panel.id, TrafficSource.source_type == source_type
        ))
        self.session.add_all(
            TrafficSource(panel_id=panel.id, source_type=source_type, source_identifier=identifier,
                          source_display_name=label, is_enabled=True)
            for identifier, label in sorted(labels.items())
        )
        return True

    async def keep_sources(self, panel_id: int, valid: frozenset[tuple[str, str]]) -> None:
        query = delete(TrafficSource).where(TrafficSource.panel_id == panel_id)
        if valid:
            query = query.where(tuple_(TrafficSource.source_type, TrafficSource.source_identifier).not_in(valid))
        await self.session.execute(query)

    async def update_settings(self, panel: Panel, *, name: str, connection: dict, tag_id: int | None) -> bool:
        panel_type = connection.get("panel_type", panel.panel_type)
        result = await self.session.execute(update(Panel).where(self._revision(panel)).values(
            name=name, tag_id=tag_id if panel_type == "sanaei" else None, **connection,
        ))
        return bool(result.rowcount)

    async def reset_monitor(self, panel_id: int) -> None:
        await self.session.execute(delete(PanelMonitorState).where(PanelMonitorState.panel_id == panel_id))

    async def delete(self, panel: Panel) -> bool:
        result = await self.session.execute(delete(Panel).where(self._revision(panel)))
        return bool(result.rowcount)

    async def update_check(self, panel: Panel, *, status: str, checked_at: datetime, error: str | None) -> bool:
        values = {
            "status": status, "last_checked_at": checked_at, "last_error": error, "updated_at": Panel.updated_at
        }
        if status == "online":
            values["last_online_at"] = checked_at
        result = await self.session.execute(
            update(Panel)
            .where(self._revision(panel), or_(Panel.last_checked_at.is_(None), Panel.last_checked_at <= checked_at))
            .values(**values)
        )
        return bool(result.rowcount)

    def connection_values(
        self, panel_type: str, panel_version: str, base_url: str, credentials: PanelCredentials
    ) -> dict:
        return {
            "panel_type": panel_type,
            "panel_version": panel_version,
            "base_url": validate_panel_base_url(base_url),
            "encrypted_username": self.cipher.encrypt(credentials.username),
            "encrypted_password": self.cipher.encrypt(credentials.password),
        }

    @staticmethod
    def _revision(panel: Panel):
        return and_(Panel.id == panel.id, Panel.created_at == panel.created_at, Panel.updated_at == panel.updated_at)
