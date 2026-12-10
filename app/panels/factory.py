from collections.abc import Sequence
from pathlib import Path

from pydantic import SecretStr

from app.panels.base import BasePanelAdapter, UnsupportedCapability
from app.panels.sanaei_294 import Sanaei294Adapter


def create_panel_adapter(
    panel_type: str,
    panel_version: str,
    base_url: str,
    username: SecretStr,
    password: SecretStr,
    *,
    timeout: float = 10.0,
    allowed_private_networks: Sequence[str] = (),
    ca_file: Path | None = None,
) -> BasePanelAdapter:
    if panel_type != "sanaei" or panel_version.removeprefix("v") != "2.9.4":
        raise UnsupportedCapability("Adapter این نوع یا نسخهٔ پنل هنوز آماده نیست.")
    return Sanaei294Adapter(
        base_url,
        username,
        password,
        timeout=timeout,
        allowed_private_networks=allowed_private_networks,
        ca_file=ca_file,
    )
