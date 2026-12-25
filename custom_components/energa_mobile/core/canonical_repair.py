"""Detect and repair hour-level gaps in the canonical hourly store.

The forward-only smart fetch only starts at the latest per-register
watermark (issue #7). A partly missing day (for example a few export hours
that were absent from one API response) therefore stays missing forever.
This module scans a lookback window, finds missing ``(register, hour)`` slots
and refetches only the affected local days from the Energa API, inserting the
readings idempotently into the canonical SQLite store.

Pure helpers (no Home Assistant imports) are separated so DST and idempotency
behaviour can be unit-tested without a running HA instance.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from .readings.models import IntervalReading
from .verification import canonical_missing_hours

_LOGGER = logging.getLogger(__name__)

DEFAULT_GAP_LOOKBACK_DAYS = 90


def required_canonical_registers(has_zones: bool, prosumer: bool) -> list[str]:
    """Return canonical register names required for a meter shape.

    Matches ``data_updater._persist_canonical_readings``: multi-zone G12W
    meters store per-zone registers; single-zone meters store ``import`` /
    ``export``.
    """
    if has_zones:
        registers = ["import_1", "import_2"]
        if prosumer:
            registers += ["export_1", "export_2"]
        return registers
    registers = ["import"]
    if prosumer:
        registers.append("export")
    return registers


def _canonical_hourly_from_readings(
    readings: list[IntervalReading],
) -> dict[str, dict[int, float]]:
    """Group canonical readings into the ``{register: {epoch: kWh}}`` shape."""
    hourly: dict[str, dict[int, float]] = {}
    for reading in readings or []:
        register = str(reading.register)
        try:
            epoch = int(reading.interval_start_utc.timestamp())
            value = float(
                reading.import_kwh
                if register.startswith("import")
                else reading.export_kwh
            )
        except (ValueError, TypeError, AttributeError):
            continue
        if value < 0.0:
            continue
        hourly.setdefault(register, {})[epoch] = (
            hourly.setdefault(register, {}).get(epoch, 0.0) + value
        )
    return hourly


def missing_hours_by_local_day(
    missing: dict[str, list[int]], tz: ZoneInfo
) -> dict[date, dict[str, set[int]]]:
    """Group missing epoch-hours by local date: ``{day: {register: {epochs}}}``."""
    grouped: dict[date, dict[str, set[int]]] = {}
    for register, epochs in (missing or {}).items():
        for epoch in epochs or []:
            try:
                day = (
                    datetime.fromtimestamp(int(epoch), tz=timezone.utc)
                    .astimezone(tz)
                    .date()
                )
            except (ValueError, TypeError, OverflowError, OSError):
                continue
            grouped.setdefault(day, {}).setdefault(str(register), set()).add(int(epoch))
    return grouped


def _day_payload_to_readings(
    day_data: dict,
    *,
    ppe_id: str,
    meter_id: str,
    registers: list[str],
    wanted_epochs: dict[str, set[int]] | None = None,
) -> list[IntervalReading]:
    """Convert ``async_get_history_hourly`` day payload into IntervalReadings.

    ``wanted_epochs`` optionally restricts insertion to the missing slots so a
    repair never rewrites existing canonical rows.
    """
    readings: list[IntervalReading] = []
    for register in registers:
        is_export = str(register).startswith("export")
        for item in (day_data or {}).get(register, []) or []:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            value, tm_ms = item[0], item[1]
            if value is None:
                continue
            try:
                epoch = int(tm_ms) // 1000
                kwh = float(value)
            except (TypeError, ValueError):
                continue
            if kwh < 0.0:
                continue
            if wanted_epochs is not None and epoch not in wanted_epochs.get(
                register, set()
            ):
                continue
            moment = datetime.fromtimestamp(epoch, tz=timezone.utc)
            amount = Decimal(str(round(kwh, 4)))
            readings.append(
                IntervalReading(
                    ppe_id=ppe_id,
                    meter_id=meter_id,
                    register=register,
                    interval_start_utc=moment,
                    resolution="1h",
                    import_kwh=Decimal("0.0") if is_export else amount,
                    export_kwh=amount if is_export else Decimal("0.0"),
                    quality="ok",
                    source="energa",
                )
            )
    return readings


async def async_repair_canonical_gaps(
    storage,
    api,
    *,
    ppe_id: str,
    meter_id: str,
    meter_point_id: str,
    has_zones: bool,
    prosumer: bool,
    start_date: date,
    end_date: date,
    tz: ZoneInfo | None = None,
    sleep_between_days: float = 0.3,
) -> dict:
    """Find and fill missing canonical hourly slots in ``[start_date, end_date)``.

    Only full local days before ``end_date`` are inspected (callers pass today
    as the exclusive end so an in-progress day is never treated as missing).
    For each day with gaps, fetches that single day from the Energa API and
    inserts only the missing register/hour rows idempotently.

    Returns a diagnostic summary; API/storage errors are reported in
    ``errors`` and never raised so a repair run cannot break coordinator
    updates.
    """
    zone_info = tz or ZoneInfo("Europe/Warsaw")
    registers = required_canonical_registers(has_zones, prosumer)
    summary: dict = {
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
        "registers": registers,
        "missing_hours": 0,
        "missing_days": [],
        "repaired_days": [],
        "repaired_readings": 0,
        "errors": [],
    }
    if storage is None or not ppe_id or not registers or end_date <= start_date:
        return summary

    start_utc = datetime.combine(start_date, time.min, tzinfo=zone_info).astimezone(
        timezone.utc
    )
    end_utc = datetime.combine(end_date, time.min, tzinfo=zone_info).astimezone(
        timezone.utc
    )

    readings: list[IntervalReading] = []
    for register in registers:
        try:
            readings.extend(
                storage.get_readings(
                    ppe_id=ppe_id,
                    register=register,
                    start_utc=start_utc,
                    end_utc=end_utc,
                    resolution="1h",
                    meter_id=meter_id or None,
                )
                or []
            )
        except Exception as err:  # noqa: BLE001 - repair is best effort
            summary["errors"].append(f"read {register}: {err}")
    hourly = _canonical_hourly_from_readings(readings)
    missing = canonical_missing_hours(
        hourly, registers, start=start_date, end=end_date, tz=zone_info
    )
    summary["missing_hours"] = sum(len(v) for v in missing.values())
    grouped = missing_hours_by_local_day(missing, zone_info)
    summary["missing_days"] = sorted(d.isoformat() for d in grouped)
    if not grouped:
        return summary

    for day in sorted(grouped):
        wanted = grouped[day]
        try:
            day_data = await api.async_get_history_hourly(
                meter_point_id, day, include_timestamps=True
            )
            if not isinstance(day_data, dict):
                raise ValueError("invalid day payload")
            new_readings = _day_payload_to_readings(
                day_data,
                ppe_id=ppe_id,
                meter_id=meter_id or meter_point_id,
                registers=registers,
                wanted_epochs=wanted,
            )
            inserted = storage.insert_readings_idempotent(new_readings)
            summary["repaired_days"].append(day.isoformat())
            summary["repaired_readings"] += int(inserted or 0)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - keep repairing other days
            summary["errors"].append(f"{day.isoformat()}: {err}")
            _LOGGER.debug("Canonical gap repair failed for %s: %s", day, err)
        if sleep_between_days:
            await asyncio.sleep(sleep_between_days)
    return summary
