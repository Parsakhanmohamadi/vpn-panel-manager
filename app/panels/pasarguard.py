import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveInt, SecretStr, ValidationError

from app.panels.base import (
    AdminDirectory,
    AdminScope,
    AdminTraffic,
    AdminTrafficReport,
    AuthenticationFailed,
    BasePanelAdapter,
    PanelAdmin,
    PanelCapability,
    PanelHealth,
    PanelProtocolError,
    PanelTimeout,
    PanelUnavailable,
    UnsafePanelAddress,
    UnsupportedCapability,
)
from app.panels.http import PanelHTTPClient

_CURRENT = "api/admin"
_ADMINS = "api/admins"
_TOKEN = "api/admin/token"
_PAGE_SIZE = 100


class _Token(BaseModel):
    model_config = ConfigDict(strict=True)
    access_token: str
    token_type: str


class _Role(BaseModel):
    model_config = ConfigDict(strict=True)
    is_owner: bool = False


class _AdminRow(BaseModel):
    model_config = ConfigDict(strict=True)
    id: PositiveInt | None = None
    username: str
    status: str | None = None
    used_traffic: NonNegativeInt | None = None
    lifetime_used_traffic: NonNegativeInt | None = None
    role: _Role | None = None


class _AdminPage(BaseModel):
    model_config = ConfigDict(strict=True)
    admins: list[_AdminRow]
    total: NonNegativeInt


class _ListForbidden(Exception):
    """The protected listing route returned 403."""


