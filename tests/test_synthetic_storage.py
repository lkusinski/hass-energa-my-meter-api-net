"""Unit tests for synthetic storage calculation engine."""

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.energa_mobile.synthetic_storage import (
    calculate_synthetic_storage,
)


def test_empty_records():
    res = calculate_synthetic_storage(
        [], coeff=0.8, has_zones=False, initial_bank_1=100.0
    )
    assert res["series"] == {}
    assert res["ending_bank"] == 100.0


def test_single_zone_calculation():
    now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    records = [
        # Hour 1: 10 kWh export, 2 kWh import -> charge 8, fee 2,
        # discharge 2, net_import 0, bank=6
        {"dt": now, "import": 2.0, "export": 10.0},
        # Hour 2: 0 kWh export, 8 kWh import -> charge 0, fee 0,
        # discharge 6, net_import 2, bank=0
        {"dt": now + timedelta(hours=1), "import": 8.0, "export": 0.0},
    ]

    res = calculate_synthetic_storage(
        records, coeff=0.8, has_zones=False, initial_bank_1=0.0
    )
    series = res["series"]

    # Hour 1 checks
    assert series["magazyn_ladowanie"][0]["state"] == 8.0
    assert series["siec_oddanie"][0]["state"] == 2.0
    assert series["magazyn_rozladowanie"][0]["state"] == 2.0
    assert series["siec_pobor"][0]["state"] == 0.0

    # Hour 2 checks
    assert series["magazyn_ladowanie"][1]["state"] == 0.0
    assert series["siec_oddanie"][1]["state"] == 0.0
    assert series["magazyn_rozladowanie"][1]["state"] == 6.0
    assert series["siec_pobor"][1]["state"] == 2.0

    # Cumulative sums
    assert series["magazyn_ladowanie"][1]["sum"] == 8.0
    assert series["siec_oddanie"][1]["sum"] == 2.0
    assert series["magazyn_rozladowanie"][1]["sum"] == 8.0
    assert series["siec_pobor"][1]["sum"] == 2.0

    assert res["ending_bank"] == 0.0


def test_multi_zone_calculation_and_cross_zone_coverage():
    now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    records = [
        # Hour 1 (Day/L1): Export L1=10 kWh -> Charge L1=8, Fee=2.
        # Import L1=10 kWh -> Dis L1 from L1 = 8, Dis L1 from L2 = 0, NetImp L1 = 2
        {
            "dt": now,
            "import_1": 10.0,
            "import_2": 0.0,
            "export_1": 10.0,
            "export_2": 0.0,
        },
        # Hour 2 (Night/L2): Export L2=5 kWh -> Charge L2=4, Fee=1.
        # Import L2=6 kWh -> Dis L2 from L2 = 4, Dis L2 from L1 = 0, NetImp L2 = 2
        {
            "dt": now + timedelta(hours=1),
            "import_1": 0.0,
            "import_2": 6.0,
            "export_1": 0.0,
            "export_2": 5.0,
        },
        # Hour 3 (Night/L2 with cross-zone): Initial bank L1=5, L2=0.
        # Import L2=3 -> Dis from L2=0, Dis from L1=3, NetImp L2=0.
        {
            "dt": now + timedelta(hours=2),
            "import_1": 0.0,
            "import_2": 3.0,
            "export_1": 0.0,
            "export_2": 0.0,
        },
    ]

    res = calculate_synthetic_storage(
        records,
        coeff=0.8,
        has_zones=True,
        initial_bank_1=5.0,  # Starting with 5 in L1
        initial_bank_2=0.0,
    )
    series = res["series"]

    # Hour 1:
    # Starting bank1=5, charge1=8 -> bank1=13. imp1=10 -> dis1_from_1=10 -> rem bank1=3.
    assert series["magazyn_l1_ladowanie"][0]["state"] == 8.0
    assert series["magazyn_l1_rozladowanie"][0]["state"] == 10.0
    assert series["siec_pobor_strefa_1"][0]["state"] == 0.0

    # Hour 2:
    # Bank1=3, Bank2=0. charge2=4 -> bank2=4. imp2=6 -> dis2_from_2=4,
    # dis2_from_1=2 (cross-zone!). NetImp2=0. Bank1=1, Bank2=0.
    assert series["magazyn_l2_ladowanie"][1]["state"] == 4.0
    assert series["magazyn_l2_rozladowanie"][1]["state"] == 4.0
    assert series["magazyn_l1_rozladowanie"][1]["state"] == 2.0
    assert series["siec_pobor_strefa_2"][1]["state"] == 0.0

    # Hour 3:
    # Bank1=1, Bank2=0. imp2=3 -> dis2_from_2=0, dis2_from_1=1 (cross-zone).
    # NetImp2 = 2. Bank1=0, Bank2=0.
    assert series["magazyn_l1_rozladowanie"][2]["state"] == 1.0
    assert series["siec_pobor_strefa_2"][2]["state"] == 2.0

    assert res["ending_bank_1"] == 0.0
    assert res["ending_bank_2"] == 0.0
    assert res["ending_bank"] == 0.0


