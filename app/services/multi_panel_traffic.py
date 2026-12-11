import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError

from app.database.models import Panel
from app.panels.base import AuthenticationFailed, PanelError, TrafficUnavailable, TwoFactorRequired, UnsupportedCapability
from app.services.panel_manager import PanelChanged
from app.services.security import CredentialProtectionError
from app.services.traffic_service import AdminUsage, OutboundReport, TrafficService, build_outbound_report


@dataclass(frozen=True)
class TrafficSelection:
    panel: Panel
    # None uses the panel's saved defaults. An explicit selection uses the database's source identifiers.
    sources: frozenset[str] | None = None


@dataclass(frozen=True)
class PanelTrafficResult:
    selection: TrafficSelection
    checked_at: datetime
    usage: OutboundReport | AdminUsage | None = None
    error: str | None = None
    needs_code: bool = False

    @property
    def total_bytes(self) -> int | None:
        return self.usage.total_bytes if self.usage is not None else None

    @property
    def complete(self) -> bool:
        if self.total_bytes is None:
            return False
        if isinstance(self.usage, OutboundReport):
            return not self.usage.missing
        return isinstance(self.usage, AdminUsage) and not self.usage.unavailable


@dataclass(frozen=True)
class MultiPanelReport:
    results: tuple[PanelTrafficResult, ...]
    generated_at: datetime

    @property
    def total_bytes(self) -> int | None:
        totals = [total for item in self.results if (total := item.total_bytes) is not None]
        return sum(totals) if totals else None

    @property
    def retryable(self) -> tuple[TrafficSelection, ...]:
        return tuple(result.selection for result in self.results if not result.complete)


class MultiPanelTrafficService:
    def __init__(self, traffic: TrafficService) -> None:
        self.traffic = traffic

    async def _read(self, selection: TrafficSelection, code: SecretStr | None) -> OutboundReport | AdminUsage:
        panel = selection.panel
        if panel.panel_type == "sanaei":
            snapshot = await self.traffic.read_outbounds(panel, code=code)
            selected = selection.sources
            if selected is None:
                selected = snapshot.defaults or snapshot.available
            return build_outbound_report(snapshot, selected)

        if panel.panel_type == "pasarguard":
            selected = selection.sources
            if selected is None:
                selected = await self.traffic.default_sources(panel, "admin")
            ids = frozenset(int(value) for value in selected if value.isascii() and value.isdecimal() and len(value) <= 19)
            if not selected:
                raise TrafficUnavailable("هیچ ادمینی انتخاب نشده است و پیش‌فرضی هم در دسترس نیست.")
            if len(ids) != len(selected) or 0 in ids:
                raise TrafficUnavailable("شناسه‌های ادمین معتبر نیستند. منابع پنل را دوباره انتخاب کنید.")
            return await self.traffic.read_admin_usage(panel, ids)

        raise UnsupportedCapability("این نوع پنل در گزارش ترکیبی پشتیبانی نمی‌شود.")

    async def _collect_one(self, selection: TrafficSelection, code: SecretStr | None) -> PanelTrafficResult:
        try:
            usage = await self._read(selection, code)
        except TwoFactorRequired as exc:
            return PanelTrafficResult(selection, datetime.now(UTC), error=str(exc), needs_code=True)
        except AuthenticationFailed as exc:
            await self.traffic.panels.report_error(f"پنل {selection.panel.id} — احراز هویت گزارش ترکیبی ناموفق بود.")
            return PanelTrafficResult(selection, datetime.now(UTC), error=str(exc), needs_code=code is not None)
        except PanelError as exc:
            error = str(exc)
        except PanelChanged:
            error = "پنل یا تنظیمات آن تغییر کرده است. پنل را دوباره انتخاب کنید."
        except (CredentialProtectionError, SQLAlchemyError):
            error = "خواندن اطلاعات محلی این پنل ممکن نشد."
        else:
            return PanelTrafficResult(selection, datetime.now(UTC), usage=usage)
        await self.traffic.panels.report_error(f"پنل {selection.panel.id} — خواندن آمار در گزارش ترکیبی ناموفق بود.")
        return PanelTrafficResult(selection, datetime.now(UTC), error=error)

    async def collect(
        self,
        selections: Sequence[TrafficSelection],
        *,
        codes: Mapping[int, SecretStr] | None = None,
    ) -> MultiPanelReport:
        unique = {}
        for selection in selections:
            unique.setdefault(selection.panel.id, selection)
        results = await asyncio.gather(*(
            self._collect_one(selection, codes.get(panel_id) if codes is not None else None)
            for panel_id, selection in unique.items()
        ))
        return MultiPanelReport(tuple(results), datetime.now(UTC))

    async def retry(
        self, report: MultiPanelReport, *, panel_id: int | None = None, code: SecretStr | None = None,
    ) -> MultiPanelReport:
        selections = tuple(
            selection for selection in report.retryable if panel_id is None or selection.panel.id == panel_id
        )
        if not selections:
            return report
        refreshed = await self.collect(
            selections, codes={panel_id: code} if panel_id is not None and code is not None else None
        )
        updated = {item.selection.panel.id: item for item in refreshed.results}
        return MultiPanelReport(
            tuple(updated.get(item.selection.panel.id, item) for item in report.results),
            refreshed.generated_at,
        )
