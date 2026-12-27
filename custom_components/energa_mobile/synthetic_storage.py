"""Pure calculation engine for synthetic virtual storage (Net-metering) in Home
Assistant.

Legal and mathematical foundation:
- Under Polish Net-metering (Ustawa o OZE art. 4 ust. 1 i 11), prosumers receive
  an opust ratio (0.8 for <= 10 kW, 0.7 for > 10 kW).
- The remaining 20% (or 30%) retained by DSO is the in-kind fee (prowizja rzeczowa)
  covering balancing, storage, and grid distribution.
- Energy discharged from the virtual warehouse has 0 PLN/kWh variable cost.
- Energy stored in the warehouse is valid for 12 months (FIFO, oldest first,
  own tariff zone preferred at equal age, surplus from the other zone covers a
  deficit 1:1 — OZE art. 4 ust. 5a-5c).
- When a settlement/invoice cut-off date is configured, the opening balance
  (``bank_initial_kwh_l1/l2``) is a known balance **on that invoice date**. It
  must not be applied retroactively to the beginning of the imported history;
  flows before/inside the invoice month are already reflected in that balance.

This module splits raw meter flows into:
    1. Virtual Battery Charge: export * coeff
    2. Grid Return Fee: export * (1 - coeff) (exported to grid at 0 PLN)
    3. Virtual Battery Discharge: min(import, available live bank lots)
    4. Net Grid Import: max(0, import - discharge)
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

_EPS = 1e-9
_WARSAW = ZoneInfo("Europe/Warsaw")


def _parse_opening_month(value: Any) -> tuple[int, int] | None:
    """Parse a settlement/invoice cut-off date into ``(year, month)``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            d = datetime.strptime(text[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None
    return (d.year, d.month)


def _month_index(dt: datetime) -> int:
    """Month index (year*12 + month) in the local Polish calendar."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(_WARSAW)
    return dt.year * 12 + dt.month


def _add_lot(
    lots: list[dict[str, Any]],
    month_idx: int,
    kwh: float,
    expiry_months: int,
) -> None:
    """Add energy introduced in ``month_idx``, merging same-month buckets.

    All energy from the same calendar month shares the same 12-month expiry,
    so merging keeps the lot list tiny (at most ~13 live buckets per zone)
    while preserving exact FIFO/cross-zone semantics.
    """
    if kwh <= _EPS:
        return
    for lot in lots:
        if lot["month_idx"] == month_idx:
            lot["remaining"] += kwh
            return
    lots.append(
        {
            "month_idx": month_idx,
            "expiry_idx": month_idx + expiry_months,
            "remaining": kwh,
        }
    )


def _expire_lots(
    lots_by_zone: dict[str, list[dict[str, Any]]],
    month_idx: int,
) -> float:
    """Drop expired lots (valid through month M+12, per Energa net-metering)."""
    expired = 0.0
    for zone, lots in lots_by_zone.items():
        kept = []
        for lot in lots:
            if lot["expiry_idx"] < month_idx:
                expired += lot["remaining"]
            elif lot["remaining"] > _EPS:
                kept.append(lot)
        lots_by_zone[zone] = kept
    return expired


def _consume_lots(
    lots_by_zone: dict[str, list[dict[str, Any]]],
    zone_order: list[str],
    consuming_zone: str,
    need: float,
) -> tuple[float, dict[str, float]]:
    """Consume ``need`` kWh from live lots using global-age FIFO.

    Oldest month first; at equal age the consuming zone's own lots are used
    before the other zone's surplus (OZE art. 4 ust. 5a-5c). Returns the total
    taken and the per-lot-zone breakdown (which battery discharged).
    """
    taken_by_zone = {zone: 0.0 for zone in lots_by_zone}
    remaining = max(0.0, float(need))
    while remaining > _EPS:
        oldest_idx = None
        for zone in zone_order:
            for lot in lots_by_zone.get(zone, ()):
                if lot["remaining"] > _EPS and (
                    oldest_idx is None or lot["month_idx"] < oldest_idx
                ):
                    oldest_idx = lot["month_idx"]
        if oldest_idx is None:
            break

        chosen_zone = None
        chosen_lot = None
        # 5b: own zone preferred at equal age
        for lot in lots_by_zone.get(consuming_zone, ()):
            if lot["month_idx"] == oldest_idx and lot["remaining"] > _EPS:
                chosen_zone = consuming_zone
                chosen_lot = lot
                break
        # 5c/5d: another zone's surplus at that age covers the deficit
        if chosen_lot is None:
            for zone in zone_order:
                for lot in lots_by_zone.get(zone, ()):
                    if lot["month_idx"] == oldest_idx and lot["remaining"] > _EPS:
                        chosen_zone = zone
                        chosen_lot = lot
                        break
                if chosen_lot is not None:
                    break
        if chosen_lot is None or chosen_zone is None:
            break

        take = min(chosen_lot["remaining"], remaining)
        chosen_lot["remaining"] -= take
        remaining -= take
        taken_by_zone[chosen_zone] += take
    return sum(taken_by_zone.values()), taken_by_zone


def calculate_synthetic_storage(
    hourly_records: list[dict[str, Any]],
    coeff: float = 0.8,
    has_zones: bool = False,
    initial_bank_1: float = 0.0,
    initial_bank_2: float = 0.0,
    base_sums: dict[str, float] | None = None,
    *,
    opening_date: date | str | None = None,
    expiry_months: int = 12,
) -> dict[str, Any]:
    """Calculate hourly synthetic warehouse and grid series from raw hourly points.

    Args:
        hourly_records: List of dicts sorted by dt, each having:
            'dt': datetime
            'import': float (single zone) or 'import_1', 'import_2' (multi zone)
            'export': float (single zone) or 'export_1', 'export_2' (multi zone)
        coeff: Prosumer discount ratio (0.8 for <=10 kW, 0.7 for >10 kW).
        has_zones: True if G12/G12w multi-zone, False for G11 single-zone.
        initial_bank_1: Opening bank balance for Zone 1 / Day (kWh). When
            ``opening_date`` is set and any opening balance is positive, this
            is the balance **on the invoice cut-off date**, not the balance at
            the beginning of ``hourly_records``.
        initial_bank_2: Opening bank balance for Zone 2 / Night (kWh).
        base_sums: Optional previous cumulative sums for incremental updates.
        opening_date: Invoice/settlement cut-off date (date or YYYY-MM-DD).
            Records in months up to and including that month are simulated as
            pre-invoice history; starting with the first record of the next
            month the warehouse is reset to the opening balances dated at the
            invoice month (12-month FIFO expiry from there). This mirrors
            ``settlement.bank_from_invoice_date``.
        expiry_months: Warehouse lot validity in months (default 12).

    Returns:
        Dict mapping metric names to lists of {'dt': dt, 'state': float, 'sum': float},
        plus ending bank balances.
    """
    if not hourly_records:
        return {
            "series": {},
            "ending_bank_1": initial_bank_1,
            "ending_bank_2": initial_bank_2,
            "ending_bank": initial_bank_1 + initial_bank_2,
        }

    records = sorted(hourly_records, key=lambda r: r["dt"])
    base = base_sums or {}
    opening_month = _parse_opening_month(opening_date)
    opening_total = max(0.0, float(initial_bank_1 or 0.0)) + max(
        0.0, float(initial_bank_2 or 0.0)
    )
    # A zero opening balance carries no invoice anchor information (mirrors
    # bank_kwh_snapshot, which only enters invoice_date mode with initial > 0).
    effective_opening = opening_month if opening_total > _EPS else None

    if has_zones:
        return _calculate_multi_zone(
            records,
            coeff,
            initial_bank_1,
            initial_bank_2,
            base,
            effective_opening,
            max(1, int(expiry_months)),
        )
    return _calculate_single_zone(
        records,
        coeff,
        initial_bank_1 + initial_bank_2,
        base,
        effective_opening,
        max(1, int(expiry_months)),
    )


def _calculate_single_zone(
    records: list[dict[str, Any]],
    coeff: float,
    initial_bank: float,
    base_sums: dict[str, float],
    opening_month: tuple[int, int] | None,
    expiry_months: int,
) -> dict[str, Any]:
    opening_bank = max(0.0, float(initial_bank or 0.0))
    fee_ratio = max(0.0, 1.0 - coeff)

    sum_charge = max(0.0, float(base_sums.get("magazyn_ladowanie", 0.0)))
    sum_discharge = max(0.0, float(base_sums.get("magazyn_rozladowanie", 0.0)))
    sum_grid_export = max(0.0, float(base_sums.get("siec_oddanie", 0.0)))
    sum_grid_import = max(0.0, float(base_sums.get("siec_pobor", 0.0)))

    lots_by_zone: dict[str, list[dict[str, Any]]] = {"L1": []}
    zone_order = ["L1"]
    boundary_idx = opening_month[0] * 12 + opening_month[1] if opening_month else None
    boundary_applied = boundary_idx is None
    if boundary_idx is None:
        _add_lot(
            lots_by_zone["L1"],
            _month_index(records[0]["dt"]),
            opening_bank,
            expiry_months,
        )

    series_charge: list[dict[str, Any]] = []
    series_discharge: list[dict[str, Any]] = []
    series_export: list[dict[str, Any]] = []
    series_import: list[dict[str, Any]] = []

    for rec in records:
        dt = rec["dt"]
        month_idx = _month_index(dt)
        if (
            not boundary_applied
            and boundary_idx is not None
            and month_idx > boundary_idx
        ):
            lots_by_zone = {"L1": []}
            _add_lot(lots_by_zone["L1"], boundary_idx, opening_bank, expiry_months)
            boundary_applied = True

        _expire_lots(lots_by_zone, month_idx)
        raw_imp = max(0.0, float(rec.get("import", 0.0) or 0.0))
        raw_exp = max(0.0, float(rec.get("export", 0.0) or 0.0))

        # 1. Charge & Grid Fee
        charge = round(raw_exp * coeff, 4)
        fee = round(raw_exp * fee_ratio, 4)
        _add_lot(lots_by_zone["L1"], month_idx, charge, expiry_months)

        # 2. Discharge & Net Import (FIFO lots, 12-month expiry)
        discharge, _ = _consume_lots(lots_by_zone, zone_order, "L1", raw_imp)
        net_import = max(0.0, raw_imp - discharge)
        _expire_lots(lots_by_zone, month_idx)

        sum_charge += charge
        sum_discharge += discharge
        sum_grid_export += fee
        sum_grid_import += net_import

        series_charge.append({"dt": dt, "state": charge, "sum": round(sum_charge, 4)})
        series_discharge.append(
            {"dt": dt, "state": discharge, "sum": round(sum_discharge, 4)}
        )
        series_export.append({"dt": dt, "state": fee, "sum": round(sum_grid_export, 4)})
        series_import.append(
            {"dt": dt, "state": net_import, "sum": round(sum_grid_import, 4)}
        )

    ending = round(sum(lot["remaining"] for lot in lots_by_zone["L1"]), 4)
    return {
        "series": {
            "magazyn_ladowanie": series_charge,
            "magazyn_rozladowanie": series_discharge,
            "siec_oddanie": series_export,
            "siec_pobor": series_import,
        },
        "ending_bank": ending,
        "ending_bank_1": ending,
        "ending_bank_2": 0.0,
    }


def _calculate_multi_zone(
    records: list[dict[str, Any]],
    coeff: float,
    initial_bank_1: float,
    initial_bank_2: float,
    base_sums: dict[str, float],
    opening_month: tuple[int, int] | None,
    expiry_months: int,
) -> dict[str, Any]:
    opening_1 = max(0.0, float(initial_bank_1 or 0.0))
    opening_2 = max(0.0, float(initial_bank_2 or 0.0))
    fee_ratio = max(0.0, 1.0 - coeff)

    sum_ch1 = max(0.0, float(base_sums.get("magazyn_l1_ladowanie", 0.0)))
    sum_dis1 = max(0.0, float(base_sums.get("magazyn_l1_rozladowanie", 0.0)))
    sum_ch2 = max(0.0, float(base_sums.get("magazyn_l2_ladowanie", 0.0)))
    sum_dis2 = max(0.0, float(base_sums.get("magazyn_l2_rozladowanie", 0.0)))
    sum_exp1 = max(0.0, float(base_sums.get("siec_oddanie_strefa_1", 0.0)))
    sum_exp2 = max(0.0, float(base_sums.get("siec_oddanie_strefa_2", 0.0)))
    sum_imp1 = max(0.0, float(base_sums.get("siec_pobor_strefa_1", 0.0)))
    sum_imp2 = max(0.0, float(base_sums.get("siec_pobor_strefa_2", 0.0)))

    lots_by_zone: dict[str, list[dict[str, Any]]] = {"L1": [], "L2": []}
    zone_order = ["L1", "L2"]
    boundary_idx = opening_month[0] * 12 + opening_month[1] if opening_month else None
    boundary_applied = boundary_idx is None
    if boundary_idx is None:
        first_idx = _month_index(records[0]["dt"])
        _add_lot(lots_by_zone["L1"], first_idx, opening_1, expiry_months)
        _add_lot(lots_by_zone["L2"], first_idx, opening_2, expiry_months)

    s_ch1: list[dict[str, Any]] = []
    s_dis1: list[dict[str, Any]] = []
    s_ch2: list[dict[str, Any]] = []
    s_dis2: list[dict[str, Any]] = []
    s_exp1: list[dict[str, Any]] = []
    s_exp2: list[dict[str, Any]] = []
    s_imp1: list[dict[str, Any]] = []
    s_imp2: list[dict[str, Any]] = []

    for rec in records:
        dt = rec["dt"]
        month_idx = _month_index(dt)
        if (
            not boundary_applied
            and boundary_idx is not None
            and month_idx > boundary_idx
        ):
            lots_by_zone = {"L1": [], "L2": []}
            _add_lot(lots_by_zone["L1"], boundary_idx, opening_1, expiry_months)
            _add_lot(lots_by_zone["L2"], boundary_idx, opening_2, expiry_months)
            boundary_applied = True

        _expire_lots(lots_by_zone, month_idx)
        imp1 = max(0.0, float(rec.get("import_1", 0.0) or 0.0))
        imp2 = max(0.0, float(rec.get("import_2", 0.0) or 0.0))
        exp1 = max(0.0, float(rec.get("export_1", 0.0) or 0.0))
        exp2 = max(0.0, float(rec.get("export_2", 0.0) or 0.0))

        # 1. Charge per zone (same-hour charge is available before discharge)
        ch1 = round(exp1 * coeff, 4)
        ch2 = round(exp2 * coeff, 4)
        _add_lot(lots_by_zone["L1"], month_idx, ch1, expiry_months)
        _add_lot(lots_by_zone["L2"], month_idx, ch2, expiry_months)

        # 2. Grid Return (Fee to operator)
        fee1 = round(exp1 * fee_ratio, 4)
        fee2 = round(exp2 * fee_ratio, 4)

        # 3. Discharge (global-age FIFO, own zone preferred, cross-zone cover)
        taken1, map1 = _consume_lots(lots_by_zone, zone_order, "L1", imp1)
        dis1_from_1 = map1.get("L1", 0.0)
        dis1_from_2 = map1.get("L2", 0.0)
        net_imp1 = max(0.0, imp1 - taken1)

        taken2, map2 = _consume_lots(lots_by_zone, zone_order, "L2", imp2)
        dis2_from_2 = map2.get("L2", 0.0)
        dis2_from_1 = map2.get("L1", 0.0)
        net_imp2 = max(0.0, imp2 - taken2)
        _expire_lots(lots_by_zone, month_idx)

        total_dis_l1 = dis1_from_1 + dis2_from_1
        total_dis_l2 = dis1_from_2 + dis2_from_2

        sum_ch1 += ch1
        sum_ch2 += ch2
        sum_dis1 += total_dis_l1
        sum_dis2 += total_dis_l2
        sum_exp1 += fee1
        sum_exp2 += fee2
        sum_imp1 += net_imp1
        sum_imp2 += net_imp2

        s_ch1.append({"dt": dt, "state": ch1, "sum": round(sum_ch1, 4)})
        s_dis1.append({"dt": dt, "state": total_dis_l1, "sum": round(sum_dis1, 4)})
        s_ch2.append({"dt": dt, "state": ch2, "sum": round(sum_ch2, 4)})
        s_dis2.append({"dt": dt, "state": total_dis_l2, "sum": round(sum_dis2, 4)})
        s_exp1.append({"dt": dt, "state": fee1, "sum": round(sum_exp1, 4)})
        s_exp2.append({"dt": dt, "state": fee2, "sum": round(sum_exp2, 4)})
        s_imp1.append({"dt": dt, "state": net_imp1, "sum": round(sum_imp1, 4)})
        s_imp2.append({"dt": dt, "state": net_imp2, "sum": round(sum_imp2, 4)})

    bank_1 = round(sum(lot["remaining"] for lot in lots_by_zone["L1"]), 4)
    bank_2 = round(sum(lot["remaining"] for lot in lots_by_zone["L2"]), 4)
    return {
        "series": {
            "magazyn_l1_ladowanie": s_ch1,
            "magazyn_l1_rozladowanie": s_dis1,
            "magazyn_l2_ladowanie": s_ch2,
            "magazyn_l2_rozladowanie": s_dis2,
            "siec_oddanie_strefa_1": s_exp1,
            "siec_oddanie_strefa_2": s_exp2,
            "siec_pobor_strefa_1": s_imp1,
            "siec_pobor_strefa_2": s_imp2,
        },
        "ending_bank_1": bank_1,
        "ending_bank_2": bank_2,
        "ending_bank": round(bank_1 + bank_2, 4),
    }


async def async_synthesize_storage_from_recorder(
    hass: Any,
    entry: Any,
    meter: dict[str, Any],
    *,
    force_full: bool = False,
) -> bool:
    """Generate synthetic virtual storage & grid statistics from existing recorder
    statistics.

    Allows zero-API, instantaneous backfill of the 730-day virtual warehouse
    for existing installations upgrading to v1.6.0+ or pressing Configure Button.

    Incremental updates replay the settlement period (from the invoice boundary
    when configured) so the FIFO warehouse state is exact; cumulative sums of
    already stored statistics are continued from their last stored value.

    When ``force_full`` is True the whole available history is recalculated from
    scratch (cumulative sums from 0) and written directly through the recorder
    import API, overwriting existing rows for the same hours. Used to repair
    historical synthetic statistics created by older buggy engines.
    """
    import functools
    import logging
    from datetime import timedelta, timezone

    _LOGGER = logging.getLogger(__name__)

    try:
        from homeassistant.components.recorder import get_instance

        from .const import (
            CONF_ENABLE_SYNTHETIC_STORAGE,
            CONF_PROSUMER_COEFFICIENT,
            CONF_SETTLEMENT_DATE,
            DEFAULT_BANK_INITIAL_KWH,
            DEFAULT_BANK_INITIAL_KWH_L1,
            DEFAULT_BANK_INITIAL_KWH_L2,
            DEFAULT_ENABLE_SYNTHETIC_STORAGE,
            DEFAULT_PROSUMER_COEFFICIENT,
            DEFAULT_SETTLEMENT_DATE,
            get_meter_initial_bank,
        )
        from .settlement import is_export_prosumer

        try:
            from homeassistant.components.recorder.models import (
                StatisticMeanType,
                StatisticMetaData,
            )
        except ImportError:
            from homeassistant.components.recorder.models import StatisticMetaData

            StatisticMeanType = None
        from homeassistant.components.recorder.statistics import (
            async_import_statistics,
            statistics_during_period,
        )
    except Exception as err:
        _LOGGER.debug("Required modules for synthetic synthesis unavailable: %s", err)
        return False

    enable_synth = entry.options.get(
        CONF_ENABLE_SYNTHETIC_STORAGE, DEFAULT_ENABLE_SYNTHETIC_STORAGE
    )
    if not enable_synth:
        return False

    try:
        coeff = float(
            entry.options.get(CONF_PROSUMER_COEFFICIENT, DEFAULT_PROSUMER_COEFFICIENT)
        )
    except (ValueError, TypeError):
        coeff = DEFAULT_PROSUMER_COEFFICIENT

    if coeff < 0.7:
        return False

    meter_point_id = meter["meter_point_id"]
    serial = str(meter.get("meter_serial", meter_point_id)).lower()
    has_zones = meter.get("zone_count", 1) > 1

    if has_zones:
        imp1_id = f"sensor.energa_{serial}_panel_energia_strefa_1"
        imp2_id = f"sensor.energa_{serial}_panel_energia_strefa_2"
        exp1_id = f"sensor.energa_{serial}_panel_energia_produkcja_strefa_1"
        exp2_id = f"sensor.energa_{serial}_panel_energia_produkcja_strefa_2"
        wanted_ids = [imp1_id, imp2_id, exp1_id, exp2_id]
    else:
        imp_id = f"sensor.energa_{serial}_panel_energia_zuzycie"
        exp_id = f"sensor.energa_{serial}_panel_energia_produkcja"
        wanted_ids = [imp_id, exp_id]

    now = datetime.now(timezone.utc)
    check_start = now - timedelta(days=30)

    try:
        recorder = get_instance(hass)
    except Exception:
        return False

    metric_keys = (
        [
            "magazyn_l1_ladowanie",
            "magazyn_l1_rozladowanie",
            "magazyn_l2_ladowanie",
            "magazyn_l2_rozladowanie",
            "siec_oddanie_strefa_1",
            "siec_oddanie_strefa_2",
            "siec_pobor_strefa_1",
            "siec_pobor_strefa_2",
        ]
        if has_zones
        else [
            "magazyn_ladowanie",
            "magazyn_rozladowanie",
            "siec_oddanie",
            "siec_pobor",
        ]
    )
    synth_eids = [
        (
            f"sensor.energa_{serial}_"
            f"{'syntetyczny_' if k.startswith('magazyn') else 'syntetyczna_'}{k}"
        )
        for k in metric_keys
    ]

    # 1. Check existing synthetic statistics in the last 30 days to detect gaps
    existing_check = None
    if not force_full:
        try:
            existing_check = await recorder.async_add_executor_job(
                functools.partial(
                    statistics_during_period,
                    hass,
                    check_start,
                    now,
                    synth_eids,
                    "hour",
                    None,
                    {"sum"},
                )
            )
        except Exception as check_err:
            _LOGGER.debug(
                "Error checking existing synthetic statistics for %s: %s",
                serial,
                check_err,
            )

    latest_synth_ts: float | None = None
    base_sums: dict[str, float] = {}

    if existing_check:
        for k, eid in zip(metric_keys, synth_eids, strict=True):
            rows = existing_check.get(eid)
            if rows:
                last_row = rows[-1]
                st_ts = last_row.get("start")
                if st_ts is not None:
                    if latest_synth_ts is None or st_ts > latest_synth_ts:
                        latest_synth_ts = st_ts
                    base_sums[k] = float(last_row.get("sum") or 0.0)

    # Resolve invoice cut-off date and opening balances (per-meter overrides
    # supported, mirroring sensors/bank.py).
    options = entry.options or {}
    settle_raw = ""
    for key in (
        f"meter_{serial}_{CONF_SETTLEMENT_DATE}",
        f"meter_{meter_point_id}_{CONF_SETTLEMENT_DATE}",
        CONF_SETTLEMENT_DATE,
    ):
        val = str(options.get(key, "") or "").strip()
        if val:
            settle_raw = val
            break
    if not settle_raw:
        settle_raw = str(DEFAULT_SETTLEMENT_DATE or "").strip()

    init_b1 = get_meter_initial_bank(
        options,
        "kwh_l1",
        meter_id=meter_point_id,
        serial=serial,
        default=DEFAULT_BANK_INITIAL_KWH_L1,
    )
    init_b2 = get_meter_initial_bank(
        options,
        "kwh_l2",
        meter_id=meter_point_id,
        serial=serial,
        default=DEFAULT_BANK_INITIAL_KWH_L2,
    )
    init_total = get_meter_initial_bank(
        options,
        "kwh",
        meter_id=meter_point_id,
        serial=serial,
        default=DEFAULT_BANK_INITIAL_KWH,
    )
    if has_zones:
        if init_b1 == 0.0 and init_total > 0.0:
            init_b1 = init_total
    elif init_b1 == 0.0 and init_b2 == 0.0:
        init_b1 = init_total
        init_b2 = 0.0

    opening_month = _parse_opening_month(settle_raw)
    if opening_month is None or (init_b1 + init_b2) <= _EPS:
        opening_month = None

    # Starting point of the replay window used to reconstruct the live FIFO
    # warehouse state. With an invoice anchor, post-invoice state depends only
    # on flows from the first month after the invoice; otherwise replay the
    # full history so 12-month expiry and cross-zone allocation stay exact.
    full_history_start = now - timedelta(days=3650 if force_full else 735)
    if latest_synth_ts is not None:
        latest_dt = datetime.fromtimestamp(latest_synth_ts, timezone.utc)
        if opening_month is not None:
            oy, om = opening_month
            by, bm = (oy + 1, 1) if om == 12 else (oy, om + 1)
            boundary_start = datetime(by, bm, 1, tzinfo=_WARSAW).astimezone(
                timezone.utc
            )
            if latest_dt >= boundary_start:
                replay_start = boundary_start
            else:
                replay_start = full_history_start
        else:
            replay_start = full_history_start
        _LOGGER.debug(
            "Incremental synthesis for %s: latest existing point is %s, replay from %s",
            serial,
            latest_dt,
            replay_start,
        )
    else:
        replay_start = full_history_start
        _LOGGER.debug("Full synthesis for %s: backfilling up to 735 days", serial)

    try:
        raw_stats = await recorder.async_add_executor_job(
            functools.partial(
                statistics_during_period,
                hass,
                replay_start,
                now,
                wanted_ids,
                "hour",
                None,
                {"state"},
            )
        )
    except Exception as fetch_err:
        _LOGGER.warning(
            "Could not fetch recorder statistics for %s: %s", serial, fetch_err
        )
        return False

    if not raw_stats:
        return False

    data_by_ts: dict[float, dict] = {}
    for sid, rows in raw_stats.items():
        for r in rows:
            ts = r.get("start")
            if ts is None:
                continue
            st = float(r.get("state") or 0.0)
            rec = data_by_ts.setdefault(ts, {})
            if has_zones:
                if sid == imp1_id:
                    rec["import_1"] = st
                elif sid == imp2_id:
                    rec["import_2"] = st
                elif sid == exp1_id:
                    rec["export_1"] = st
                elif sid == exp2_id:
                    rec["export_2"] = st
            else:
                if sid == imp_id:
                    rec["import"] = st
                elif sid == exp_id:
                    rec["export"] = st

    if not data_by_ts:
        _LOGGER.debug("Synthetic statistics for %s are already up to date", serial)
        return True

    hourly_records = []
    for ts in sorted(data_by_ts.keys()):
        dt = datetime.fromtimestamp(ts, timezone.utc)
        row = data_by_ts[ts]
        if has_zones:
            hourly_records.append(
                {
                    "dt": dt,
                    "import_1": row.get("import_1", 0.0),
                    "import_2": row.get("import_2", 0.0),
                    "export_1": row.get("export_1", 0.0),
                    "export_2": row.get("export_2", 0.0),
                }
            )
        else:
            hourly_records.append(
                {
                    "dt": dt,
                    "import": row.get("import", 0.0),
                    "export": row.get("export", 0.0),
                }
            )

    has_export = any(
        (
            r.get("export", 0.0) > 0
            or r.get("export_1", 0.0) > 0
            or r.get("export_2", 0.0) > 0
        )
        for r in hourly_records
    )
    if not has_export and not is_export_prosumer(meter):
        return False

    synth_res = calculate_synthetic_storage(
        hourly_records=hourly_records,
        coeff=coeff,
        has_zones=has_zones,
        initial_bank_1=init_b1,
        initial_bank_2=init_b2,
        base_sums={},
        opening_date=(
            date(opening_month[0], opening_month[1], 1)
            if opening_month is not None
            else None
        ),
    )

    names = {
        "magazyn_l1_ladowanie": "Syntetyczny Magazyn L1 Ładowanie",
        "magazyn_l1_rozladowanie": "Syntetyczny Magazyn L1 Rozładowanie",
        "magazyn_l2_ladowanie": "Syntetyczny Magazyn L2 Ładowanie",
        "magazyn_l2_rozladowanie": "Syntetyczny Magazyn L2 Rozładowanie",
        "siec_oddanie_strefa_1": "Syntetyczna Sieć Oddanie Strefa 1",
        "siec_oddanie_strefa_2": "Syntetyczna Sieć Oddanie Strefa 2",
        "siec_pobor_strefa_1": "Syntetyczna Sieć Pobór Strefa 1",
        "siec_pobor_strefa_2": "Syntetyczna Sieć Pobór Strefa 2",
        "magazyn_ladowanie": "Syntetyczny Magazyn Ładowanie",
        "magazyn_rozladowanie": "Syntetyczny Magazyn Rozładowanie",
        "siec_oddanie": "Syntetyczna Sieć Oddanie",
        "siec_pobor": "Syntetyczna Sieć Pobór",
    }

    adapter = None
    if isinstance(getattr(hass, "data", None), dict):
        adapter = (
            hass.data.get("energa_mobile", {})
            .get(entry.entry_id, {})
            .get("recorder_adapter")
        )

    cutoff_ts = None if force_full else latest_synth_ts
    imported_any = False
    for k, pts in synth_res.get("series", {}).items():
        prefix = "syntetyczny_" if k.startswith("magazyn") else "syntetyczna_"
        s_eid = f"sensor.energa_{serial}_{prefix}{k}"
        running_sum = (
            float(base_sums.get(k, 0.0) or 0.0) if cutoff_ts is not None else 0.0
        )
        stats = []
        for p in pts:
            if cutoff_ts is not None and p["dt"].timestamp() <= cutoff_ts:
                continue
            running_sum += float(p["state"] or 0.0)
            stats.append(
                {
                    "start": p["dt"],
                    "state": p["state"],
                    "sum": round(running_sum, 4),
                }
            )
        if not stats:
            continue
        imported_any = True
        if adapter and not force_full:
            adapter.import_energy_statistics(
                statistic_id=s_eid,
                statistics=stats,
                name=names.get(k, s_eid),
                unit="kWh",
                last_known_sum=base_sums.get(k),
            )
        else:
            meta_kwargs = {
                "has_mean": False,
                "has_sum": True,
                "name": names.get(k, s_eid),
                "source": "recorder",
                "statistic_id": s_eid,
                "unit_of_measurement": "kWh",
                "unit_class": "energy",
            }
            if StatisticMeanType is not None and hasattr(StatisticMeanType, "NONE"):
                meta_kwargs["mean_type"] = StatisticMeanType.NONE
            meta = StatisticMetaData(**meta_kwargs)
            async_import_statistics(hass, meta, stats)
            if force_full and adapter is not None and hasattr(adapter, "_highest_sums"):
                adapter._highest_sums.pop(s_eid, None)

    if not imported_any:
        _LOGGER.debug("Synthetic statistics for %s are already up to date", serial)
        return True

    _LOGGER.info(
        "Successfully synthesized %d hourly records of virtual storage for meter %s "
        "from recorder (incremental=%s%s)",
        len(hourly_records),
        serial,
        latest_synth_ts is not None,
        ", full_rebuild" if force_full else "",
    )
    return True
