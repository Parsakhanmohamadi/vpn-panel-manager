import asyncio
from abc import abstractmethod
from collections.abc import Sequence
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, FiniteFloat, NonNegativeInt, SecretStr, TypeAdapter, ValidationError

from app.panels.base import (
    AuthenticationFailed,
    BasePanelAdapter,
    OutboundTraffic,
    PanelCapability,
    PanelHealth,
    PanelProtocolError,
    PanelTimeout,
    PanelUnavailable,
    ServerStats,
    TrafficUnavailable,
    TwoFactorRequired,
    UnsafePanelAddress,
)
from app.panels.transport import PanelTransport
from app.panels.urls import validate_panel_base_url

_STATUS = "panel/api/server/status"
_COOKIE_NAME = "3x-ui"


class _SessionExpired(AuthenticationFailed):
    pass


class _Memory(BaseModel):
    model_config = ConfigDict(strict=True)
    current: NonNegativeInt
    total: NonNegativeInt


class _Xray(BaseModel):
    state: Literal["running", "stop", "error"]


class _Status(BaseModel):
    model_config = ConfigDict(strict=True)
    cpu: FiniteFloat
    mem: _Memory
    uptime: NonNegativeInt
    xray: _Xray


class _OutboundRow(BaseModel):
    model_config = ConfigDict(strict=True)
    tag: str
    up: NonNegativeInt
    down: NonNegativeInt
    total: NonNegativeInt | None = None


_OUTBOUND_ROWS = TypeAdapter(list[_OutboundRow])