def test_invariants_hold_exactly():
    """Verify (Charge + Fee == Export) and (Discharge + NetImport == Import)."""
    now = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    records = []
    for h in range(24):
        records.append(
            {
                "dt": now + timedelta(hours=h),
                "import_1": 1.5 + (h % 3),
                "import_2": 0.8 + (h % 2),
                "export_1": 3.0 if 8 <= h <= 17 else 0.0,
                "export_2": 0.5 if h > 18 else 0.0,
            }
        )

    res = calculate_synthetic_storage(
        records, coeff=0.8, has_zones=True, initial_bank_1=10.0, initial_bank_2=15.0
    )
    s = res["series"]

    for i in range(24):
        rec = records[i]
        exp_tot = rec["export_1"] + rec["export_2"]
        imp_tot = rec["import_1"] + rec["import_2"]

        ch_tot = (
            s["magazyn_l1_ladowanie"][i]["state"]
            + s["magazyn_l2_ladowanie"][i]["state"]
        )
        fee_tot = (
            s["siec_oddanie_strefa_1"][i]["state"]
            + s["siec_oddanie_strefa_2"][i]["state"]
        )

        dis_tot = (
            s["magazyn_l1_rozladowanie"][i]["state"]
            + s["magazyn_l2_rozladowanie"][i]["state"]
        )
        net_imp_tot = (
            s["siec_pobor_strefa_1"][i]["state"] + s["siec_pobor_strefa_2"][i]["state"]
        )

        assert abs((ch_tot + fee_tot) - exp_tot) < 0.0001, (
            f"Export balance mismatch at hour {i}"
        )
        assert abs((dis_tot + net_imp_tot) - imp_tot) < 0.0001, (
            f"Import balance mismatch at hour {i}"
        )


def test_incremental_calculation_with_base_sums():
    """Verify incremental calculation anchors to base_sums and starting banks."""
    now = datetime(2026, 9, 12, 0, 0, tzinfo=timezone.utc)
    records = [
        {"dt": now, "import": 3.0, "export": 5.0},
    ]
    base_sums = {
        "magazyn_ladowanie": 100.0,
        "magazyn_rozladowanie": 80.0,
        "siec_oddanie": 25.0,
        "siec_pobor": 150.0,
    }
    # Starting bank = 100 - 80 = 20.0 kWh
    res = calculate_synthetic_storage(
        records,
        coeff=0.8,
        has_zones=False,
        initial_bank_1=20.0,
        base_sums=base_sums,
    )
    series = res["series"]

    # Export = 5.0 -> Charge = 4.0, Fee = 1.0
    # Bank becomes 20 + 4 = 24.0. Import = 3.0 -> Discharge = 3.0, Net Import = 0.0.
    # Ending bank = 21.0
    assert series["magazyn_ladowanie"][0]["state"] == 4.0
    assert series["magazyn_ladowanie"][0]["sum"] == 104.0

    assert series["siec_oddanie"][0]["state"] == 1.0
    assert series["siec_oddanie"][0]["sum"] == 26.0

    assert series["magazyn_rozladowanie"][0]["state"] == 3.0
    assert series["magazyn_rozladowanie"][0]["sum"] == 83.0

    assert series["siec_pobor"][0]["state"] == 0.0
    assert series["siec_pobor"][0]["sum"] == 150.0

    assert res["ending_bank"] == 21.0


