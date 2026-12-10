from decimal import Decimal

import pytest

from app.config import TrafficUnitMode
from app.database.models import Panel
from app.services.pricing import (
    PanelConsumption, RatedPanel, TariffRate, active_tariff_numbers,
    calculate_charge, format_tomans, parse_tariff_price, price_report,
)


@pytest.mark.parametrize(
    ("text", "expected"), [(" ۱۲۵۰۰ ", 12500), ("15000", 15000), ("٢٥", 25), ("۰", 0), (str(2**63 - 1), 2**63 - 1)],
)
def test_tariff_price_accepts_nonnegative_integer_tomans(text, expected):
    assert parse_tariff_price(text) == expected


@pytest.mark.parametrize("text", ["", "-1", "1.5", "۱٬۰۰۰", str(2**63)])
def test_invalid_tariff_price_is_rejected(text):
    with pytest.raises(ValueError):
        parse_tariff_price(text)


def test_decimal_charges_keep_exact_large_and_fractional_amounts():
    assert calculate_charge(1_500_000_000, 2000, TrafficUnitMode.DECIMAL) == Decimal(3000)
    assert calculate_charge(1024**3, 1500, TrafficUnitMode.BINARY) == Decimal(1500)
    assert calculate_charge(1, 1, TrafficUnitMode.BINARY) == Decimal("0.000000000931322574615478515625")
    assert calculate_charge((2**64 - 1) * 10**9, 2**63 - 1, TrafficUnitMode.DECIMAL) == Decimal(
        (2**64 - 1) * (2**63 - 1)
    )
    assert format_tomans(Decimal("1.5")) == "2 تومان"
    assert format_tomans(Decimal("0.49")) == "کمتر از ۱ تومان"
    assert format_tomans(Decimal(0)) == "0 تومان"


def test_invoice_rounds_after_adding_exact_panel_charges():
    rate = TariffRate(1, "Example", 1)
    panels = [
        RatedPanel(PanelConsumption(Panel(id=index, name=f"Panel {index}"), 490_000_000, True), (rate,))
        for index in (1, 2)
    ]
    invoice = price_report(panels, 1, TrafficUnitMode.DECIMAL)
    assert [line.amount for line in invoice.lines] == [Decimal("0.49"), Decimal("0.49")]
    assert invoice.total == Decimal("0.98")
    assert format_tomans(invoice.total) == "1 تومان"


def test_each_tariff_uses_its_own_panel_price_and_keeps_incomplete_costs_distinct():
    def item(index, volume, complete, prices, reason=None):
        reading = PanelConsumption(Panel(id=index, name=f"Panel {index}"), volume, complete, reason)
        return RatedPanel(reading, tuple(TariffRate(n, f"Rate {n}", price) for n, price in enumerate(prices, 1)))

    panels = (
        item(1, 100 * 10**9, True, (2000, 1000, None)),
        item(2, 200 * 10**9, True, (1500, None, 3000)),
        item(3, None, False, (1300, None, None), "پنل موقتاً در دسترس نیست."),
        item(4, 0, False, (None, 42, None)),
    )
    assert active_tariff_numbers(panels) == (1, 2, 3)
    first, second, third = (price_report(panels, n, TrafficUnitMode.DECIMAL) for n in (1, 2, 3))
    assert [line.amount for line in first.lines] == [Decimal(200_000), Decimal(300_000), None, None]
    assert first.total == Decimal(500_000) and first.incomplete
    assert "در دسترس نیست" in first.lines[2].reason
    assert "فعال نیست" in first.lines[3].reason
    assert second.total == Decimal(100_000) and second.lines[3].amount == Decimal(0)
    assert third.total == Decimal(600_000) and third.incomplete
    assert price_report((panels[2],), 1, TrafficUnitMode.DECIMAL).total is None
