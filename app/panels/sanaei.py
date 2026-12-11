import asyncio
from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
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
from app.panels.http import PanelHTTPClient

class _SessionExpired(AuthenticationFailed):
    pass


class PanelRouteUnavailable(PanelProtocolError):
    def __init__(self, path: str) -> None:
        super().__init__("مسیر لازم در API پنل پیدا نشد. آدرس و نسخهٔ انتخاب‌شده را بررسی کنید.")
        self.path = path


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
    legacy_traffic_path: str | None = None
    status_path = "panel/api/server/status"
    status_method = "GET"
    backup_path = "panel/api/server/getDb"
    session_cookie_names = frozenset({"3x-ui"})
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
        self._username = username
        self._password = password
        self._lock = asyncio.Lock()
        self._authenticated = False
        self._status_route_verified = False
        self._traffic_route_verified = False
        self._password_rejected = False
        self._payment_headers: dict[str, str] = {}
        self._client = PanelHTTPClient(
            base_url,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
            transport=transport,
        )
        self.base_url = self._client.panel_url
        self._client.headers["X-Requested-With"] = "XMLHttpRequest"

    async def _read_json(
        self,
        method: str,
        path: str,
        *,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        protected: bool = False,
    ) -> dict[str, Any]:
        response = await self._client.request_panel(method, path, data=form, headers=headers)
        status = response.status_code
        if protected and status == 401 and not self.can_refresh_session:
            self._authenticated = False
            raise AuthenticationFailed("توکن API پنل رد شد.")
        expired_status = (
            status == 404
            and path == self.status_path
            and self.status_404_can_expire_session
            and self._status_route_verified
        )
        if protected and (status == 401 or expired_status):
            raise _SessionExpired("نشست پنل منقضی شده یا معتبر نیست.")
        if status in {404, 405}:
            raise PanelRouteUnavailable(path)
        if status != 200:
            raise PanelProtocolError("کد پاسخ پنل با قرارداد نسخهٔ انتخاب‌شده مطابقت ندارد.")
        result = self._client.read_json(response)
        if not isinstance(result, dict) or type(result.get("success")) is not bool:
            raise PanelProtocolError("قالب پاسخ پنل معتبر نیست.")
        return result

    async def _read_object(self, path: str) -> object:
        method = self.status_method if path == self.status_path else "GET"
        result = await self._read_json(method, path, protected=True)
        if not result["success"]:
            raise PanelProtocolError("پنل نتوانست اطلاعات درخواست‌شده را ارائه کند.")
        return result.get("obj")

    def _parse_stats(self, value: object) -> ServerStats:
        try:
            result = _Status.model_validate(value)
        except ValidationError:
            raise PanelProtocolError("ساختار آمار سرور معتبر نیست.") from None
        stats = ServerStats(result.cpu, result.mem.current, result.mem.total, result.uptime, result.xray.state)
        version = value.get("panelVersion") if isinstance(value, dict) else None
        return replace(stats, panel_version=version.removeprefix("v")) if isinstance(version, str) and version else stats

    async def _read_status(self) -> object:
        return await self._read_object(self.status_path)

    async def _login(self, two_factor_code: SecretStr | None) -> ServerStats:
        if self._password_rejected:
            raise AuthenticationFailed("نام کاربری یا رمز پنل رد شده است.")
        self._client.cookies.clear()
        await self._establish_session(two_factor_code)
        stats = self._parse_stats(await self._read_status())
        self._status_route_verified = True
        self._authenticated = True
        return stats

    @abstractmethod
    async def _establish_session(self, two_factor_code: SecretStr | None) -> None:
        raise NotImplementedError

    def _has_session_cookie(self) -> bool:
        return any(cookie.name in self.session_cookie_names and cookie.value for cookie in self._client.cookies.jar)

    async def _login_with_password(
        self, two_factor_code: SecretStr | None, *, headers: dict[str, str] | None = None, legacy: bool = False
    ) -> None:
        if self._username is None or self._password is None:
            raise AuthenticationFailed("نام کاربری و رمز پنل لازم است.")
        probe = "getSecretStatus" if legacy else "getTwoFactorEnable"
        result = await self._read_json("POST", probe, headers=headers)
        protected = result.get("obj")
        if not result["success"] or type(protected) is not bool:
            raise PanelProtocolError("وضعیت امنیتی ورود پنل مشخص نیست.")
        if legacy and protected:
            raise PanelProtocolError("این نسخهٔ قدیمی ثنایی برای ورود به کلمهٔ امنیتی جداگانه نیاز دارد.")
        two_factor_enabled = protected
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

    async def _read(self, path: str | None = None, *, two_factor_code: SecretStr | None = None) -> object:
        async with self._lock:
            if not self._authenticated:
                stats = await self._login(two_factor_code)
                if path is None:
                    return stats
            try:
                return await self._read_object(path or self.status_path)
            except _SessionExpired:
                self._authenticated = False
                stats = await self._login(two_factor_code)
                if path is None:
                    return stats
                try:
                    return await self._read_object(path)
                except _SessionExpired:
                    self._authenticated = False
                    raise

    async def authenticate(self, *, two_factor_code: SecretStr | None = None) -> None:
        result = await self._read(two_factor_code=two_factor_code)
        if not isinstance(result, ServerStats):
            self._parse_stats(result)

    async def get_server_stats(self) -> ServerStats:
        result = await self._read()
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
        path = self.traffic_path
        try:
            result = await self._read(path)
        except PanelRouteUnavailable as exc:
            alternate = self.legacy_traffic_path
            if exc.path != path or alternate is None or path == alternate:
                raise
            if not self.can_refresh_session:
                raise PanelProtocolError("این نسخه برای آمار اوت‌باند به ورود با حساب پنل نیاز دارد.") from None
            result = await self._read(alternate)
            path = alternate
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
        self.traffic_path = path
        self._traffic_route_verified = True
        return tuple(samples)

    async def get_outbounds(self) -> tuple[str, ...]:
        return tuple(sample.tag for sample in await self.get_outbound_traffic())

    async def download_backup(self) -> tuple[bytes, str]:
        async with self._lock:
            if not self._authenticated:
                await self._login(None)
            data = await self._client.download_panel_file(self.backup_path, max_bytes=45 * 1024 * 1024)
        if len(data) >= 100 and data.startswith(b"SQLite format 3\x00"):
            return data, "db"
        if len(data) >= 25 and data.startswith(b"PGDMP"):
            return data, "dump"
        raise PanelProtocolError("قالب فایل پشتیبان ثنایی معتبر نیست.")

    async def reset_payment_counter(self, identifier: str) -> None:
        if not identifier.strip() or identifier == "-alltags-":
            raise ValueError("فقط شناسهٔ یک خروجی مشخص قابل ریست است.")
        if self.legacy_traffic_path is not None and not self._traffic_route_verified:
            await self.get_outbound_traffic()
        async with self._lock:
            if not self._authenticated:
                await self._login(None)
            path = self.traffic_path.removesuffix("getOutboundsTraffic") + "resetOutboundsTraffic"
            result = await self._read_json(
                "POST", path, form={"tag": identifier}, headers=self._payment_headers, protected=True,
            )
            if not result["success"]:
                raise PanelProtocolError("پنل صفرسازی خروجی را تأیید نکرد.")

    async def close(self) -> None:
        await self._client.aclose()