class SanaeiAdapter(BasePanelAdapter):
    traffic_path: str
    status_404_can_expire_session = False
    can_refresh_session = True
    capabilities = frozenset({PanelCapability.SERVER_STATS, PanelCapability.OUTBOUND_TRAFFIC})

    def __init__(
        self,
        base_url: str,
        username: SecretStr | None,
        password: SecretStr | None,
        *,
        timeout: float = 10.0,
        allowed_private_networks: Sequence[str] = (),
        ca_file: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be finite and positive")
        self.base_url = httpx.URL(validate_panel_base_url(base_url))
        raw_path = self.base_url.raw_path
        self._base_path = raw_path if raw_path.endswith(b"/") else raw_path + b"/"
        self._username = username
        self._password = password
        self._lock = asyncio.Lock()
        self._authenticated = False
        self._status_route_verified = False
        self._password_rejected = False
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            transport=PanelTransport(
                origin=self.base_url,
                timeout=timeout,
                allowed_private_networks=allowed_private_networks,
                ca_file=ca_file,
                transport=transport,
            ),
        )

    async def _read_json(
        self,
        method: str,
        path: str,
        *,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        protected: bool = False,
    ) -> dict[str, Any]:
        url = self.base_url.copy_with(raw_path=self._base_path + path.encode("ascii"))
        try:
            response = await self._client.request(method, url, data=form, headers=headers)
        except httpx.TimeoutException:
            raise PanelTimeout("پنل در مهلت مقرر پاسخ نداد.") from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise PanelUnavailable("ارتباط با پنل برقرار نشد.") from None
        except httpx.DecodingError:
            raise PanelProtocolError("رمزگشایی پاسخ پنل انجام نشد.") from None
        status = response.status_code
        if protected and status == 401 and not self.can_refresh_session:
            self._authenticated = False
            raise AuthenticationFailed("توکن API پنل رد شد.")
        expired_status = (
            status == 404
            and path == _STATUS
            and self.status_404_can_expire_session
            and self._status_route_verified
        )
        if protected and (status == 401 or expired_status):
            raise _SessionExpired("نشست پنل منقضی شده یا معتبر نیست.")
        if status >= 500 or status == 429:
            raise PanelUnavailable("پنل فعلاً در دسترس نیست.")
        if status != 200:
            raise PanelProtocolError("کد پاسخ پنل با قرارداد نسخهٔ انتخاب‌شده مطابقت ندارد.")
        try:
            result = response.json()
        except (ValueError, UnicodeError):
            raise PanelProtocolError("پاسخ JSON پنل معتبر نیست.") from None
        if not isinstance(result, dict) or type(result.get("success")) is not bool:
            raise PanelProtocolError("قالب پاسخ پنل معتبر نیست.")
        return result

    async def _read_object(self, path: str) -> object:
        result = await self._read_json("GET", path, protected=True)
        if not result["success"]:
            raise PanelProtocolError("پنل نتوانست اطلاعات درخواست‌شده را ارائه کند.")
        return result.get("obj")

    def _parse_stats(self, value: object) -> ServerStats:
        try:
            result = _Status.model_validate(value)
        except ValidationError:
            raise PanelProtocolError("ساختار آمار سرور معتبر نیست.") from None
        return ServerStats(result.cpu, result.mem.current, result.mem.total, result.uptime, result.xray.state)

    async def _login(self, two_factor_code: SecretStr | None) -> ServerStats:
        if self._password_rejected:
            raise AuthenticationFailed("نام کاربری یا رمز پنل رد شده است.")
        self._client.cookies.clear()
        await self._establish_session(two_factor_code)
        stats = self._parse_stats(await self._read_object(_STATUS))
        self._status_route_verified = True
        self._authenticated = True
        return stats

    @abstractmethod
    async def _establish_session(self, two_factor_code: SecretStr | None) -> None:
        raise NotImplementedError

    def _has_session_cookie(self) -> bool:
        return any(cookie.name == _COOKIE_NAME and cookie.value for cookie in self._client.cookies.jar)

    async def _login_with_password(
        self, two_factor_code: SecretStr | None, *, headers: dict[str, str] | None = None
    ) -> None:
        if self._username is None or self._password is None:
            raise AuthenticationFailed("نام کاربری و رمز پنل لازم است.")
        result = await self._read_json("POST", "getTwoFactorEnable", headers=headers)
        two_factor_enabled = result.get("obj")
        if not result["success"] or type(two_factor_enabled) is not bool:
            raise PanelProtocolError("وضعیت ورود دومرحله‌ای پنل مشخص نیست.")
        form = {
            "username": self._username.get_secret_value(),
            "password": self._password.get_secret_value(),
        }
        if two_factor_enabled:
            code = two_factor_code.get_secret_value() if two_factor_code is not None else ""
            if len(code) != 6 or not code.isascii() or not code.isdecimal():
                raise TwoFactorRequired("کد شش‌رقمی ورود دومرحله‌ای پنل لازم است.")
            form["twoFactorCode"] = code

        result = await self._read_json("POST", "login", form=form, headers=headers)
        if not result["success"]:
            self._password_rejected = not two_factor_enabled
            raise AuthenticationFailed("اطلاعات ورود پنل رد شد.")
        if not self._has_session_cookie():
            raise AuthenticationFailed("پنل کوکی نشست معتبر صادر نکرد.")

    async def _read(self, path: str, *, two_factor_code: SecretStr | None = None) -> object:
        async with self._lock:
            if not self._authenticated:
                stats = await self._login(two_factor_code)
                if path == _STATUS:
                    return stats
            try:
                return await self._read_object(path)
            except _SessionExpired:
                self._authenticated = False
                stats = await self._login(two_factor_code)
                if path == _STATUS:
                    return stats
                try:
                    return await self._read_object(path)
                except _SessionExpired:
                    self._authenticated = False
                    raise

    async def authenticate(self, *, two_factor_code: SecretStr | None = None) -> None:
        result = await self._read(_STATUS, two_factor_code=two_factor_code)
        if not isinstance(result, ServerStats):
            self._parse_stats(result)

    async def get_server_stats(self) -> ServerStats:
        result = await self._read(_STATUS)
        return result if isinstance(result, ServerStats) else self._parse_stats(result)

    async def health_check(self) -> PanelHealth:
        try:
            await self.get_server_stats()
        except AuthenticationFailed:
            return PanelHealth.AUTHENTICATION_FAILED
        except PanelTimeout:
            return PanelHealth.TIMEOUT
        except PanelUnavailable:
            return PanelHealth.OFFLINE
        except (PanelProtocolError, UnsafePanelAddress):
            return PanelHealth.UNKNOWN
        return PanelHealth.ONLINE

    async def get_outbound_traffic(self) -> tuple[OutboundTraffic, ...]:
        result = await self._read(self.traffic_path)
        if result is None or result == []:
            raise TrafficUnavailable("آمار خروجی‌های پنل موجود نیست.")
        try:
            rows = _OUTBOUND_ROWS.validate_python(result, strict=True)
        except ValidationError:
            raise PanelProtocolError("ساختار آمار خروجی‌های پنل معتبر نیست.") from None
        retrieved_at = datetime.now(UTC)
        seen: set[str] = set()
        samples: list[OutboundTraffic] = []
        for row in rows:
            total = row.up + row.down
            if not row.tag.strip() or row.tag in seen or (row.total is not None and row.total != total):
                raise PanelProtocolError("شناسه یا مجموع آمار خروجی پنل معتبر نیست.")
            seen.add(row.tag)
            samples.append(OutboundTraffic(row.tag, row.up, row.down, total, retrieved_at))
        return tuple(samples)

    async def get_outbounds(self) -> tuple[str, ...]:
        return tuple(sample.tag for sample in await self.get_outbound_traffic())

    async def close(self) -> None:
        await self._client.aclose()
