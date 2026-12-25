"""Tests for canonical hourly gap detection and repair (issue #16)."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.energa_mobile.core.canonical_repair import (
    _canonical_hourly_from_readings,
    async_repair_canonical_gaps,
    missing_hours_by_local_day,
    required_canonical_registers,
)
from custom_components.energa_mobile.core.readings.models import IntervalReading
from custom_components.energa_mobile.core.verification import expected_hour_epochs
from custom_components.energa_mobile.storage.sqlite.database import CanonicalStorage

TZ = ZoneInfo("Europe/Warsaw")


def _readings_for_epochs(epochs, *, registers, ppe_id="PPE_372197", meter_id="372197"):
    out = []
    for register in registers:
        is_export = register.startswith("export")
        for epoch in epochs:
            out.append(
                IntervalReading(
                    ppe_id=ppe_id,
                    meter_id=meter_id,
                    register=register,
                    interval_start_utc=datetime.fromtimestamp(epoch, tz=timezone.utc),
                    resolution="1h",
                    import_kwh=Decimal("0.0") if is_export else Decimal("1.0"),
                    export_kwh=Decimal("1.0") if is_export else Decimal("0.0"),
                    quality="ok",
                    source="energa",
                )
            )
    return out


def _day_payload(day, *, registers, start_utc=None, end_utc=None):
    """Fake ``async_get_history_hourly`` response for one local day."""
    if start_utc is None:
        start_utc = datetime.combine(day, time.min, tzinfo=TZ).astimezone(timezone.utc)
    if end_utc is None:
        end_utc = datetime.combine(
            day + timedelta(days=1), time.min, tzinfo=TZ
        ).astimezone(timezone.utc)
    epochs = []
    cursor = start_utc
    while cursor < end_utc:
        epochs.append(int(cursor.timestamp()))
        cursor += timedelta(hours=1)
    return {
        register: [(1.0, epoch * 1000) for epoch in epochs] for register in registers
    }


def test_required_registers_for_meter_shapes():
    assert required_canonical_registers(True, True) == [
        "import_1",
        "import_2",
        "export_1",
        "export_2",
    ]
    assert required_canonical_registers(True, False) == ["import_1", "import_2"]
    assert required_canonical_registers(False, True) == ["import", "export"]
    assert required_canonical_registers(False, False) == ["import"]


def test_missing_hours_grouped_by_local_day_dst():
    spring_day = date(2026, 3, 29)
    autumn_day = date(2026, 10, 25)
    spring_epochs = sorted(
        expected_hour_epochs(spring_day, spring_day + timedelta(days=1))
    )
    autumn_epochs = sorted(
        expected_hour_epochs(autumn_day, autumn_day + timedelta(days=1))
    )
    assert len(spring_epochs) == 23
    assert len(autumn_epochs) == 25
    grouped = missing_hours_by_local_day(
        {"export_2": [spring_epochs[0], autumn_epochs[-1]]}, TZ
    )
    assert grouped[spring_day]["export_2"] == {spring_epochs[0]}
    assert grouped[autumn_day]["export_2"] == {autumn_epochs[-1]}


def test_canonical_hourly_from_readings_combines_registers():
    epochs = sorted(expected_hour_epochs(date(2026, 11, 29), date(2026, 11, 30)))
    readings = _readings_for_epochs(epochs[:2], registers=["import_2", "export_2"])
    hourly = _canonical_hourly_from_readings(readings)
    assert set(hourly.keys()) == {"import_2", "export_2"}
    assert hourly["import_2"][epochs[0]] == 1.0
    assert hourly["export_2"][epochs[1]] == 1.0


@pytest.mark.asyncio
async def test_repair_fills_missing_export_hour_idempotently():
    storage = CanonicalStorage(":memory:")
    start = date(2026, 11, 28)
    end = date(2026, 11, 30)
    registers = required_canonical_registers(True, True)
    epochs = sorted(expected_hour_epochs(start, end))
    # Seed full range except one export_2 hour inside 29.11.
    missing_epoch = sorted(
        expected_hour_epochs(date(2026, 11, 29), date(2026, 11, 30))
    )[10]
    seeded = _readings_for_epochs(epochs, registers=registers)
    seeded = [
        r
        for r in seeded
        if not (
            r.register == "export_2"
            and int(r.interval_start_utc.timestamp()) == missing_epoch
        )
    ]
    storage.insert_readings_idempotent(seeded)

    api = MagicMock()
    api.async_get_history_hourly = AsyncMock(
        side_effect=lambda meter_id, day, include_timestamps=True: _day_payload(
            day, registers=registers
        )
    )
    summary = await async_repair_canonical_gaps(
        storage,
        api,
        ppe_id="PPE_372197",
        meter_id="372197",
        meter_point_id="372197",
        has_zones=True,
        prosumer=True,
        start_date=start,
        end_date=end,
        sleep_between_days=0,
    )
    assert summary["missing_hours"] == 1
    assert summary["missing_days"] == ["2026-11-29"]
    assert summary["repaired_days"] == ["2026-11-29"]
    assert summary["repaired_readings"] == 1
    assert summary["errors"] == []
    api.async_get_history_hourly.assert_awaited_once()
    filled = storage.get_readings(
        ppe_id="PPE_372197",
        register="export_2",
        start_utc=datetime.combine(start, time.min, tzinfo=TZ).astimezone(timezone.utc),
        end_utc=datetime.combine(end, time.min, tzinfo=TZ).astimezone(timezone.utc),
        resolution="1h",
    )
    assert len(filled) == 48  # 2 days * 24 hours

    # Second run finds nothing and makes no API calls.
    api.async_get_history_hourly.reset_mock()
    second = await async_repair_canonical_gaps(
        storage,
        api,
        ppe_id="PPE_372197",
        meter_id="372197",
        meter_point_id="372197",
        has_zones=True,
        prosumer=True,
        start_date=start,
        end_date=end,
        sleep_between_days=0,
    )
    assert second["missing_hours"] == 0
    assert second["repaired_days"] == []
    api.async_get_history_hourly.assert_not_awaited()


@pytest.mark.asyncio
async def test_repair_reports_api_error_without_raising():
    storage = CanonicalStorage(":memory:")
    start = date(2026, 11, 29)
    end = date(2026, 11, 30)
    registers = required_canonical_registers(True, True)
    storage.insert_readings_idempotent(
        _readings_for_epochs(
            sorted(expected_hour_epochs(start, end))[:2], registers=registers
        )
    )
    api = MagicMock()
    api.async_get_history_hourly = AsyncMock(side_effect=RuntimeError("boom"))
    summary = await async_repair_canonical_gaps(
        storage,
        api,
        ppe_id="PPE_372197",
        meter_id="372197",
        meter_point_id="372197",
        has_zones=True,
        prosumer=True,
        start_date=start,
        end_date=end,
        sleep_between_days=0,
    )
    assert summary["missing_hours"] > 0
    assert summary["repaired_days"] == []
    assert any("boom" in err for err in summary["errors"])