@pytest.mark.asyncio
async def test_async_synthesize_storage_incremental_gap_filling(monkeypatch):
    """Test gap detection and self-healing in async_synthesize_storage_from_recorder."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.energa_mobile.const import (
        CONF_ENABLE_SYNTHETIC_STORAGE,
        CONF_PROSUMER_COEFFICIENT,
    )
    from custom_components.energa_mobile.synthetic_storage import (
        async_synthesize_storage_from_recorder,
    )

    hass = MagicMock()
    entry = MagicMock()
    entry.options = {
        CONF_ENABLE_SYNTHETIC_STORAGE: True,
        CONF_PROSUMER_COEFFICIENT: 0.8,
    }
    meter = {
        "meter_point_id": "10000002",
        "meter_serial": "10000002",
        "zone_count": 1,
        "tariff": "G11",
        "is_prosumer": True,
    }

    ts_old = 1789250400.0  # 2026-09-11 22:00:00 UTC (last existing synth stat)
    ts_gap = 1789254000.0  # 2026-09-11 23:00:00 UTC (missing gap hour)

    def mock_executor_job(func, *args):
        stat_ids = func.args[3] if hasattr(func, "args") and len(func.args) > 3 else []
        # Check existing synthetic stats: exists up to ts_old
        if "sensor.energa_10000002_syntetyczny_magazyn_ladowanie" in stat_ids:
            return {
                "sensor.energa_10000002_syntetyczny_magazyn_ladowanie": [
                    {"start": ts_old, "sum": 50.0}
                ],
                "sensor.energa_10000002_syntetyczny_magazyn_rozladowanie": [
                    {"start": ts_old, "sum": 30.0}
                ],
                "sensor.energa_10000002_syntetyczna_siec_oddanie": [
                    {"start": ts_old, "sum": 12.5}
                ],
                "sensor.energa_10000002_syntetyczna_siec_pobor": [
                    {"start": ts_old, "sum": 40.0}
                ],
            }
        # Raw stats query: has ts_old AND new gap hour ts_gap
        return {
            "sensor.energa_10000002_panel_energia_zuzycie": [
                {"start": ts_old, "state": 1.0},
                {"start": ts_gap, "state": 2.0},
            ],
            "sensor.energa_10000002_panel_energia_produkcja": [
                {"start": ts_old, "state": 5.0},
                {"start": ts_gap, "state": 10.0},
            ],
        }

    import sys

    rec_mod = sys.modules["homeassistant.components.recorder"]
    rec_instance = rec_mod.get_instance.return_value
    rec_instance.async_add_executor_job = AsyncMock(side_effect=mock_executor_job)

    imported_stats = []

    def mock_async_import_statistics(h, meta, stats):
        imported_stats.append((meta.statistic_id, stats))

    rec_stat_mod = sys.modules["homeassistant.components.recorder.statistics"]
    rec_stat_mod.async_import_statistics = mock_async_import_statistics

    res = await async_synthesize_storage_from_recorder(hass, entry, meter)
    assert res is True
    # Should only synthesize and import the 1 gap hour (ts_gap)
    assert len(imported_stats) == 4
    for _eid, stats in imported_stats:
        assert len(stats) == 1
        assert stats[0]["start"] == datetime.fromtimestamp(ts_gap, timezone.utc)

    # Check that cumulative sum started from base_sum
    charge_stats = next(s for eid, s in imported_stats if "ladowanie" in eid)
    # ts_gap export=10.0 * 0.8 = 8.0 kWh charge. Base sum was 50.0 -> new sum is 58.0!
    assert charge_stats[0]["state"] == 8.0
    assert charge_stats[0]["sum"] == 58.0


def test_opening_invoice_date_anchor_single_zone():
    """Opening balance applies at invoice date, not at start of history."""
    pre_invoice = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
    july = datetime(2026, 7, 1, 12, tzinfo=timezone.utc)
    records = [
        {"dt": pre_invoice, "import": 500.0, "export": 0.0},
        {"dt": july, "import": 60.0, "export": 0.0},
    ]
    res = calculate_synthetic_storage(
        records,
        coeff=0.8,
        has_zones=False,
        initial_bank_1=100.0,
        opening_date="2026-06-30",
    )
    s = res["series"]
    # Pre-invoice import cannot consume the invoice opening balance.
    assert s["magazyn_rozladowanie"][0]["state"] == 0.0
    assert s["siec_pobor"][0]["state"] == 500.0
    # July import is covered by the 100 kWh opening lot.
    assert s["magazyn_rozladowanie"][1]["state"] == 60.0
    assert s["siec_pobor"][1]["state"] == 0.0
    assert res["ending_bank"] == 40.0


def test_invoice_anchor_multi_zone_bank_exhaustion():
    """Wiśniowa regression: 752/606 invoice bank exhausted → real net import."""
    june = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
    july = datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
    records = [
        {
            "dt": june,
            "import_1": 500.0,
            "import_2": 300.0,
            "export_1": 0.0,
            "export_2": 0.0,
        },
        {
            "dt": july,
            "import_1": 2000.0,
            "import_2": 0.0,
            "export_1": 100.0,
            "export_2": 0.0,
        },
    ]
    res = calculate_synthetic_storage(
        records,
        coeff=0.8,
        has_zones=True,
        initial_bank_1=752.0,
        initial_bank_2=606.0,
        opening_date="2026-06-30",
    )
    s = res["series"]
    assert s["magazyn_l1_rozladowanie"][0]["state"] == 0.0
    assert s["magazyn_l2_rozladowanie"][0]["state"] == 0.0
    assert s["siec_pobor_strefa_1"][0]["state"] == 500.0
    assert s["siec_pobor_strefa_2"][0]["state"] == 300.0

    # July: charge L1=80 (bank 832); import 2000 consumes 832 L1 + 606 L2.
    assert s["magazyn_l1_ladowanie"][1]["state"] == 80.0
    assert s["magazyn_l1_rozladowanie"][1]["state"] == 832.0
    assert s["magazyn_l2_rozladowanie"][1]["state"] == 606.0
    assert s["siec_pobor_strefa_1"][1]["state"] == 562.0
    assert res["ending_bank"] == 0.0


def test_fifo_12_month_expiry_and_invoice_anchor():
    records = [
        {
            "dt": datetime(2026, 7, 10, 12, tzinfo=timezone.utc),
            "import": 0.0,
            "export": 0.0,
        },
        {
            "dt": datetime(2027, 6, 15, 12, tzinfo=timezone.utc),
            "import": 30.0,
            "export": 0.0,
        },
        {
            "dt": datetime(2027, 7, 15, 12, tzinfo=timezone.utc),
            "import": 50.0,
            "export": 0.0,
        },
    ]
    res = calculate_synthetic_storage(
        records,
        coeff=0.8,
        has_zones=False,
        initial_bank_1=100.0,
        opening_date="2026-06-30",
    )
    s = res["series"]
    assert s["magazyn_rozladowanie"][1]["state"] == 30.0
    # Leftover 70 kWh of the June 2026 invoice lot expires after June 2027.
    assert s["magazyn_rozladowanie"][2]["state"] == 0.0
    assert s["siec_pobor"][2]["state"] == 50.0
    assert res["ending_bank"] == 0.0


@pytest.mark.asyncio
async def test_async_synthesize_invoice_anchor_incremental():
    """Incremental replay honours the invoice boundary and opening lots."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.energa_mobile.const import (
        CONF_BANK_INITIAL_KWH,
        CONF_ENABLE_SYNTHETIC_STORAGE,
        CONF_PROSUMER_COEFFICIENT,
        CONF_SETTLEMENT_DATE,
    )
    from custom_components.energa_mobile.synthetic_storage import (
        async_synthesize_storage_from_recorder,
    )

    hass = MagicMock()
    entry = MagicMock()
    entry.options = {
        CONF_ENABLE_SYNTHETIC_STORAGE: True,
        CONF_PROSUMER_COEFFICIENT: 0.8,
        CONF_SETTLEMENT_DATE: "2026-06-30",
        CONF_BANK_INITIAL_KWH: 100.0,
    }
    meter = {
        "meter_point_id": "10000009",
        "meter_serial": "10000009",
        "zone_count": 1,
        "tariff": "G11",
        "is_prosumer": True,
    }

    ts_june = datetime(2026, 6, 20, 12, tzinfo=timezone.utc).timestamp()
    ts_latest = datetime(2026, 7, 10, 12, tzinfo=timezone.utc).timestamp()
    ts_new = datetime(2026, 7, 11, 12, tzinfo=timezone.utc).timestamp()

    def mock_executor_job(func, *args):
        stat_ids = func.args[3] if hasattr(func, "args") and len(func.args) > 3 else []
        if "sensor.energa_10000009_syntetyczny_magazyn_ladowanie" in stat_ids:
            return {
                "sensor.energa_10000009_syntetyczny_magazyn_ladowanie": [
                    {"start": ts_latest, "sum": 0.0}
                ],
                "sensor.energa_10000009_syntetyczny_magazyn_rozladowanie": [
                    {"start": ts_latest, "sum": 30.0}
                ],
                "sensor.energa_10000009_syntetyczna_siec_oddanie": [
                    {"start": ts_latest, "sum": 0.0}
                ],
                "sensor.energa_10000009_syntetyczna_siec_pobor": [
                    {"start": ts_latest, "sum": 30.0}
                ],
            }
        return {
            "sensor.energa_10000009_panel_energia_zuzycie": [
                {"start": ts_june, "state": 500.0},
                {"start": ts_latest, "state": 30.0},
                {"start": ts_new, "state": 50.0},
            ],
            "sensor.energa_10000009_panel_energia_produkcja": [
                {"start": ts_june, "state": 0.0},
                {"start": ts_latest, "state": 0.0},
                {"start": ts_new, "state": 0.0},
            ],
        }

    import sys

    rec_mod = sys.modules["homeassistant.components.recorder"]
    rec_instance = rec_mod.get_instance.return_value
    rec_instance.async_add_executor_job = AsyncMock(side_effect=mock_executor_job)

    imported_stats = []

    def mock_async_import_statistics(h, meta, stats):
        imported_stats.append((meta.statistic_id, stats))

    rec_stat_mod = sys.modules["homeassistant.components.recorder.statistics"]
    rec_stat_mod.async_import_statistics = mock_async_import_statistics

    res = await async_synthesize_storage_from_recorder(hass, entry, meter)
    assert res is True
    by_id = dict(imported_stats)
    for stats in by_id.values():
        assert len(stats) == 1
        assert stats[0]["start"] == datetime.fromtimestamp(ts_new, timezone.utc)

    # Bank after invoice: 100 - 30 (Jul 10) = 70; Jul 11 import 50 is fully covered.
    discharge = by_id["sensor.energa_10000009_syntetyczny_magazyn_rozladowanie"][0]
    assert discharge["state"] == 50.0
    assert discharge["sum"] == 80.0
    grid = by_id["sensor.energa_10000009_syntetyczna_siec_pobor"][0]
    assert grid["state"] == 0.0
    assert grid["sum"] == 30.0


