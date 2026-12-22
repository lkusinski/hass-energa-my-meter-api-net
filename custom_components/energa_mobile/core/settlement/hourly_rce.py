"""Hourly RCE valuation of net-billing export/deposit (issue #12).

Pure domain helpers, no Home Assistant imports. Energa's classic net-billing
deposit is valued with the monthly volume-weighted RCEm::

    deposit_generated = round2(round2(export_kwh * RCEm) * 1.23)

Some products settle exported energy against hourly PSE RCE prices (PSE
publishes 15-minute intervals; they are averaged to the hour before matching
the hourly Energa series). This module isolates the matching/valuation rule
so it can be verified and wired into ``verify_period`` and the live forecast
without touching the existing monthly-RCEm default.

Invoice rounding observed on real credit-lot evidence (FES/00008..00010):
the net sale value is rounded to grosz first, then multiplied by 1.23 (VAT)
and rounded to grosz again.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Mapping

VAT_MULTIPLIER = Decimal("1.23")


def _round2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _to_decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def hourly_export_from_zones(
    hourly_by_zone: Mapping[str, Mapping[int, float]] | None,
) -> dict[int, float]:
    """Return hourly-netted export (salda ujemne) per UTC epoch-hour.

    Each zone is netted independently per hour: ``max(export - import, 0)``,
    then the zones are summed. Input follows the invoice shape
    ``import_1/import_2/export_1/export_2``; a legacy single-zone
    ``import``/``export`` pair is also accepted. Non-positive hours are
    omitted and malformed values are skipped defensively.
    """
    hourly = hourly_by_zone or {}
    has_zone_keys = any(
        key in hourly for key in ("import_1", "export_1", "import_2", "export_2")
    )
    if has_zone_keys:
        pairs = [
            ("import_1", "export_1"),
            ("import_2", "export_2"),
        ]
    else:
        pairs = [("import", "export")]

    totals: dict[int, float] = {}
    for imp_key, exp_key in pairs:
        imp = hourly.get(imp_key) or {}
        exp = hourly.get(exp_key) or {}
        if not isinstance(imp, Mapping) or not isinstance(exp, Mapping):
            continue
        try:
            keys = {int(ts) for ts in set(imp) | set(exp)}
        except (TypeError, ValueError):
            keys = set()
            for ts in list(imp) + list(exp):
                try:
                    keys.add(int(ts))
                except (TypeError, ValueError):
                    continue
        for ts in keys:
            try:
                imp_v = float(imp.get(ts, imp.get(str(ts), 0.0)) or 0.0)
                exp_v = float(exp.get(ts, exp.get(str(ts), 0.0)) or 0.0)
            except (TypeError, ValueError):
                continue
            excess = exp_v - imp_v
            if excess > 0.0:
                totals[ts] = totals.get(ts, 0.0) + excess

    return {ts: round(kwh, 6) for ts, kwh in sorted(totals.items()) if kwh > 0.0}


def invoice_deposit_credit(net_sale_pln) -> dict[str, float]:
    """Apply Energa's invoice rounding to a net export sale value.

    Returns both the net sale rounded to grosz and the deposit credit
    (``net * 1.23``) rounded to grosz. This reproduces the credit lots seen
    on real 15-minute statements (65.295075 -> 65.30 -> 80.32).
    """
    value = _to_decimal(net_sale_pln)
    if value is None:
        value = Decimal("0")
    net = _round2(value)
    gross = _round2(net * VAT_MULTIPLIER)
    return {
        "net_sale_pln": float(net),
        "deposit_generated_pln": float(gross),
    }


def rce_sale_value(
    export_kwh_by_interval: Mapping[int, float] | None,
    rce_pln_kwh_by_interval: Mapping[int, float] | None,
) -> dict:
    """Value exported energy against RCE prices on matching intervals.

    Keys are UTC epoch seconds of the interval start. With two 15-minute
    series (PSE ``rce-pln`` and Energa's detailed settlement) this is the
    exact invoice rule::

        value = SUM_t export_kwh_t * max(0, RCE_t)

    Negative RCE is treated as 0 PLN/kWh for that settlement period (OZE
    rule, confirmed in Energa invoice guides). Every interval with positive
    export must have a price; otherwise ``covered=False`` and
    ``deposit_generated_pln=None`` so the caller can fall back to monthly
    RCEm instead of billing a partial amount.

    ``net_sale_pln`` and ``deposit_generated_pln`` use Energa's credit-lot
    rounding: net sale rounded to grosz first, then ×1.23 and rounded again.
    """
    export = export_kwh_by_interval or {}
    rce = rce_pln_kwh_by_interval or {}

    missing: list[int] = []
    matched_kwh = Decimal("0")
    raw_net = Decimal("0")
    missing_set: set[int] = set()

    for ts in sorted(export, key=lambda x: int(x)):
        try:
            key_int = int(ts)
            kwh = _to_decimal(export[ts]) or Decimal("0")
        except (TypeError, ValueError):
            continue
        if kwh <= 0:
            continue
        price = None
        for key in (key_int, str(key_int)):
            if key in rce:
                price = _to_decimal(rce.get(key))
                if price is not None:
                    break
        if price is None:
            if key_int not in missing_set:
                missing_set.add(key_int)
                missing.append(key_int)
            continue
        effective_price = max(Decimal("0"), price)
        matched_kwh += kwh
        raw_net += kwh * effective_price

    matched_kwh_r = matched_kwh.quantize(Decimal("0.000001"))
    raw_net_r = raw_net.quantize(Decimal("0.000001"))
    weighted = (
        (raw_net / matched_kwh).quantize(Decimal("0.000001"))
        if matched_kwh > 0
        else Decimal("0")
    )
    credit = invoice_deposit_credit(raw_net) if not missing else None
    covered = not missing
    return {
        "covered": covered,
        "matched_kwh": float(matched_kwh_r),
        "missing_hours": missing,
        "raw_net_pln": float(raw_net_r),
        "net_sale_pln": credit["net_sale_pln"] if credit else None,
        "deposit_generated_pln": (credit["deposit_generated_pln"] if credit else None),
        "weighted_price_pln_kwh": float(weighted),
    }


def hourly_rce_sale_value(
    export_kwh_by_hour: Mapping[int, float] | None,
    hourly_rce_pln_kwh: Mapping[int, float] | None,
) -> dict:
    """Value hourly exports with hourly effective RCE (compat helper)."""
    return rce_sale_value(export_kwh_by_hour, hourly_rce_pln_kwh)


def hourly_rce_sale_from_zones(
    hourly_by_zone: Mapping[str, Mapping[int, float]] | None,
    hourly_rce_pln_kwh: Mapping[int, float] | None,
) -> dict:
    """Convenience wrapper: hourly zone flows -> hourly RCE valuation."""
    export = hourly_export_from_zones(hourly_by_zone)
    return hourly_rce_sale_value(export, hourly_rce_pln_kwh)


__all__ = [
    "VAT_MULTIPLIER",
    "hourly_export_from_zones",
    "hourly_rce_sale_from_zones",
    "hourly_rce_sale_value",
    "invoice_deposit_credit",
    "rce_sale_value",
]
