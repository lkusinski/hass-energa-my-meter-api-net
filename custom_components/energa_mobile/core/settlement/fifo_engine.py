"""Shared FIFO net-metering engine (old system, physical kWh warehouse).

Single source of truth for the 12-month, oldest-first allocation used by the
production sensors (`settlement.fifo_kwh_bank` / `fifo_dual_zone_kwh_bank`) and
by the pure domain layer (`core/settlement/fifo_net_metering`).

Extracted verbatim from `settlement.py` during P2.1. Numeric behaviour is pinned
byte-for-byte by `tests/test_fifo_golden.py` — this module, and the wrappers in
`settlement.py`, must keep producing identical values (they are invoice-validated
to the grosz). Pure functions only (no Home Assistant imports).

Rules (Energa net-metering, verified 2026-09-04): energy introduced in month M
(export x coefficient) can be collected until the END of month M+12; each month's
import consumes the OLDEST live energy first. Uncovered import is lost (it was
paid), expired leftovers vanish.
"""

from __future__ import annotations

from collections import defaultdict


def _run_fifo(monthly_flows, coefficient: float, today, record: bool) -> tuple:
    """Core old-system FIFO allocation.

    Returns ``(bank_kwh, detail, trace)``. ``trace`` is ``None`` unless
    ``record`` is set; when set it carries per-lot and per-allocation
    provenance for the pure domain layer. Recording only appends to lists and
    never touches the arithmetic, so `fifo_kwh_bank` stays byte-identical.
    """
    from datetime import date as _date

    today = today or _date.today()  # noqa: DTZ011 (naive local date is the project-wide convention)
    try:
        coeff = float(coefficient)
    except (ValueError, TypeError):
        coeff = 0.8
    agg: dict = defaultdict(lambda: [0.0, 0.0])
    for row in monthly_flows or []:
        try:
            y, m, imp, exp = row
            agg[(int(y), int(m))][0] += max(0.0, float(imp))
            agg[(int(y), int(m))][1] += max(0.0, float(exp))
        except (ValueError, TypeError):
            continue
    detail = {
        "expired_kwh": 0.0,
        "uncovered_kwh": 0.0,
        "months_used": 0,
        "deposits_kwh": 0.0,
    }
    trace = {"lots": [], "allocations": [], "periods": []} if record else None
    if not agg:
        return (0.0, detail, trace)
    cur_idx = today.year * 12 + today.month
    buckets: list = []  # [expiry_month_idx, balance_kwh, lot_record|None]
    expired = 0.0
    uncovered = 0.0
    deposited = 0.0
    used = 0
    for y, m in sorted(agg):
        idx = y * 12 + m
        if idx > cur_idx:
            break  # future data ignored
        # Expire first, then introduce (readability over cleverness)
        live: list = []
        for exp_i, bal, lot in buckets:
            if exp_i < idx:
                expired += bal
                if lot is not None:
                    lot["expired_kwh"] += bal
            else:
                live.append([exp_i, bal, lot])
        buckets = live
        intro = agg[(y, m)][1] * coeff
        lot_rec = None
        if intro > 0:
            if trace is not None:
                lot_rec = {
                    "year": y,
                    "month": m,
                    "credited_kwh": intro,
                    "remaining_kwh": intro,
                    "expired_kwh": 0.0,
                    "expiry_idx": idx + 12,
                }
                trace["lots"].append(lot_rec)
            buckets.append([idx + 12, intro, lot_rec])
            deposited += intro
        need = agg[(y, m)][0]
        if need > 0 or intro > 0:
            used += 1
        period = None
        if trace is not None:
            period = {
                "year": y,
                "month": m,
                "deposit_kwh": intro,
                "import_kwh": need,
                "uncovered_kwh": 0.0,
            }
        for b in buckets:
            if need <= 0:
                break
            take = min(b[1], need)
            b[1] -= take
            need -= take
            if b[2] is not None:
                b[2]["remaining_kwh"] -= take
                trace["allocations"].append(
                    {"year": y, "month": m, "lot": b[2], "amount_kwh": take}
                )
        uncovered += max(0.0, need)
        if period is not None:
            period["uncovered_kwh"] = max(0.0, need)
            trace["periods"].append(period)
        buckets = [b for b in buckets if b[1] > 1e-9]
    bank = 0.0
    for exp_i, bal, lot in buckets:
        if exp_i < cur_idx:
            expired += bal
            if lot is not None:
                lot["expired_kwh"] += bal
        else:
            bank += bal
    detail.update(
        {
            "expired_kwh": round(expired, 2),
            "uncovered_kwh": round(uncovered, 2),
            "months_used": used,
            "deposits_kwh": round(deposited, 2),
        }
    )
    return (round(bank, 2), detail, trace)