@pytest.mark.asyncio
async def test_async_synthesize_force_full_rewrites_history_from_zero():
    """force_full imports all hours with sums from 0, ignoring stored sums."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.energa_mobile.const import (
        CONF_BANK_INITIAL_KWH,
        CONF_ENABLE_SYNTHETIC_STORAGE,
        CONF_PROSUMER_COEFFICIENT,
        CONF_SETTLEMENT_DATE,
    )
    from custom_components.energa_mobile.synthetic_storage import (
        async_synthesize_storage_from_recorder,
    )

    hass = MagicMock()
    entry = MagicMock()
    entry.options = {
        CONF_ENABLE_SYNTHETIC_STORAGE: True,
        CONF_PROSUMER_COEFFICIENT: 0.8,
        CONF_SETTLEMENT_DATE: "2026-06-30",
        CONF_BANK_INITIAL_KWH: 100.0,
    }
    meter = {
        "meter_point_id": "10000010",
        "meter_serial": "10000010",
        "zone_count": 1,
        "tariff": "G11",
        "is_prosumer": True,
    }
    ts1 = datetime(2026, 6, 20, 12, tzinfo=timezone.utc).timestamp()
    ts2 = datetime(2026, 7, 1, 12, tzinfo=timezone.utc).timestamp()

    calls = {"count": 0}

    def mock_executor_job(func, *args):
        calls["count"] += 1
        stat_ids = func.args[3] if hasattr(func, "args") and len(func.args) > 3 else []
        if any("syntetyczny_magazyn" in str(x) for x in stat_ids):
            # Existing stale synthetic sums (must be ignored by force_full).
            return {
                "sensor.energa_10000010_syntetyczny_magazyn_ladowanie": [
                    {"start": ts2, "sum": 5000.0}
                ]
            }
        return {
            "sensor.energa_10000010_panel_energia_zuzycie": [
                {"start": ts1, "state": 500.0},
                {"start": ts2, "state": 60.0},
            ],
            "sensor.energa_10000010_panel_energia_produkcja": [
                {"start": ts1, "state": 0.0},
                {"start": ts2, "state": 0.0},
            ],
        }

    import sys

    rec_mod = sys.modules["homeassistant.components.recorder"]
    rec_instance = rec_mod.get_instance.return_value
    rec_instance.async_add_executor_job = AsyncMock(side_effect=mock_executor_job)

    imported_stats = []

    def mock_async_import_statistics(h, meta, stats):
        imported_stats.append((meta.statistic_id, stats))

    rec_stat_mod = sys.modules["homeassistant.components.recorder.statistics"]
    rec_stat_mod.async_import_statistics = mock_async_import_statistics

    res = await async_synthesize_storage_from_recorder(
        hass, entry, meter, force_full=True
    )
    assert res is True
    # force_full skips the synthetic-stats lookup and rewrites both hours.
    assert calls["count"] == 1
    by_id = dict(imported_stats)
    discharge = by_id["sensor.energa_10000010_syntetyczny_magazyn_rozladowanie"]
    assert len(discharge) == 2
    assert discharge[0]["start"] == datetime.fromtimestamp(ts1, timezone.utc)
    assert discharge[0]["sum"] == 0.0  # pre-invoice import not covered
    assert discharge[1]["sum"] == 60.0  # covered by invoice opening bank
    grid = by_id["sensor.energa_10000010_syntetyczna_siec_pobor"]
    assert grid[0]["sum"] == 500.0
    assert grid[1]["sum"] == 500.0
