"""Cross-zone net-metering (OZE art. 4 ust. 5a-5e) regression tests."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from custom_components.energa_mobile.core.settlement.fifo_engine import (
    cross_zone_ledger,
)
from custom_components.energa_mobile.core.verification import (
    build_period_invoice,
    opening_bank_from_monthly_flows,
)
from custom_components.energa_mobile.settlement import (
    bank_from_invoice_date,
    fifo_dual_zone_kwh_bank,
)
from custom_components.energa_mobile.tariff import G12W_DEFAULT_FEES

TZ = ZoneInfo("Europe/Warsaw")


def _gurszczak_before_lots():
    l1 = [(2026, 6, 881.0), (2026, 7, 774.0), (2026, 8, 657.0), (2026, 9, 405.0)]
    l2 = [(2026, 6, 506.0), (2026, 7, 530.0), (2026, 8, 578.0), (2026, 9, 328.0)]
    flows_l1 = [(y, m, 0.0, lot / 0.7) for y, m, lot in l1]
    flows_l2 = [(y, m, 0.0, lot / 0.7) for y, m, lot in l2]
    flows_l1.append((2026, 10, 160.0, 204.0 / 0.7))
    flows_l2.append((2026, 10, 662.0, 191.0 / 0.7))
    return flows_l1, flows_l2


def test_gurszczak_invoice_cross_zone_allocation():
    flows_l1, flows_l2 = _gurszczak_before_lots()
    total, detail = fifo_dual_zone_kwh_bank(
        flows_l1, flows_l2, coefficient=0.7, today=date(2026, 10, 31)
    )
    assert total == 4232.0
    assert detail["bank_kwh_l1"] == 2605.0
    assert detail["bank_kwh_l2"] == 1627.0
    assert detail["draw_kwh"] == {"L1": 316.0, "L2": 506.0}
    assert detail["billed_kwh"] == {"L1": 0.0, "L2": 0.0}


def test_wisniowa_invoice_still_isolated_when_each_zone_has_enough():
    flows_l1 = [(2026, 6, 0.0, 940.0), (2026, 7, 40.0, 500.0), (2026, 8, 43.0, 561.0)]
    flows_l2 = [(2026, 6, 0.0, 757.5), (2026, 7, 170.0, 400.0), (2026, 8, 172.0, 443.0)]
    total, detail = fifo_dual_zone_kwh_bank(
        flows_l1, flows_l2, coefficient=0.8, today=date(2026, 8, 31)
    )
    assert total == 2456.2
    assert detail["bank_kwh_l1"] == 1517.8
    assert detail["bank_kwh_l2"] == 938.4
    assert detail["draw_kwh"] == {"L1": 83.0, "L2": 342.0}


def test_gpge_official_cross_zone_example():
    # Official OSD example: L1 export 600, L2 export 100, L1 import 200, L2 import 300.
    ledger = cross_zone_ledger(
        {
            "L1": [(2026, 1, 200.0, 600.0)],
            "L2": [(2026, 1, 300.0, 100.0)],
        },
        0.8,
        today=date(2026, 1, 31),
    )
    assert ledger["bank_kwh_l1"] == 60.0
    assert ledger["bank_kwh_l2"] == 0.0
    assert ledger["draw_kwh"] == {"L1": 420.0, "L2": 80.0}
    assert ledger["billed_kwh"] == {"L1": 0.0, "L2": 0.0}


def test_partial_coverage_bills_only_the_remaining_zone():
    ledger = cross_zone_ledger(
        {
            "L1": [(2026, 1, 200.0, 500.0)],
            "L2": [(2026, 1, 300.0, 50.0)],
        },
        0.8,
        today=date(2026, 1, 31),
    )
    assert ledger["bank_kwh_l1"] == 0.0
    assert ledger["bank_kwh_l2"] == 0.0
    assert ledger["draw_kwh"] == {"L1": 400.0, "L2": 40.0}
    assert ledger["billed_kwh"] == {"L1": 0.0, "L2": 60.0}
    assert ledger["uncovered_kwh"] == 60.0


def test_opening_bank_uses_cross_zone_surplus():
    monthly = {
        (2026, 1): {
            "import_1": 0.0,
            "export_1": 1000.0,
            "import_2": 500.0,
            "export_2": 0.0,
        }
    }
    bank_1, bank_2, detail = opening_bank_from_monthly_flows(
        monthly, 0.8, has_zones=True, period_start=date(2026, 2, 1)
    )
    assert bank_1 == 300.0
    assert bank_2 == 0.0
    assert detail["uncovered_kwh"] == 0.0


def test_build_period_invoice_uses_cross_zone_lots():
    prior = {
        (2026, 6): {
            "import_1": 0.0,
            "export_1": 881 / 0.7,
            "import_2": 0.0,
            "export_2": 506 / 0.7,
        },
        (2026, 7): {
            "import_1": 0.0,
            "export_1": 774 / 0.7,
            "import_2": 0.0,
            "export_2": 530 / 0.7,
        },
        (2026, 8): {
            "import_1": 0.0,
            "export_1": 657 / 0.7,
            "import_2": 0.0,
            "export_2": 578 / 0.7,
        },
        (2026, 9): {
            "import_1": 0.0,
            "export_1": 405 / 0.7,
            "import_2": 0.0,
            "export_2": 328 / 0.7,
        },
    }
    t0 = datetime(2026, 10, 1, 0, tzinfo=TZ).timestamp()
    t1 = datetime(2026, 10, 1, 1, tzinfo=TZ).timestamp()
    hourly = {
        "import_1": {t0: 160.0},
        "import_2": {t0: 662.0},
        "export_1": {t1: 204.0 / 0.7},
        "export_2": {t1: 191.0 / 0.7},
    }
    res = build_period_invoice(
        hourly,
        fees=G12W_DEFAULT_FEES,
        rcem=0.0,
        months=1,
        old_system=True,
        bank_open_1=2717.0,
        bank_open_2=1942.0,
        prior_monthly_flows=prior,
        prosumer_coefficient=0.7,
        tariff="G12W",
    )
    assert res["kwh"]["cover_1"] == 160.0
    assert res["kwh"]["cover_2"] == 662.0
    assert res["kwh"]["bank_close_1"] == 2605.0
    assert res["kwh"]["bank_close_2"] == 1627.0


def test_wisniowa_fes00038_cross_zone_416_kwh():
    """Wiśniowa FES/00038 (11-12.2025): L2 deficit 416 kWh covered by L1."""
    flows_l1 = [
        (2025, 6, 0.0, 463.0 / 0.8),
        (2025, 8, 0.0, 726.0 / 0.8),
        (2025, 10, 0.0, 400.0 / 0.8),
        (2025, 12, 733.0, 32.0),
    ]
    flows_l2 = [
        (2025, 6, 0.0, 193.0 / 0.8),
        (2025, 8, 0.0, 638.0 / 0.8),
        (2025, 10, 0.0, 299.0 / 0.8),
        (2025, 12, 1247.0, 23.0),
    ]
    total, detail = fifo_dual_zone_kwh_bank(
        flows_l1, flows_l2, coefficient=0.8, today=date(2025, 12, 31)
    )
    assert round(detail["bank_kwh_l1"]) == 466
    assert round(detail["bank_kwh_l2"]) == 317
    assert detail["draw_kwh"] == {"L1": 1149.0, "L2": 831.0}
    assert detail["billed_kwh"] == {"L1": 0.0, "L2": 0.0}
    assert total == 783.0


def test_wisniowa_fes00041_current_export_covers_same_period():
    """FES/00041 (05-06.2026): no prior bank, current export covers import."""
    total, detail = fifo_dual_zone_kwh_bank(
        [(2026, 6, 77.0, 1036.0)],
        [(2026, 6, 222.0, 1035.0)],
        coefficient=0.8,
        today=date(2026, 6, 30),
    )
    assert round(detail["bank_kwh_l1"]) == 752
    assert detail["bank_kwh_l2"] == 606.0
    assert detail["billed_kwh"] == {"L1": 0.0, "L2": 0.0}


def test_gurszczak_archival_2025_11_12_partial_coverage():
    """Archival invoice 11–12.2025 (meter 56415253): L2 billed 597 kWh."""
    coeff = 0.8
    flows_l1 = [
        (2025, 6, 0.0, 119.0 / coeff),
        (2025, 8, 0.0, 824.0 / coeff),
        (2025, 10, 0.0, 462.0 / coeff),
        (2025, 12, 919.0, 51.0),
    ]
    flows_l2 = [
        (2025, 8, 0.0, 774.0 / coeff),
        (2025, 10, 0.0, 348.0 / coeff),
        (2025, 12, 2302.0, 70.0),
    ]
    total, detail = fifo_dual_zone_kwh_bank(
        flows_l1, flows_l2, coefficient=coeff, today=date(2025, 12, 31)
    )
    assert detail["bank_kwh_l1"] == 0.0
    assert detail["bank_kwh_l2"] == 0.0
    assert round(detail["billed_kwh"]["L2"]) == 597
    assert detail["billed_kwh"]["L1"] == 0.0
    assert total == 0.0


def test_gurszczak_archival_2026_04_partial_coverage():
    """Archival invoice 04.2026: L1 surplus covers L2, 193 kWh billed."""
    total, detail = fifo_dual_zone_kwh_bank(
        [(2026, 4, 70.0, 198.0)],
        [(2026, 4, 427.0, 182.0)],
        coefficient=0.8,
        today=date(2026, 4, 30),
    )
    assert detail["bank_kwh_l1"] == 0.0
    assert detail["bank_kwh_l2"] == 0.0
    assert detail["billed_kwh"] == {"L1": 0.0, "L2": 193.0}
    assert total == 0.0


def test_bank_from_invoice_date_uses_cross_zone_surplus():
    """Invoice-date mode must let a surplus zone cover the other zone."""
    monthly = {
        (2026, 7): {
            "import_1": 0.0,
            "export_1": 0.0,
            "import_2": 300.0,
            "export_2": 0.0,
        }
    }
    total, detail = bank_from_invoice_date(
        "2026-06-30",
        monthly,
        init_1=500.0,
        init_2=100.0,
        coeff=0.8,
        today=date(2026, 7, 31),
    )
    assert detail["bank_kwh_l1"] == 300.0
    assert detail["bank_kwh_l2"] == 0.0
    assert total == 300.0
    assert detail["cross_zone_transfer_kwh"] == 200.0


def test_bank_from_invoice_date_wisniowa_both_banks_empty():
    """Wiśniowa 9 (2026-12): opening 752/606 + flows -> both banks empty.

    Raw balance: 1358 + (3088.39 * 0.8) - 4208.9 = -380.19 kWh. The old
    per-zone clamp reported L1=687.33 despite the L2 deficit consuming L1.
    """
    monthly = {
        (2026, 7): {
            "import_1": 1000.0,
            "export_1": 600.0,
            "import_2": 1500.0,
            "export_2": 1200.0,
        },
        (2026, 8): {
            "import_1": 1000.0,
            "export_1": 400.0,
            "import_2": 708.9,
            "export_2": 888.39,
        },
    }
    total, detail = bank_from_invoice_date(
        "2026-06-30",
        monthly,
        init_1=752.0,
        init_2=606.0,
        coeff=0.8,
        today=date(2026, 12, 16),
    )
    assert total == 0.0
    assert detail["bank_kwh_l1"] == 0.0
    assert detail["bank_kwh_l2"] == 0.0
    assert detail["bilans_kwh"] == -1738.19
    assert detail["uncovered_kwh"] == 380.19
    assert detail["billed_kwh"] == {"L1": 0.0, "L2": 380.19}


def test_bank_from_invoice_date_opening_balance_expires_after_12_months():
    """Opening invoice balance is a FIFO lot dated at the invoice month."""
    monthly = {
        (2025, 6): {
            "import_1": 0.0,
            "export_1": 0.0,
            "import_2": 0.0,
            "export_2": 0.0,
        }
    }
    total, detail = bank_from_invoice_date(
        "2025-05-31",
        monthly,
        init_1=100.0,
        init_2=0.0,
        coeff=0.8,
        today=date(2026, 6, 30),
    )
    assert total == 0.0
    assert detail["expired_kwh"] == 100.0