class PasarGuardAdapter(BasePanelAdapter):
    capabilities = frozenset({PanelCapability.ADMINS, PanelCapability.ADMIN_TRAFFIC})

    def __init__(
        self,
        base_url: str,
        username: SecretStr,
        password: SecretStr,
        *,
        timeout: float = 10.0,
        allowed_private_networks: Sequence[str] = (),
        ca_file: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._username = username
        self._password = password
        self._token: SecretStr | None = None
        self._credentials_rejected = False
        self._lock = asyncio.Lock()
        self._client = PanelHTTPClient(
            base_url,
            timeout=timeout,
            allowed_private_networks=allowed_private_networks,
            ca_file=ca_file,
            transport=transport,
        )

    async def _login(self) -> SecretStr:
        if self._credentials_rejected:
            raise AuthenticationFailed("اطلاعات ورود پاسارگارد رد شده است.")
        self._client.cookies.clear()
        response = await self._client.request_panel(
            "POST",
            _TOKEN,
            data={"username": self._username.get_secret_value(), "password": self._password.get_secret_value()},
        )
        if response.status_code in {401, 403}:
            self._credentials_rejected = True
            raise AuthenticationFailed("اطلاعات ورود پاسارگارد رد شد یا حساب غیرفعال است.")
        if response.status_code != 200:
            raise PanelProtocolError("مسیر ورود پاسارگارد پاسخ معتبر برنگرداند.")
        try:
            token = _Token.model_validate(self._client.read_json(response))
        except ValidationError:
            raise PanelProtocolError("قالب توکن پاسارگارد معتبر نیست.") from None
        if (
            token.token_type.lower() != "bearer"
            or not token.access_token
            or any(not 33 <= ord(character) <= 126 for character in token.access_token)
        ):
            raise PanelProtocolError("قالب توکن پاسارگارد معتبر نیست.")
        self._token = SecretStr(token.access_token)
        return self._token

    async def _get_json(self, path: str, *, params: httpx.QueryParams | None = None) -> object:
        async with self._lock:
            for _ in range(2):
                token = self._token or await self._login()
                self._client.cookies.clear()
                response = await self._client.request_panel(
                    "GET", path, headers={"Authorization": f"Bearer {token.get_secret_value()}"}, params=params
                )
                if response.status_code != 401:
                    break
                self._token = None
            else:
                raise AuthenticationFailed("نشست پاسارگارد پذیرفته نشد.")

            if response.status_code == 403:
                if path == _ADMINS:
                    raise _ListForbidden
                raise AuthenticationFailed("دسترسی حساب جاری پاسارگارد تأیید نشد.")
            if response.status_code != 200:
                raise PanelProtocolError("مسیر درخواستی پاسارگارد پاسخ مورد انتظار را برنگرداند.")
            return self._client.read_json(response)

    async def _current(self) -> _AdminRow:
        payload = await self._get_json(_CURRENT)
        try:
            admin = _AdminRow.model_validate(payload)
        except ValidationError:
            raise PanelProtocolError("قالب حساب جاری پاسارگارد معتبر نیست.") from None
        if not admin.username.strip():
            raise PanelProtocolError("حساب جاری پاسارگارد نام کاربری معتبر ندارد.")
        return admin

    async def authenticate(self, *, two_factor_code: SecretStr | None = None) -> None:
        if two_factor_code is not None:
            raise UnsupportedCapability("ارسال کد دومرحله‌ای با روش ورود فعلی پاسارگارد پشتیبانی نمی‌شود.")
        await self._current()

    async def health_check(self) -> PanelHealth:
        try:
            await self.authenticate()
        except AuthenticationFailed:
            return PanelHealth.AUTHENTICATION_FAILED
        except PanelTimeout:
            return PanelHealth.TIMEOUT
        except PanelUnavailable:
            return PanelHealth.OFFLINE
        except (PanelProtocolError, UnsafePanelAddress):
            return PanelHealth.UNKNOWN
        return PanelHealth.ONLINE

    async def _list(self, ids: tuple[int, ...] | None) -> dict[int, AdminTraffic]:
        samples: dict[int, AdminTraffic] = {}
        offset = 0
        total: int | None = None
        filters = [("ids", str(admin_id)) for admin_id in ids] if ids is not None else []
        ids_set = set(ids) if ids is not None else None
        while total is None or offset < total:
            query = httpx.QueryParams(
                [("offset", str(offset)), ("limit", str(_PAGE_SIZE)), ("sort", "username"), *filters]
            )
            payload = await self._get_json(_ADMINS, params=query)
            retrieved_at = datetime.now(UTC)
            try:
                page = _AdminPage.model_validate(payload)
            except ValidationError:
                raise PanelProtocolError("قالب فهرست مدیران پاسارگارد معتبر نیست.") from None
            if total is None:
                total = page.total
            if (
                total != page.total
                or len(page.admins) > _PAGE_SIZE
                or offset + len(page.admins) > total
                or (offset < total and not page.admins)
                or (ids_set is not None and total > len(ids_set))
            ):
                raise PanelProtocolError("صفحه‌بندی فهرست مدیران پاسارگارد ناسازگار است.")
            for row in page.admins:
                admin_id = row.id
                if (
                    admin_id is None
                    or admin_id in samples
                    or not row.username.strip()
                    or (ids_set is not None and admin_id not in ids_set)
                ):
                    raise PanelProtocolError("شناسه یا نام کاربری مدیر پاسارگارد معتبر نیست.")
                samples[admin_id] = self._to_sample(row, admin_id, retrieved_at)
            offset += len(page.admins)
        return samples

    @staticmethod
    def _to_sample(row: _AdminRow, admin_id: int, retrieved_at: datetime) -> AdminTraffic:
        return AdminTraffic(PanelAdmin(admin_id, row.username, row.status), row.used_traffic, row.lifetime_used_traffic, retrieved_at)

    async def _read_admins(self, ids: tuple[int, ...] | None) -> tuple[dict[int, AdminTraffic], AdminScope]:
        current = await self._current()
        try:
            if ids is None:
                samples = await self._list(None)
            else:
                samples = {}
                for batch in batched(ids, _PAGE_SIZE):
                    samples.update(await self._list(batch))
        except _ListForbidden:
            current = await self._current()
            if current.id is not None and (ids is None or current.id in ids):
                sample = self._to_sample(current, current.id, datetime.now(UTC))
                return {current.id: sample}, AdminScope.CURRENT_ONLY
            return {}, AdminScope.CURRENT_ONLY
        scope = AdminScope.ALL if current.role is not None and current.role.is_owner else AdminScope.VISIBLE
        return samples, scope

    async def get_admins(self) -> AdminDirectory:
        samples, scope = await self._read_admins(None)
        return AdminDirectory(tuple(sample.admin for sample in samples.values()), scope)

    async def get_admin_traffic(self, admin_ids: Sequence[int]) -> AdminTrafficReport:
        if not admin_ids or any(type(admin_id) is not int or admin_id <= 0 for admin_id in admin_ids):
            raise ValueError("دست‌کم یک شناسهٔ عددی معتبر برای مدیر انتخاب کنید.")
        ids = tuple(dict.fromkeys(admin_ids))
        samples, scope = await self._read_admins(ids)
        return AdminTrafficReport(
            tuple(samples[admin_id] for admin_id in ids if admin_id in samples),
            tuple(admin_id for admin_id in ids if admin_id not in samples),
            scope,
        )

    async def reset_payment_counter(self, identifier: str) -> None:
        if not identifier.isascii() or not identifier.isdecimal() or not 1 <= int(identifier) < 2**63:
            raise ValueError("شناسهٔ ادمین انتخاب‌شده معتبر نیست.")
        async with self._lock:
            token = self._token or await self._login()
            self._client.cookies.clear()
            response = await self._client.request_panel(
                "POST", f"api/admin/by-id/{identifier}/reset",
                headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            )
            if response.status_code != 200:
                raise PanelProtocolError("پاسارگارد صفرسازی ادمین را تأیید نکرد.")
            try:
                admin = _AdminRow.model_validate(self._client.read_json(response))
            except ValidationError:
                raise PanelProtocolError("پاسخ صفرسازی ادمین معتبر نیست.") from None
            if admin.id != int(identifier) or admin.used_traffic != 0:
                raise PanelProtocolError("پاسخ پنل صفرسازی ادمین انتخاب‌شده را تأیید نکرد.")

    async def close(self) -> None:
        self._token = None
        await self._client.aclose()
