from __future__ import annotations

import unicodedata

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import Panel, PanelTag, PasarGuardAdminTag, utc_now
from app.services.panel_manager import PanelChanged


class PanelTags:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def list(self) -> list[PanelTag]:
        async with self.sessions() as session:
            return list(await session.scalars(select(PanelTag).order_by(PanelTag.normalized_name, PanelTag.id)))

    async def get(self, tag_id: int) -> PanelTag | None:
        async with self.sessions() as session:
            return await session.get(PanelTag, tag_id)

    async def members(self, tag_id: int) -> list[tuple[Panel, frozenset[str] | None]]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(Panel, PasarGuardAdminTag.admin_id).outerjoin(PasarGuardAdminTag, and_(
                    PasarGuardAdminTag.panel_id == Panel.id, PasarGuardAdminTag.tag_id == tag_id,
                )).where(or_(
                    and_(Panel.panel_type == "sanaei", Panel.tag_id == tag_id),
                    and_(Panel.panel_type == "pasarguard", PasarGuardAdminTag.admin_id.is_not(None)),
                )).order_by(Panel.id, PasarGuardAdminTag.admin_id)
            )
            panels: dict[Panel, set[str]] = {}
            for panel, admin_id in rows:
                sources = panels.setdefault(panel, set())
                if admin_id is not None:
                    sources.add(str(admin_id))
        return [(panel, frozenset(ids) if panel.panel_type == "pasarguard" else None) for panel, ids in panels.items()]

    async def for_source(self, panel: Panel, source: str) -> PanelTag | None:
        if panel.panel_type == "sanaei" and source == "*":
            return await self.get(panel.tag_id) if panel.tag_id is not None else None
        if panel.panel_type != "pasarguard" or not source.isascii() or not source.isdecimal() or len(source) > 19:
            return None
        admin_id = int(source)
        if not 1 <= admin_id < 2**63:
            return None
        async with self.sessions() as session:
            return await session.scalar(
                select(PanelTag).join(PasarGuardAdminTag, PasarGuardAdminTag.tag_id == PanelTag.id).where(
                    PasarGuardAdminTag.panel_id == panel.id, PasarGuardAdminTag.admin_id == admin_id,
                )
            )

    async def admin_tags(self, panel_id: int) -> dict[int, PanelTag]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(PasarGuardAdminTag.admin_id, PanelTag)
                .join(PanelTag, PanelTag.id == PasarGuardAdminTag.tag_id)
                .where(PasarGuardAdminTag.panel_id == panel_id)
            )
            return {admin_id: tag for admin_id, tag in rows}

    async def set_admin_tag(self, panel: Panel, admin_id: int, tag_id: int | None) -> None:
        if type(admin_id) is not int or not 1 <= admin_id < 2**63:
            raise ValueError("شناسهٔ ادمین معتبر نیست.")
        async with self.sessions.begin() as session:
            revision = await session.execute(update(Panel).where(
                Panel.id == panel.id, Panel.panel_type == "pasarguard",
                Panel.created_at == panel.created_at, Panel.updated_at == panel.updated_at,
            ).values(updated_at=utc_now()))
            if not revision.rowcount:
                raise PanelChanged
            if tag_id is None:
                await session.execute(delete(PasarGuardAdminTag).where(
                    PasarGuardAdminTag.panel_id == panel.id, PasarGuardAdminTag.admin_id == admin_id,
                ))
                return
            if await session.get(PanelTag, tag_id) is None:
                raise ValueError("تگ انتخاب‌شده وجود ندارد.")
            statement = insert(PasarGuardAdminTag).values(panel_id=panel.id, admin_id=admin_id, tag_id=tag_id)
            await session.execute(statement.on_conflict_do_update(
                index_elements=[PasarGuardAdminTag.panel_id, PasarGuardAdminTag.admin_id], set_={"tag_id": tag_id},
            ))

    async def add(self, name: str) -> PanelTag:
        name = unicodedata.normalize("NFKC", name).strip()
        if not name or len(name) > 40 or len(name.splitlines()) != 1 or any(ord(char) < 32 for char in name):
            raise ValueError("نام تگ باید در یک خط و حداکثر ۴۰ نویسه باشد.")
        async with self.sessions.begin() as session:
            result = await session.execute(
                insert(PanelTag).values(name=name, normalized_name=name.casefold())
                .on_conflict_do_nothing(index_elements=[PanelTag.normalized_name]).returning(PanelTag)
            )
            tag = result.scalar_one_or_none()
            if tag is None:
                raise ValueError("تگی با این نام از قبل ثبت شده است.")
            return tag
