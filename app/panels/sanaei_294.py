from pydantic import SecretStr

from app.panels.sanaei import PanelRouteUnavailable, SanaeiAdapter


class Sanaei294Adapter(SanaeiAdapter):
    traffic_path = "panel/xray/getOutboundsTraffic"
    status_404_can_expire_session = True
    _legacy_login = False

    def _use_legacy_server(self) -> None:
        self.status_path = "server/status"
        self.status_method = "POST"
        self.backup_path = "server/getDb"

    async def _read_status(self) -> object:
        try:
            return await super()._read_status()
        except PanelRouteUnavailable:
            if self.status_method != "GET" or self._status_route_verified:
                raise
            self._use_legacy_server()
            return await super()._read_status()

    async def _establish_session(self, two_factor_code: SecretStr | None) -> None:
        if self._legacy_login:
            await self._login_with_password(two_factor_code, legacy=True)
            return
        try:
            await self._login_with_password(two_factor_code)
        except PanelRouteUnavailable as exc:
            if exc.path != "getTwoFactorEnable":
                raise
            self._legacy_login = True
            self.session_cookie_names = frozenset({"3x-ui", "session"})
            self._use_legacy_server()
            await self._login_with_password(two_factor_code, legacy=True)
