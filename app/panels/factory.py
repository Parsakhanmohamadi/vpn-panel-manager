from collections.abc import Sequence
from pathlib import Path

from pydantic import SecretStr

from app.panels.base import BasePanelAdapter, UnsupportedCapability
from app.panels.pasarguard import PasarGuardAdapter
from app.panels.sanaei_294 import Sanaei294Adapter
from app.panels.sanaei_342 import Sanaei342Adapter


def create_panel_adapter(
    panel_type: str,
    panel_version: str,
    base_url: str,
    username: SecretStr | None = None,
    password: SecretStr | None = None,
    *,
    api_token: SecretStr | None = None,
    timeout: float = 10.0,
    allowed_private_networks: Sequence[str] = (),
    ca_file: Path | None = None,
) -> BasePanelAdapter:
    version = panel_version.removeprefix("v")
    if panel_type == "sanaei" and version == "3.4.2":
        return Sanaei342Adapter(
            base_url,
            username,
            password,
            api_token=api_token,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
        )
    if panel_type == "sanaei" and version == "2.9.4":
        if api_token is not None:
            raise UnsupportedCapability("ثنایی ۲.۹.۴ برای خواندن آمار خروجی به نام کاربری و رمز نیاز دارد.")
        if username is None or password is None:
            raise ValueError("نام کاربری و رمز پنل لازم است.")
        return Sanaei294Adapter(
            base_url,
            username,
            password,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
        )
    if panel_type == "pasarguard" and version == "5.6.0":
        if api_token is not None:
            raise UnsupportedCapability("ورود پاسارگارد در این Adapter با نام کاربری و رمز انجام می‌شود.")
        if username is None or password is None:
            raise ValueError("نام کاربری و رمز پنل لازم است.")
        return PasarGuardAdapter(
            base_url,
            username,
            password,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
        )
    raise UnsupportedCapability("Adapter این نوع یا نسخهٔ پنل هنوز آماده نیست.")
