import unicodedata

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.models import PanelTag


class PanelTags:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def list(self) -> list[PanelTag]:
        async with self.sessions() as session:
            return list(await session.scalars(select(PanelTag).order_by(PanelTag.normalized_name, PanelTag.id)))

    async def get(self, tag_id: int) -> PanelTag | None:
        async with self.sessions() as session:
            return await session.get(PanelTag, tag_id)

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