def cross_zone_ledger(
    monthly_by_zone,
    coefficient: float,
    today=None,
    *,
    start_idx: int | None = None,
    zone_order=None,
    opening_balances: dict[str, float] | None = None,
    opening_month: tuple[int, int] | None = None,
) -> dict:
    """Global-age FIFO ledger for multi-zone net-metering (OZE art. 4 ust. 5a-5e).

    Rules implemented:
    - 5a: oldest credited energy is consumed first, before the current period;
    - 5b: within the oldest month, the zone's own energy is preferred;
    - 5c: when the oldest month still has energy in another zone, that surplus
      covers the deficit (for two zones there is only one such zone);
    - 5d/5e for >2 zones: ``zone_order`` controls the order in which other
      zones' surpluses are used (caller supplies the OSD variable-rate order).

    ``monthly_by_zone`` is ``{zone: [(year, month, import_kwh, export_kwh), ...]}``.
    Export is credited by ``coefficient`` once (deposited kWh); transfers between
    zones are 1:1 in credited kWh, exactly as the law's Er(o) formula.

    ``opening_balances`` (``{zone: kwh}``) introduces opening warehouse lots
    dated ``opening_month`` (for invoice-date mode). They take part in the same
    global-age FIFO and expire 12 months after that month, so a known invoice
    balance cannot hide a cross-zone deficit or live forever.

    ``start_idx`` (year*12+month) limits the returned ``draw_kwh``/``billed_kwh``
    to the settlement period while still replaying earlier months to build the
    warehouse. ``None`` records the full history.
    """
    from datetime import date as _date

    today = today or _date.today()  # noqa: DTZ011 - project-wide naive local date
    try:
        coeff = float(coefficient)
    except (ValueError, TypeError):
        coeff = 0.8

    zones = list((monthly_by_zone or {}).keys()) or ["L1", "L2"]
    if zone_order is None:
        zone_order = list(zones)
    else:
        zone_order = [z for z in zone_order if z in zones] + [
            z for z in zones if z not in zone_order
        ]

    agg = {z: defaultdict(lambda: [0.0, 0.0]) for z in zones}
    for zone, rows in (monthly_by_zone or {}).items():
        if zone not in agg:
            agg[zone] = defaultdict(lambda: [0.0, 0.0])
        for row in rows or []:
            try:
                y, m, imp, exp = row
                key = (int(y), int(m))
                agg[zone][key][0] += max(0.0, float(imp))
                agg[zone][key][1] += max(0.0, float(exp))
            except (ValueError, TypeError):
                continue
    for zone in opening_balances or {}:
        if zone not in agg:
            agg[zone] = defaultdict(lambda: [0.0, 0.0])
    zones = list(agg.keys())

    all_months = sorted({key for per_zone in agg.values() for key in per_zone})
    cur_idx = today.year * 12 + today.month
    lots = {z: [] for z in zones}
    expired_by_zone = {z: 0.0 for z in zones}
    deposits_by_zone = {z: 0.0 for z in zones}
    draw_by_zone = {z: 0.0 for z in zones}
    billed_by_zone = {z: 0.0 for z in zones}
    allocations: list = []
    used_months: set = set()

    if opening_balances:
        if opening_month is None:
            opening_month = all_months[0] if all_months else None
        if opening_month is not None:
            oy, om = int(opening_month[0]), int(opening_month[1])
            oidx = oy * 12 + om
            for z in zones:
                try:
                    bal = max(0.0, float((opening_balances or {}).get(z, 0.0) or 0.0))
                except (TypeError, ValueError):
                    bal = 0.0
                if bal > 1e-9:
                    lots[z].append(
                        {
                            "year": oy,
                            "month": om,
                            "month_idx": oidx,
                            "expiry_idx": oidx + 12,
                            "credited_kwh": bal,
                            "remaining_kwh": bal,
                            "expired_kwh": 0.0,
                        }
                    )

    def _expire(before_idx: int) -> None:
        for z in zones:
            live = []
            for lot in lots[z]:
                if lot["expiry_idx"] < before_idx:
                    expired_by_zone[z] += lot["remaining_kwh"]
                    lot["expired_kwh"] += lot["remaining_kwh"]
                    lot["remaining_kwh"] = 0.0
                else:
                    live.append(lot)
            lots[z] = live

    for ym in all_months:
        y, m = ym
        idx = y * 12 + m
        if idx > cur_idx:
            break
        _expire(idx)

        for z in zones:
            imp, exp = agg[z].get(ym, (0.0, 0.0))
            intro = float(exp) * coeff
            if intro > 1e-9:
                lots[z].append(
                    {
                        "year": y,
                        "month": m,
                        "month_idx": idx,
                        "expiry_idx": idx + 12,
                        "credited_kwh": intro,
                        "remaining_kwh": intro,
                        "expired_kwh": 0.0,
                    }
                )
                deposits_by_zone[z] += intro
            if imp > 1e-9 or intro > 1e-9:
                used_months.add(ym)

        for zone in zone_order:
            need = float(agg[zone].get(ym, (0.0, 0.0))[0])
            while need > 1e-9:
                live = [
                    (lot["month_idx"], z, lot)
                    for z in zones
                    for lot in lots[z]
                    if lot["remaining_kwh"] > 1e-9
                ]
                if not live:
                    break
                oldest_idx = min(row[0] for row in live)
                choices = [row for row in live if row[0] == oldest_idx]
                own = [row for row in choices if row[1] == zone]
                if own:
                    _, lot_zone, lot = own[0]
                else:
                    by_zone = {row[1]: row for row in choices}
                    lot_zone = next(
                        (z for z in zone_order if z in by_zone), choices[0][1]
                    )
                    lot = by_zone[lot_zone][2]
                take = min(lot["remaining_kwh"], need)
                lot["remaining_kwh"] -= take
                need -= take
                if start_idx is None or idx >= start_idx:
                    draw_by_zone[lot_zone] += take
                    allocations.append(
                        {
                            "year": y,
                            "month": m,
                            "consuming_zone": zone,
                            "lot_zone": lot_zone,
                            "lot_year": lot["year"],
                            "lot_month": lot["month"],
                            "amount_kwh": take,
                        }
                    )
            if need > 1e-9 and (start_idx is None or idx >= start_idx):
                billed_by_zone[zone] += need
        for z in zones:
            lots[z] = [lot for lot in lots[z] if lot["remaining_kwh"] > 1e-9]

    _expire(cur_idx)

    bank_by_zone = {
        z: round(sum(lot["remaining_kwh"] for lot in lots[z]), 2) for z in zones
    }
    expired_total = round(sum(expired_by_zone.values()), 2)
    uncovered_total = round(sum(billed_by_zone.values()), 2)
    deposits_total = round(sum(deposits_by_zone.values()), 2)

    def _zone_detail(z: str) -> dict:
        return {
            "expired_kwh": round(expired_by_zone[z], 2),
            "uncovered_kwh": round(billed_by_zone[z], 2),
            "deposits_kwh": round(deposits_by_zone[z], 2),
            "months_used": len(used_months),
            "bank_kwh": bank_by_zone[z],
            "draw_kwh": round(draw_by_zone[z], 2),
            "billed_kwh": round(billed_by_zone[z], 2),
        }

    out = {
        "bank_kwh": bank_by_zone,
        "bank_kwh_l1": bank_by_zone.get("L1", 0.0),
        "bank_kwh_l2": bank_by_zone.get("L2", 0.0),
        "draw_kwh": {z: round(draw_by_zone[z], 2) for z in zones},
        "billed_kwh": {z: round(billed_by_zone[z], 2) for z in zones},
        "expired_kwh": expired_total,
        "uncovered_kwh": uncovered_total,
        "deposits_kwh": deposits_total,
        "months_used": len(used_months),
        "lots": {
            z: [
                {
                    "year": lot["year"],
                    "month": lot["month"],
                    "credited_kwh": round(lot["credited_kwh"], 3),
                    "remaining_kwh": round(lot["remaining_kwh"], 3),
                    "expired_kwh": round(lot["expired_kwh"], 3),
                }
                for lot in lots[z]
            ]
            for z in zones
        },
        "allocations": allocations,
    }
    if "L1" in zones:
        out["detail_l1"] = _zone_detail("L1")
    if "L2" in zones:
        out["detail_l2"] = _zone_detail("L2")
    return out


