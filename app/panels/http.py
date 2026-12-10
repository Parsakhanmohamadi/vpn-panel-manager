from collections.abc import Sequence
from math import isfinite
from pathlib import Path

import httpx

from app.panels.base import PanelProtocolError, PanelTimeout, PanelUnavailable
from app.panels.transport import PanelTransport
from app.panels.urls import validate_panel_base_url


class PanelHTTPClient(httpx.AsyncClient):
    """Client bound to one panel origin and its configured base path."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float,
        allowed_private_networks: Sequence[str],
        ca_file: Path | None,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be finite and positive")
        self.panel_url = httpx.URL(validate_panel_base_url(base_url))
        raw_path = self.panel_url.raw_path
        self._panel_path = raw_path if raw_path.endswith(b"/") else raw_path + b"/"
        super().__init__(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept": "application/json"},
            transport=PanelTransport(
                origin=self.panel_url,
                timeout=timeout,
                allowed_private_networks=allowed_private_networks,
                ca_file=ca_file,
                transport=transport,
            ),
        )

    async def request_panel(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        params: httpx.QueryParams | None = None,
    ) -> httpx.Response:
        url = self.panel_url.copy_with(raw_path=self._panel_path + path.encode("ascii"))
        try:
            response = await self.request(method, url, data=data, headers=headers, params=params)
        except httpx.TimeoutException:
            raise PanelTimeout("پنل در مهلت مقرر پاسخ نداد.") from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise PanelUnavailable("ارتباط با پنل برقرار نشد.") from None
        except httpx.DecodingError:
            raise PanelProtocolError("رمزگشایی پاسخ پنل انجام نشد.") from None
        if response.status_code >= 500 or response.status_code == 429:
            raise PanelUnavailable("پنل فعلاً در دسترس نیست.")
        return response

    @staticmethod
    def read_json(response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError:
            raise PanelProtocolError("پاسخ JSON پنل معتبر نیست.") from None
