from dataclasses import dataclass

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Panel
from app.panels.urls import validate_panel_base_url
from app.services.security import CredentialCipher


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
    ) -> Panel:
        panel = Panel(
            name=name,
            panel_type=panel_type,
            panel_version=panel_version,
            base_url=validate_panel_base_url(base_url),
            encrypted_username=self.cipher.encrypt(credentials.username),
            encrypted_password=self.cipher.encrypt(credentials.password),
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
