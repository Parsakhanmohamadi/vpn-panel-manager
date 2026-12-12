from datetime import UTC, datetime

import pytest

from app.database.models import Panel
from app.panels.base import AdminScope, AdminTraffic, AdminTrafficReport, OutboundTraffic, PanelAdmin, PanelProtocolError
from app.services.traffic_service import OutboundSnapshot, build_admin_usage, build_outbound_report, format_bytes


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1_000_000_000, "0.93 GB"),
        (1024**3, "1.00 GB"),
        (1024**4, "1,024.00 GB"),
        (1, "<0.01 GB"),
        (0, "0.00 GB"),
        (1024**3 + 1024**3 // 100, "1.01 GB"),
    ],
)
def test_byte_formatting_matches_dashboard_gigabytes(value, expected):
    assert format_bytes(value) == expected


def test_reports_sum_raw_integers_once_and_keep_missing_distinct_from_zero():
    now = datetime.now(UTC)
    value = 2**53 + 1
    snapshot = OutboundSnapshot(
        Panel(id=1, name="Panel"),
        (OutboundTraffic("large", value, 0, value, now),
         OutboundTraffic("other", 0, 10, 10, now),
         OutboundTraffic("zero", 0, 0, 0, now),
         OutboundTraffic("direct", 20, 0, 20, now)),
        frozenset(),
    )
    report = build_outbound_report(snapshot, frozenset({"large", "other", "gone"}))
    assert report.total_bytes == value + 10
    assert report.missing == frozenset({"gone"})
    assert build_outbound_report(snapshot, frozenset({"zero", "gone"})).total_bytes == 0
    assert build_outbound_report(snapshot, frozenset({"gone"})).total_bytes is None


def test_admin_usage_uses_only_unique_current_byte_counters():
    now = datetime.now(UTC)
    large_value = 2**53 + 1
    large = AdminTraffic(PanelAdmin(1, "reseller"), large_value, large_value * 3, now)
    zero = AdminTraffic(PanelAdmin(2, "idle"), 0, 100, now)
    missing_counter = AdminTraffic(PanelAdmin(3, "unknown"), None, 1000, now)
    report = AdminTrafficReport((large, zero, missing_counter), (4,), AdminScope.VISIBLE)
    result = build_admin_usage(report, frozenset({1, 2, 3, 4}))
    assert result.total_bytes == large_value
    assert result.unavailable == 2

    duplicated = AdminTrafficReport((large, large), (), AdminScope.ALL)
    with pytest.raises(PanelProtocolError):
        build_admin_usage(duplicated, frozenset({1}))

    with pytest.raises(PanelProtocolError):
        build_admin_usage(report, frozenset({1}))

    only_missing = AdminTrafficReport((missing_counter,), (), AdminScope.CURRENT_ONLY)
    assert build_admin_usage(only_missing, frozenset({3})).total_bytes is None
