"""Tests for hourly RCE export/deposit valuation (issue #12)."""

from decimal import Decimal

import pytest

from custom_components.energa_mobile.adapters.pse.models import MarketPriceRecord
from custom_components.energa_mobile.adapters.pse.rce_client import aggregate_rce_hourly
from custom_components.energa_mobile.core.settlement.hourly_rce import (
    hourly_export_from_zones,
    hourly_rce_sale_from_zones,
    hourly_rce_sale_value,
    invoice_deposit_credit,
    rce_sale_value,
)


def test_hourly_export_nets_each_zone_independently():
    hourly = {
        "import_1": {0: 0.5, 3600: 2.0},
        "export_1": {0: 1.2, 3600: 1.0},
        "import_2": {0: 2.0},
        "export_2": {0: 3.0},
    }
    assert hourly_export_from_zones(hourly) == {0: 1.7}


def test_hourly_export_accepts_legacy_single_zone_keys():
    hourly = {"import": {0: 1.0, 3600: 3.0}, "export": {0: 4.0, 3600: 2.0}}
    assert hourly_export_from_zones(hourly) == {0: 3.0}


def test_invoice_rounding_matches_deposit_credit_lots():
    # Evidence: 15-min CSV sums -> invoice deposit lot (net rounded first).
    assert invoice_deposit_credit("276.629106") == {
        "net_sale_pln": 276.63,
        "deposit_generated_pln": 340.25,
    }
    assert invoice_deposit_credit("65.295075") == {
        "net_sale_pln": 65.3,
        "deposit_generated_pln": 80.32,
    }
    assert invoice_deposit_credit("5.220894") == {
        "net_sale_pln": 5.22,
        "deposit_generated_pln": 6.42,
    }


def test_hourly_rce_sale_value():
    res = hourly_rce_sale_value(
        {0: 10.0, 3600: 5.0},
        {0: "0.40", 3600: "0.60"},
    )
    assert res["covered"] is True
    assert res["matched_kwh"] == 15.0
    assert res["raw_net_pln"] == 7.0
    assert res["net_sale_pln"] == 7.0
    assert res["deposit_generated_pln"] == 8.61
    assert res["weighted_price_pln_kwh"] == pytest.approx(0.466667, abs=1e-6)
    assert res["missing_hours"] == []


def test_hourly_rce_missing_price_blocks_partial_deposit():
    res = hourly_rce_sale_value({0: 10.0, 3600: 5.0}, {0: 0.40})
    assert res["covered"] is False
    assert res["missing_hours"] == [3600]
    assert res["matched_kwh"] == 10.0
    assert res["net_sale_pln"] is None
    assert res["deposit_generated_pln"] is None


def test_hourly_rce_no_export_is_covered_zero():
    res = hourly_rce_sale_value({}, {})
    assert res["covered"] is True
    assert res["matched_kwh"] == 0.0
    assert res["deposit_generated_pln"] == 0.0


def test_negative_rce_is_clamped_to_zero():
    """Official net-billing rule: negative RCE counts as 0 PLN/kWh."""
    res = hourly_rce_sale_value({0: 10.0, 3600: 5.0}, {0: "-0.50", 3600: "0.60"})
    assert res["covered"] is True
    assert res["raw_net_pln"] == 3.0
    assert res["net_sale_pln"] == 3.0
    assert res["deposit_generated_pln"] == 3.69
    assert res["weighted_price_pln_kwh"] == pytest.approx(0.2, abs=1e-6)


def test_rce_sale_value_15m_uses_each_period_price():
    """15-minute export x 15-minute RCE (with negative clamped to zero)."""
    # Each 15-min interval is its own key (epoch seconds).
    export = {0: 1.0, 900: 1.0, 1800: 1.0, 2700: 1.0}
    prices = {0: "0.40", 900: "-0.10", 1800: "0.60", 2700: "0.70"}
    res = rce_sale_value(export, prices)
    assert res["covered"] is True
    assert res["raw_net_pln"] == 1.7
    assert res["net_sale_pln"] == 1.7
    assert res["deposit_generated_pln"] == 2.09


def test_hourly_rce_from_zones_uses_hourly_export():
    hourly = {
        "import_1": {0: 0.5, 3600: 2.0},
        "export_1": {0: 1.2, 3600: 1.0},
        "import_2": {0: 2.0},
        "export_2": {0: 3.0},
    }
    res = hourly_rce_sale_from_zones(hourly, {0: 0.5, 3600: 0.7})
    assert res["covered"] is True
    assert res["matched_kwh"] == 1.7
    assert res["net_sale_pln"] == 0.85
    assert res["deposit_generated_pln"] == 1.05


def _rce(start_utc, end_utc, price_kwh):
    return MarketPriceRecord(
        price_type="RCE",
        applicable_year=2026,
        applicable_month=9,
        publication_date=start_utc.date(),
        price_mwh=Decimal(str(price_kwh)) * 1000,
        price_kwh=Decimal(str(price_kwh)),
        interval_start_utc=start_utc,
        interval_end_utc=end_utc,
        resolution="15M",
    )


def test_aggregate_rce_hourly_averages_15m_and_full_hour_only():
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    records = []
    for i, price in enumerate(("0.40", "-0.10", "0.60", "0.70")):
        start = base + timedelta(minutes=15 * i)
        end = start + timedelta(minutes=15)
        records.append(_rce(start, end, price))
    # incomplete next hour: only one 15-min slot -> excluded
    records.append(_rce(base.replace(hour=1), base.replace(hour=1, minute=15), "9.0"))

    result = aggregate_rce_hourly(records)
    hour0 = int(base.timestamp())
    assert list(result) == [hour0]
    # negative 15-min RCE clamped to 0 before averaging: (0.40+0+0.60+0.70)/4
    assert result[hour0] == Decimal("0.425")


def test_aggregate_rce_hourly_accepts_hourly_interval():
    from datetime import datetime, timezone

    base = datetime(2026, 9, 1, 2, 0, tzinfo=timezone.utc)
    rec = MarketPriceRecord(
        price_type="RCE",
        applicable_year=2026,
        applicable_month=9,
        publication_date=base.date(),
        price_mwh=Decimal("500"),
        price_kwh=Decimal("0.50"),
        interval_start_utc=base,
        interval_end_utc=base.replace(hour=3),
        resolution="1H",
    )
    assert aggregate_rce_hourly([rec]) == {int(base.timestamp()): Decimal("0.50")}