def fifo_kwh_bank(monthly_flows, coefficient: float, today=None) -> tuple:
    """Old-system warehouse from monthly flows with real FIFO expiry.

    Args:
        monthly_flows: iterable of (year, month, import_kwh, export_kwh).
        coefficient: prosumer factor (0.8 / 0.7).
        today: reference date (default: today).

    Returns (bank_kwh, detail) where detail holds expired_kwh,
    uncovered_kwh, deposits_kwh (total credited in the live window)
    and months_used. Pure function, unit-tested.
    """
    bank, detail, _ = _run_fifo(monthly_flows, coefficient, today, record=False)
    return (bank, detail)


def fifo_kwh_bank_trace(monthly_flows, coefficient: float, today=None) -> tuple:
    """Same as `fifo_kwh_bank` but also returns per-lot provenance.

    Returns ``(bank_kwh, detail, trace)`` where ``trace`` holds the chronological
    ``lots`` (credited/remaining/expired kWh, expiry month index), the
    ``allocations`` (which month consumed how much of which lot) and the monthly
    ``periods``. Used by the pure domain layer so it shares exactly one
    allocation algorithm with production.
    """
    return _run_fifo(monthly_flows, coefficient, today, record=True)


def fifo_dual_zone_kwh_bank(
    flows_l1, flows_l2, coefficient: float, today=None
) -> tuple[float, dict]:
    """Dual-zone (L1 day / L2 night) old-system warehouse calculation.

    Implements OZE art. 4 ust. 5a-5c: oldest energy first, own zone first at the
    same age, then a surplus from the other zone covers the deficit. The old
    "fully independent zones" rule was a false generalisation from invoices
    where each zone happened to have enough energy (issue #14).
    """
    ledger = cross_zone_ledger(
        {"L1": flows_l1, "L2": flows_l2}, coefficient, today=today
    )
    bank_1 = ledger["bank_kwh_l1"]
    bank_2 = ledger["bank_kwh_l2"]
    total_bank = round(bank_1 + bank_2, 2)
    l1_share = round((bank_1 / total_bank * 100.0), 1) if total_bank > 0 else 0.0
    l2_share = round((bank_2 / total_bank * 100.0), 1) if total_bank > 0 else 0.0
    return total_bank, {
        "bank_kwh_l1": bank_1,
        "bank_kwh_l2": bank_2,
        "bank_l1_share_pct": l1_share,
        "bank_l2_share_pct": l2_share,
        "expired_kwh": ledger["expired_kwh"],
        "uncovered_kwh": ledger["uncovered_kwh"],
        "deposits_kwh": ledger["deposits_kwh"],
        "months_used": ledger["months_used"],
        "draw_kwh": ledger["draw_kwh"],
        "billed_kwh": ledger["billed_kwh"],
        "lots": ledger["lots"],
        "detail_l1": ledger.get("detail_l1", {}),
        "detail_l2": ledger.get("detail_l2", {}),
    }
