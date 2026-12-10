from pydantic import SecretStr

from app.panels.sanaei import SanaeiAdapter


class Sanaei294Adapter(SanaeiAdapter):
    traffic_path = "panel/xray/getOutboundsTraffic"
    status_404_can_expire_session = True

    async def _establish_session(self, two_factor_code: SecretStr | None) -> None:
        await self._login_with_password(two_factor_code)
