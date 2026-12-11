import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import httpx
from pydantic import SecretStr

from app.panels.base import PanelProtocolError, ServerStats
from app.panels.sanaei import SanaeiAdapter

_VERSION = "3.4.2"
_CSRF_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class Sanaei342Adapter(SanaeiAdapter):
    traffic_path = "panel/api/xray/getOutboundsTraffic"

    def __init__(
        self,
        base_url: str,
        username: SecretStr | None = None,
        password: SecretStr | None = None,
        *,
        api_token: SecretStr | None = None,
        timeout: float = 10.0,
        allowed_private_networks: Sequence[str] = (),
        ca_file: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.can_refresh_session = api_token is None
        token = None
        if api_token is None:
            if username is None or password is None:
                raise ValueError("نام کاربری و رمز پنل یا توکن API لازم است.")
        else:
            if username is not None or password is not None:
                raise ValueError("برای هر Adapter فقط یک روش احراز هویت انتخاب کنید.")
            token = api_token.get_secret_value()
            if not token or any(not 33 <= ord(character) <= 126 for character in token):
                raise ValueError("قالب توکن API پنل معتبر نیست.")

        super().__init__(
            base_url,
            username,
            password,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
            transport=transport,
        )
        if token is not None:
            self._client.headers["Authorization"] = f"Bearer {token}"

    async def _establish_session(self, two_factor_code: SecretStr | None) -> None:
        if not self.can_refresh_session:
            return

        csrf = await self._read_json("GET", "csrf-token")
        token = csrf.get("obj")
        if (
            not csrf["success"]
            or not isinstance(token, str)
            or not _CSRF_TOKEN.fullmatch(token)
            or not self._has_session_cookie()
        ):
            raise PanelProtocolError("توکن CSRF یا نشست اولیهٔ پنل معتبر نیست.")
        await self._login_with_password(two_factor_code, headers={"X-CSRF-Token": token})
        self._payment_headers = {"X-CSRF-Token": token}

    async def _read_object(self, path: str) -> object:
        if not self.can_refresh_session:
            self._client.cookies.clear()
        return await super()._read_object(path)

    def _parse_stats(self, value: object) -> ServerStats:
        if not isinstance(value, dict) or value.get("panelVersion") not in (_VERSION, f"v{_VERSION}"):
            self._authenticated = False
            raise PanelProtocolError("نسخهٔ اعلام‌شدهٔ پنل با نسخهٔ انتخاب‌شدهٔ ۳.۴.۲ مطابقت ندارد.")
        return replace(super()._parse_stats(value), panel_version=_VERSION)
