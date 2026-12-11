import re
from collections.abc import Sequence
from pathlib import Path

from pydantic import SecretStr

from app.panels.base import BasePanelAdapter, UnsupportedCapability
from app.panels.pasarguard import PasarGuardAdapter
from app.panels.sanaei_294 import Sanaei294Adapter
from app.panels.sanaei_342 import Sanaei342Adapter


def sanaei_major(version: str) -> str | None:
    match = re.fullmatch(r"[vV]?([0-9]+)(?:\.[0-9]+)*(?:[-+][0-9A-Za-z.-]+)?", version.strip())
    return match[1] if match else None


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
    major = sanaei_major(panel_version) if panel_type == "sanaei" else None
    if major == "3":
        return Sanaei342Adapter(
            base_url,
            username,
            password,
            api_token=api_token,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
        )
    if major == "2":
        if api_token is not None:
            raise UnsupportedCapability("ثنایی نسخهٔ ۲ برای خواندن آمار خروجی به نام کاربری و رمز نیاز دارد.")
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
    if panel_type == "pasarguard":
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
    raise UnsupportedCapability("این نوع پنل یا شمارهٔ اصلی نسخه پشتیبانی نمی‌شود.")
