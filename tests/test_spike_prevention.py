"""Unit tests for spike prevention mechanisms."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from custom_components.energa_mobile.data_updater import EnergaDataUpdater
from custom_components.energa_mobile.sensor import (
    EnergaBillComponentSensor,
    EnergaStatisticsSensor,
)


def test_energa_statistics_sensor_native_value_is_none():
    """Verify EnergaStatisticsSensor returns None for native_value.

    This ensures HA recorder does not compute competing statistics from states table,
    which was the root cause of MWh spikes and sum wipes.
    """
    coordinator = MagicMock()
    coordinator.data = []
    coordinator.get_pre_fetched_stats.return_value = {
        "sensor.energa_12345_panel_energia_zuzycie": {"sum": 5000.0, "start": 1000}
    }
    device_info = MagicMock()
    entry = MagicMock()

    sensor = EnergaStatisticsSensor(
        coordinator=coordinator,
        meter_id="12345",
        data_key="import",
        name="Panel Energia Zużycie",
        device_info=device_info,
        entry=entry,
    )
    sensor.entity_id = "sensor.energa_12345_panel_energia_zuzycie"
    sensor._last_sum = 5000.0

    # native_value MUST be None
    assert sensor.native_value is None


def test_bill_component_sensor_state_class_is_none():
    """Verify EnergaBillComponentSensor does not set TOTAL or MEASUREMENT state class.

    MTD metrics are periodic breakdown indicators, not cumulative meters.
    Setting state_class=TOTAL causes negative deltas and spurious spikes in HA recorder.
    """
    coordinator = MagicMock()
    coordinator.data = []
    device_info = MagicMock()
    entry = MagicMock()
    entry.options = {}

    sensor = EnergaBillComponentSensor(
        coordinator=coordinator,
        meter_id="12345",
        device_info=device_info,
        entry=entry,
        component_key="energy_import",
        name="Pobór energii MTD",
        icon="mdi:transmission-tower-export",
        unit="kWh",
        device_class="energy",
    )

    assert sensor._attr_state_class is None


def test_data_updater_monotonic_guard():
    """Verify forward calculation enforces monotonic increase and alias matching."""
    hass = MagicMock()
    entry = MagicMock()
    entry.options = {}

    pre_fetched = {
        "sensor.energa_99999_panel_energia_zuzycie": {"sum": 1000.0, "start": 100}
    }

    updater = EnergaDataUpdater(hass, entry, pre_fetched_stats=pre_fetched)

    hourly_points = [
        {"dt": datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc), "value": 1.5},
        {"dt": datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc), "value": 2.0},
    ]

    stats = updater._forward_calculation(
        hourly_points,
        {"sum": 1000.0, "start": datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)},
        "sensor.energa_12345_panel_energia_zuzycie",
    )

    assert len(stats) == 2
    assert stats[0]["sum"] == 1001.5
    assert stats[1]["sum"] == 1003.5

    # Test monotonic guard clamping if a corrupt negative point is injected
    corrupted_points = [
        {"dt": datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc), "value": 0.5},
    ]
    clamped_stats = updater._forward_calculation(
        corrupted_points,
        {"sum": 1003.5, "start": datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc)},
        "sensor.energa_12345_panel_energia_zuzycie",
    )
    assert clamped_stats[0]["sum"] >= 1003.5


def test_bill_current_sensor_mtd_export_volumes():
    """Verify EnergaBillCurrentSensor exposes MTD export volumes."""
    from custom_components.energa_mobile.sensor import EnergaBillCurrentSensor

    coordinator = MagicMock()
    coordinator.data = []
    coordinator._mtd = {"12345": {"export_1": 30.0, "export_2": 20.0}}
    device_info = MagicMock()
    entry = MagicMock()
    entry.options = {}

    sensor = EnergaBillCurrentSensor(
        coordinator=coordinator,
        meter_id="12345",
        device_info=device_info,
        entry=entry,
        has_zones=True,
    )

    with (
        patch.object(sensor, "_mtd_parts", return_value=(100.0, 50.0)),
        patch.object(sensor, "_mtd_zone_flows", return_value=(60.0, 40.0, 50.0)),
        patch.object(sensor, "_rce", return_value=0.5),
        patch.object(sensor, "_meter_tariff", return_value="G12w"),
        patch(
            "custom_components.energa_mobile.sensor.compute_bill",
            return_value={
                "sale_total": 50.0,
                "distr_total": 40.0,
                "netto": 90.0,
                "vat": 20.7,
                "brutto": 110.7,
                "deposit": 0.0,
                "deposit_applied": 0.0,
                "do_zaplaty": 110.7,
            },
        ),
    ):
        val, attrs = sensor._calculate_bill_mtd()
        assert attrs["mtd_export_day_kwh"] == 30.0
        assert attrs["mtd_export_night_kwh"] == 20.0


def test_bank_flow_sensor_native_value_is_none():
    """Verify EnergaBankFlowSensor returns None for native_value.

    Ensures HA recorder does not compile competing state-based statistics for
    battery flow sensors, avoiding sum wipes and multi-MWh candles.
    """
    from custom_components.energa_mobile.sensor import EnergaBankFlowSensor

    coordinator = MagicMock()
    coordinator.data = []
    device_info = MagicMock()
    entry = MagicMock()
    entry.options = {}

    sensor = EnergaBankFlowSensor(
        coordinator=coordinator,
        meter_id="12345",
        device_info=device_info,
        entry=entry,
        direction="charge",
        serial="12345",
    )
    assert sensor.native_value is None


def test_gather_stats_anchors_with_last_known_sum():
    """Verify gather_stats_for_sensor does not reset with last_known_sum."""
    hass = MagicMock()
    entry = MagicMock()
    entry.options = {}

    updater = EnergaDataUpdater(hass, entry, pre_fetched_stats={})

    hourly_data = [
        {"dt": datetime(2026, 9, 12, 10, 0, tzinfo=timezone.utc), "value": 0.5},
        {"dt": datetime(2026, 9, 12, 11, 0, tzinfo=timezone.utc), "value": 0.3},
    ]

    energy_stats, cost_stats = updater.gather_stats_for_sensor(
        meter_id="12345",
        data_key="import",
        hourly_data=hourly_data,
        entity_id="sensor.energa_12345_panel_energia_zuzycie",
        last_known_sum=13847.7,
    )

    assert len(energy_stats) == 2
    assert energy_stats[0]["sum"] == pytest.approx(13848.2)
    assert energy_stats[1]["sum"] == pytest.approx(13848.5)


def test_recorder_adapter_prevents_sum_drops():
    """Verify RecorderAdapter clamps incoming sum drops against cached sum."""
    from custom_components.energa_mobile.ha.recorder_adapter import RecorderAdapter

    hass = MagicMock()
    adapter = RecorderAdapter(hass)
    stat_id = "sensor.energa_12345_panel_energia_zuzycie"

    # Seed with 13847.7
    adapter.seed_last_sum(stat_id, 13847.7)

    # Even if statistics with small sum are passed, it must clamp to >= 13847.7
    corrupted_batch = [
        {
            "start": datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc),
            "state": 0.4,
            "sum": 135.0,
        }
    ]

    meta = adapter.build_metadata(stat_id)
    with patch(
        "custom_components.energa_mobile.ha.recorder_adapter.async_import_statistics"
    ) as mock_import:
        count = adapter.import_statistics(meta, corrupted_batch, last_known_sum=0.0)
        assert count == 1
        imported_stats = mock_import.call_args[0][2]
        # Sum must be clamped to at least 13847.7, NEVER drop to 135.0
        assert imported_stats[0]["sum"] >= 13847.7


def test_statistics_sensor_pins_serial_entity_id():
    """v1.9.3 device names are portal labels, so the statistic_id must be pinned.

    The live statistics and the historical backfill must share one
    ``sensor.energa_<serial>_panel_energia_*`` id on fresh installs.
    """
    coordinator = MagicMock()
    coordinator.data = []

    sensor = EnergaStatisticsSensor(
        coordinator=coordinator,
        meter_id="360074",
        data_key="import",
        name="Panel Energia Zużycie",
        device_info=MagicMock(),
        entry=MagicMock(),
        serial="30132815",
    )
    assert sensor.entity_id == "sensor.energa_30132815_panel_energia_zuzycie"

    zone_sensor = EnergaStatisticsSensor(
        coordinator=coordinator,
        meter_id="360074",
        data_key="import_1",
        name="Panel Energia Strefa 1",
        device_info=MagicMock(),
        entry=MagicMock(),
        serial="30132815",
    )
    assert zone_sensor.entity_id == "sensor.energa_30132815_panel_energia_strefa_1"


def test_data_updater_passes_serial_for_per_meter_price():
    """Per-meter price overrides are stored under ``meter_<serial>_...``."""
    from custom_components.energa_mobile import data_updater as du

    updater = du.EnergaDataUpdater.__new__(du.EnergaDataUpdater)
    updater.hass = MagicMock()
    updater.entry = MagicMock()
    updater.entry.options = {"meter_30132815_import_price": 0.99}
    updater._pre_fetched_stats = {}
    updater.storage = None

    with patch.object(
        du, "get_price_for_key", wraps=du.get_price_for_key
    ) as mock_price:
        updater.gather_stats_for_sensor(
            meter_id="360074",
            data_key="import",
            hourly_data=[
                {"dt": datetime(2026, 9, 1, tzinfo=timezone.utc), "value": 1.0}
            ],
            entity_id="sensor.energa_30132815_panel_energia_zuzycie",
            serial="30132815",
        )
    assert mock_price.call_args.kwargs.get("serial") == "30132815"
