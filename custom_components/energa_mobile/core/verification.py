"""Pure invoice reconstruction for an arbitrary period (Faza 1).

Rebuilds a seller invoice (Grupa Orlen/Energa) for a user-supplied period
from hourly recorder statistics. No Home Assistant imports here, so the
whole salda -> invoice pipeline stays unit-testable against real invoices.

Pipeline (matches the live bill sensors):

    hourly_by_zone  ->  tariff.bill_saldos
                    ->  tariff.mtd_invoice_bases(old_system=...)
                    ->  tariff.compute_bill

Faza 1 scope / deliberate limitations:
- Data source is the HA recorder hourly statistics of the integration's
  ``*_stats`` energy sensors or the Energa API (Faza 2, service layer).
- RCEm is supplied by the caller (coordinator cache / Options / last known).
  Per-month historical PSE tables are resolved by the service layer
  (``api.async_fetch_official_rcem_map``) and passed in for the net-billing
  opening deposit.
- Opening balances are supported through ``bank_open_1/2`` (net-metering
  warehouse, reconstructed by the service from prior monthly flows with
  :func:`opening_bank_from_monthly_flows`) and ``deposit_open_pln``
  (net-billing, reconstructed with :func:`opening_deposit_from_monthly_flows`
  — a monetary FIFO 12-month ledger priced with per-month RCEm). When they are
  unknown the result is still returned with ``coverage_unknown=True`` and a
  warning instead of pretending invoice parity.
- Fee tables are the current ones; historical tariff tables are not yet
  versioned. Pass ``fees`` explicitly to pin a table.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..settlement import deposit_valid_until, fifo_kwh_bank
from ..tariff import (
    G12W_DEFAULT_FEES,
    bill_saldos,
    compute_bill,
    mtd_invoice_bases,
)
from .settlement.fifo_engine import cross_zone_ledger

# Data sources returned by the verify_period service (Faza 2).
SOURCE_ENERGA_API = "energa_api"
SOURCE_RECORDER = "recorder_hourly"

# Hourly kWh data sources surfaced as ``kwh_source`` (Bug A, v1.9.3-beta.2).
# Precedence: ``override`` (service-call hourly) -> ``canonical`` (SQLite
# ``interval_reading``) -> ``recorder`` (HA long-term statistics) -> ``api``
# (Energa ``mchart`` day-by-day). The canonical series is the single source of
# truth once it covers the whole period (per zone, hourly).
KWH_SOURCE_OVERRIDE = "override"
KWH_SOURCE_CANONICAL = "canonical"
KWH_SOURCE_RECORDER = "recorder"
KWH_SOURCE_API = "api"

# Opening-balance precedence returned by the verify_period service (Faza 4).
# ``override`` (service call) > ``canonical`` (SQLite snapshots) >
# ``recorder``/``api`` (recomputed from the flow history).
OPENING_SOURCE_OVERRIDE = "override"
OPENING_SOURCE_CANONICAL = "canonical"
OPENING_SOURCE_RECORDER = "recorder"
OPENING_SOURCE_API = "api"

# Mapping from the internal Faza-2 source label (``energa_api`` /
# ``recorder_hourly``) to the ``kwh_source`` vocabulary
# (``api`` / ``recorder``). Keeps the Faza-2 ``source`` contract intact while
# exposing the hourly source with the documented ``kwh_source`` values.
KWH_SOURCE_BY_PERIOD_SOURCE = {
    SOURCE_ENERGA_API: KWH_SOURCE_API,
    SOURCE_RECORDER: KWH_SOURCE_RECORDER,
}

# Zones of the ``CanonicalStorage`` ``interval_reading`` table exposed by the
# Energa live/history paths. These are *hourly*, so the canonical series can
# fully replace the recorder/API series when every required zone is present.
CANONICAL_HOURLY_REGISTERS = ("import_1", "import_2", "export_1", "export_2")

# Rule version stamped on canonical opening snapshots so a later read can tell
# them apart from real FIFO lots produced by the settlement engines.
CANONICAL_OPENING_RULE = "opening_snapshot_v1"

# kWh bases surfaced in the response (all JSON-serialisable floats).
# ``gross_1/2`` are kept for backward compatibility; ``gross_import_1/2``
# is the invoice-aligned name. ``cover_1/2`` is the warehouse coverage.
PERIOD_KWH_KEYS = (
    "saldo_plus_1",
    "saldo_plus_2",
    "saldo_minus_1",
    "saldo_minus_2",
    "gross_1",
    "gross_2",
    "gross_import_1",
    "gross_import_2",
    "overlap_1",
    "overlap_2",
    "cover_1",
    "cover_2",
)

# Default opust coefficient when the caller does not provide one.
DEFAULT_COEFFICIENT = 0.8


def has_two_zones(hourly_by_zone: dict) -> bool:
    """True when the hourly series carries a second metering zone."""
    hourly = hourly_by_zone or {}
    return bool(hourly.get("import_2") or hourly.get("export_2"))


def parse_period_date(value) -> date | None:
    """Parse a date/datetime/ISO string into a ``date`` (or ``None``).

    Accepts ``date``/``datetime`` objects and strings starting with
    ``YYYY-MM-DD`` (an ISO datetime suffix is ignored). Garbage returns
    ``None`` instead of raising so UI/service code stays defensive.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date(int(text[0:4]), int(text[5:7]), int(text[8:10]))
        except (ValueError, TypeError):
            return None
    try:
        return date.fromisoformat(text)
    except (ValueError, TypeError):
        return None


def format_period_date(value) -> str | None:
    """Normalise any accepted date value to ``YYYY-MM-DD`` (or ``None``)."""
    parsed = parse_period_date(value)
    return parsed.isoformat() if parsed is not None else None


def canonical_opening_lot_id(
    ppe_id: str, unit: str, zone: str, reference_date: date
) -> str:
    """Deterministic id of a canonical opening-balance snapshot lot.

    One snapshot is stored per (PPE, unit, zone, reference date). The
    reference date is the period start (the *moment* the balance describes),
    so re-running the same period reuses the first computed snapshot instead
    of recomputing it.
    """
    return f"open_{ppe_id}_{unit}_{zone}_{reference_date.isoformat()}"


def openings_from_canonical_lots(
    lots,
    *,
    unit: str,
    zones,
    reference_date: date,
) -> dict | None:
    """Opening balances (per zone) from canonical snapshot lots.

    Returns ``{zone: float}`` when *every* requested zone has a snapshot lot
    for ``reference_date`` (rule version :data:`CANONICAL_OPENING_RULE`),
    otherwise ``None`` so the caller falls back to the recorder/API. Pure and
    defensive: lots may be any object exposing ``unit``/``zone``/``assigned_at``/
    ``remaining_amount``/``rule_version`` (duck-typed for unit-testing).
    """
    wanted = {str(zone) for zone in (zones or [])}
    if not wanted:
        return None
    out: dict = {}
    for lot in lots or []:
        try:
            if str(getattr(lot, "unit", "")) != unit:
                continue
            if str(getattr(lot, "rule_version", "")) != CANONICAL_OPENING_RULE:
                continue
            assigned = getattr(lot, "assigned_at", None)
            if isinstance(assigned, datetime):
                assigned = assigned.date()
            if assigned != reference_date:
                continue
            zone = str(getattr(lot, "zone", ""))
            if zone not in wanted:
                continue
            out[zone] = float(getattr(lot, "remaining_amount", 0.0) or 0.0)
        except (ValueError, TypeError, AttributeError):
            continue
    if wanted.issubset(out):
        return out
    return None


def period_is_historical(start, end, *, today: date | None = None) -> bool:
    """True when the period ended before ``today`` (safe to serve from API).

    ``end`` is inclusive here; a period ending today is *not* historical
    because the current day may still be incomplete.
    """
    start_date = parse_period_date(start)
    end_date = parse_period_date(end)
    if start_date is None or end_date is None:
        return False
    ref = today if today is not None else date.today()
    return end_date < ref


def choose_period_source(
    *,
    api_available: bool,
    historical: bool,
    recorder_empty: bool,
) -> str:
    """Pick the preferred data source for one verification call.

    The Energa API is preferred when a concrete meter + entry are known and
    the period is historical, or whenever the recorder has no data at all
    (e.g. HA was installed after the period). Otherwise the recorder series
    is used. Callers still fall back if the API returns nothing.
    """
    if api_available and (historical or recorder_empty):
        return SOURCE_ENERGA_API
    return SOURCE_RECORDER


def kwh_source_for_period_source(period_source: str | None) -> str:
    """Map a Faza-2 ``source`` label to the documented ``kwh_source`` value."""
    return KWH_SOURCE_BY_PERIOD_SOURCE.get(period_source, KWH_SOURCE_RECORDER)


def expected_hour_epochs(start, end, tz=None) -> set[int]:
    """Return every UTC epoch-hour inside the local ``[start, end)`` window.

    Epoch-hour keys are UTC hour starts. Walking from local midnight to local
    midnight in UTC yields 23/24/25 slots across DST transitions, exactly like
    the Energa hourly series. Invalid or empty bounds return an empty set.
    """
    start_date = parse_period_date(start)
    end_date = parse_period_date(end)
    if start_date is None or end_date is None or end_date <= start_date:
        return set()
    zone_info = tz
    if zone_info is None:
        from zoneinfo import ZoneInfo

        zone_info = ZoneInfo("Europe/Warsaw")
    start_utc = datetime.combine(start_date, time.min, tzinfo=zone_info).astimezone(
        timezone.utc
    )
    end_utc = datetime.combine(end_date, time.min, tzinfo=zone_info).astimezone(
        timezone.utc
    )
    hours: set[int] = set()
    cursor = start_utc
    while cursor < end_utc:
        hours.add(int(cursor.timestamp()))
        cursor += timedelta(hours=1)
    return hours


def canonical_missing_hours(
    canonical_hourly: dict,
    zones: list,
    *,
    start,
    end,
    tz=None,
) -> dict[str, list[int]]:
    """Return ``{register: sorted missing epoch-hours}`` for the period.

    ``canonical_hourly`` is the ``{register: {epoch_hour: kWh}}`` shape read by
    :func:`services._read_canonical_hourly`. An empty dict means every required
    register has a reading in every expected UTC hour of the local period.
    Unparseable bounds return an empty dict (callers check coverage first).
    """
    wanted = [str(zone) for zone in (zones or []) if zone]
    expected = expected_hour_epochs(start, end, tz=tz)
    if not wanted or not expected:
        return {}
    missing: dict[str, list[int]] = {}
    for zone in wanted:
        series = (canonical_hourly or {}).get(zone) or {}
        present: set[int] = set()
        for key in series:
            try:
                present.add(int(float(key)))
            except (ValueError, TypeError):
                continue
        gaps = expected - present
        if gaps:
            missing[zone] = sorted(gaps)
    return missing


def canonical_series_covers_period(
    canonical_hourly: dict,
    zones: list,
    *,
    start,
    end,
    tz=None,
) -> bool:
    """True when canonical hourly readings cover every hour of ``[start, end)``.

    Bug A guard: the canonical SQLite ``interval_reading`` series is only a
    valid replacement for the recorder/API series when, for **every** required
    zone, it has a reading for **every hour** of the period. Checking only one
    reading per day missed hour-level gaps (e.g. 11 missing export hours in
    11.2026), producing a wrong invoice from a partial canonical series.

    ``start``/``end`` may be ``date``/``datetime``/ISO strings; the window is
    half-open (``end`` exclusive). Epoch-hour keys are UTC hour starts and DST
    days contain 23/24/25 hours. Pure and defensive: anything unparseable
    returns ``False`` so the caller falls back.
    """
    wanted = [str(zone) for zone in (zones or []) if zone]
    if not wanted:
        return False
    start_date = parse_period_date(start)
    end_date = parse_period_date(end)
    if start_date is None or end_date is None or end_date <= start_date:
        return False
    expected = expected_hour_epochs(start_date, end_date, tz=tz)
    if not expected:
        return False
    for zone in wanted:
        series = (canonical_hourly or {}).get(zone) or {}
        present: set[int] = set()
        for key in series:
            try:
                present.add(int(float(key)))
            except (ValueError, TypeError):
                continue
        if not expected.issubset(present):
            return False
    return True


def _epoch_hour_date(value, tz=None):
    """Local date of an epoch-seconds/hour key, or ``None`` when unparseable."""
    try:
        moment = datetime.fromtimestamp(int(float(value)), tz=timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    if tz is not None:
        moment = moment.astimezone(tz)
    return moment.date()


def canonical_series_has_zones(canonical_hourly: dict) -> bool:
    """True when the canonical series carries a real second metering zone."""
    canonical = canonical_hourly or {}
    return bool(canonical.get("import_2") or canonical.get("export_2"))


def deposit_rcem_month(year: int, month: int) -> tuple[int, int]:
    """Calendar month ``(year, month)`` immediately before the given one.

    Bug B: the seller credits the generated deposit with the RCEm of the month
    **preceding** the delivery month (M-1). ``deposit_rcem_month(2026, 1)`` is
    therefore ``(2025, 12)``.
    """
    if month <= 1:
        return (int(year) - 1, 12)
    return (int(year), int(month) - 1)


def deposit_rcem_from_table(
    monthly_rcem: dict,
    year: int,
    month: int,
    *,
    fallback: float | None = None,
) -> tuple[float | None, bool]:
    """RCEm of the preceding month (M-1) for a delivery month, else M.

    Bug B investigation helper — **not applied by the service by default**.
    The seller's generated-deposit rate looked like it might be the RCEm of
    the month *before* delivery (M-1), but the on-invoice evidence disproves a
    blanket rule: Bursztynowa 06.2026 used 0.19248 and 08.2026 used 0.19880,
    while PSE RCEm was 0.19137/0.26288 (M-1) and 0.27320/0.29453 (M) — neither
    matches. Agrestowa/Wiśniowa use PSE RCEm(M) = RCEm(M-1). The service
    therefore keeps the period RCEm and only accepts the seller rate via the
    explicit ``rcem_deposit_pln`` override.

    Kept as a pure, tested utility: returns ``(value, fell_back)`` where
    ``value`` is the M-1 RCEm when present (``fell_back=False``), otherwise the
    delivery month's own RCEm (``fell_back=True``), otherwise ``fallback``.
    """
    table = monthly_rcem or {}
    prev = deposit_rcem_month(year, month)
    if prev in table:
        try:
            return float(table[prev]), False
        except (ValueError, TypeError):
            pass
    own = table.get((int(year), int(month)))
    if own is not None:
        try:
            return float(own), True
        except (ValueError, TypeError):
            pass
    return (float(fallback) if fallback is not None else None), True


_TZ_WARSAW = ZoneInfo("Europe/Warsaw")


def _monthly_flows_from_hourly(hourly_by_zone: dict) -> dict:
    """Aggregate hourly import/export series into local calendar months."""
    out: dict = {}
    for key, series in (hourly_by_zone or {}).items():
        for ts, value in (series or {}).items():
            try:
                dt = datetime.fromtimestamp(float(ts), tz=_TZ_WARSAW)
                amount = max(0.0, float(value))
            except (TypeError, ValueError, OSError):
                continue
            row = out.setdefault((dt.year, dt.month), {})
            row[key] = row.get(key, 0.0) + amount
    return out


def build_period_invoice(
    hourly_by_zone: dict,
    *,
    fees: dict,
    rcem: float,
    months: int = 1,
    old_system: bool = False,
    deposit_open_pln: float | None = None,
    deposit_rcem: float | None = None,
    cover_day: float = 0.0,
    cover_night: float = 0.0,
    bank_open_1: float | None = None,
    bank_open_2: float | None = None,
    prior_monthly_flows: dict | None = None,
    prosumer_coefficient: float | None = None,
    tariff: str | None = None,
    is_prosumer: bool = True,
    abonament_months: int | None = None,
) -> dict:
    """Build the full invoice breakdown for one meter and one period.

    Args:
        hourly_by_zone: ``{"import_1": {epoch_hour: kWh},
            "export_1": {...}, "import_2": {...}, "export_2": {...}}``
            (single-zone meters only provide the ``_1`` keys).
        fees: fee table (see :data:`tariff.G12W_DEFAULT_FEES`).
        rcem: market price used to value exported energy (PLN/kWh).
        months: number of monthly fixed fees to charge.
        old_system: ``True`` for net-metering (coefficient >= 0.7); excise is
            then charged on the gross import and no PLN deposit is applied.
        deposit_open_pln: explicit **opening** deposit balance (net-billing).
            ``None`` means it could not be reconstructed → ``deposit_open`` is
            reported as ``null`` and ``coverage_unknown`` is set.
        deposit_rcem: optional RCEm (PLN/kWh) used **only** to value the
            deposit *generated* in this period (``export × RCEm × 1.23``).
            Sellers may credit the deposit with the market price of a
            different month than the energy itself, so this can be set
            independently of ``rcem`` (which still labels the result). ``None``
            keeps using ``rcem`` for backward compatibility.
        cover_day/cover_night: explicit warehouse coverage (net-metering
            only). When ``bank_open_1/2`` are given the coverage is computed
            as ``min(bank_open, salda dodatnie)`` and the explicit values act
            as a lower bound.
        bank_open_1/bank_open_2: warehouse level at the start of the period
            (net-metering). ``None`` = unknown (no history); if both are
            ``None`` and no explicit ``cover_*`` is given the result carries
            ``coverage_unknown=True`` and a warning, but is still returned.
        prosumer_coefficient: opust used to refresh the warehouse (display).
        tariff: tariff string recorded in the result.
        abonament_months: optional override for the number of abonament
            charges when the seller bills a different count than the period
            months (e.g. issue #9 invoice: 2-month period, 1 abonament).
            The remaining fixed fees still use ``months``.

    Returns:
        Invoice dict (net PLN lines) with the hourly ``kwh`` bases plus
        ``rcem``, ``months``, ``old_system``, the full invoice line items
        (sale / excise / distribution / deposit), ``coverage_unknown`` and
        ``warnings``. ``compute_bill`` output is preserved; every value is
        JSON-serialisable.
    """
    hourly = hourly_by_zone or {}
    saldos = bill_saldos(hourly)
    has_zones = has_two_zones(hourly)

    bases = mtd_invoice_bases(saldos, has_zones=has_zones, old_system=old_system)

    import_day = float(bases["import_day"])
    import_night = float(bases["import_night"]) if has_zones else 0.0

    try:
        coefficient = float(
            prosumer_coefficient
            if prosumer_coefficient is not None
            else DEFAULT_COEFFICIENT
        )
    except (ValueError, TypeError):
        coefficient = DEFAULT_COEFFICIENT

    warnings: list[str] = []
    coverage_unknown = False

    # A one-way consumer (no export) is NOT a prosumer: it must be labelled
    # ``consumer`` and must never emit deposit/warehouse "opening balance"
    # warnings — there is no deposit to reconstruct. ``old_system`` stays
    # False for a consumer (coefficient 0.0), so it is passed explicitly.
    if not is_prosumer:
        from ..settlement import settlement_system_name

        res = compute_bill(
            import_day=bases["import_day"],
            import_night=bases["import_night"],
            export_kwh=bases["export"],
            rcem=rcem,
            fees=fees,
            months=months,
            cover_day=0.0,
            cover_night=0.0,
            deposit_pln=0.0,
            deposit_generated=0.0,
            excise_day=bases["excise_day"],
            excise_night=bases["excise_night"],
            add_excise=bases["add_excise"],
            abonament_months=abonament_months,
        )
        kwh = {key: float(saldos.get(key, 0.0)) for key in PERIOD_KWH_KEYS}
        kwh["gross_import_1"] = float(saldos.get("gross_1", 0.0))
        kwh["gross_import_2"] = float(saldos.get("gross_2", 0.0))
        kwh["cover_1"] = 0.0
        kwh["cover_2"] = 0.0
        out = dict(res)
        out["kwh"] = kwh
        out["rcem"] = float(rcem or 0.0)
        out["rcem_deposit"] = float(rcem or 0.0)
        out["months"] = max(1, int(months))
        out["old_system"] = False
        out["system"] = settlement_system_name(False, False)
        out["tariff"] = tariff
        out["prosumer_coefficient"] = coefficient
        out["kwh_source"] = bases["source"]
        out["coverage_unknown"] = False
        out["warnings"] = list(warnings)
        out["deposit_open"] = 0.0
        return out

    # --- Opening warehouse (net-metering) -------------------------------
    bank_known = bank_open_1 is not None or bank_open_2 is not None
    bank_1 = max(0.0, float(bank_open_1)) if bank_open_1 is not None else 0.0
    bank_2 = max(0.0, float(bank_open_2)) if bank_open_2 is not None else 0.0
    explicit_cover = (
        max(0.0, float(cover_day or 0.0)) > 0.0
        or max(0.0, float(cover_night or 0.0)) > 0.0
    )

    export_credit_1 = 0.0
    export_credit_2 = 0.0
    if old_system:
        cover_day = max(0.0, float(cover_day or 0.0))
        cover_night = max(0.0, float(cover_night or 0.0))
        # Current-period hourly-netted export is credited to the warehouse
        # immediately (opust), so it can cover this period's import even when
        # bank_open is 0 (issue #9). The seller prints whole-kWh figures, so
        # round the corrected export to kWh before netting it (invoice
        # 09-10.2026: 346 x 0,8 = 276,8 -> 277 kWh; 07-08: 668 x 0,8 -> 534).
        export_credit_1 = float(
            round(float(round(float(saldos.get("saldo_minus_1", 0.0)))) * coefficient)
        )
        export_credit_2 = float(
            round(float(round(float(saldos.get("saldo_minus_2", 0.0)))) * coefficient)
        )

        cross_zone_used = False
        bank_close_override_1: float | None = None
        bank_close_override_2: float | None = None
        if has_zones and prior_monthly_flows is not None:
            try:
                period_monthly = _monthly_flows_from_hourly(hourly)
                all_ts = [
                    float(ts) for series in hourly.values() for ts in (series or {})
                ]
                if all_ts:
                    first_dt = datetime.fromtimestamp(min(all_ts), tz=_TZ_WARSAW)
                    last_dt = datetime.fromtimestamp(max(all_ts), tz=_TZ_WARSAW)
                    if first_dt.day == 1 and first_dt.hour == 0:
                        start_ym = (first_dt.year, first_dt.month)
                        combined = {
                            ym: row
                            for ym, row in (prior_monthly_flows or {}).items()
                            if ym < start_ym
                        }
                        combined.update(period_monthly)

                        def _flows(zone: str) -> list:
                            suffix = "1" if zone == "L1" else "2"
                            rows = []
                            for (y, m), row in combined.items():
                                imp = row.get(f"import_{suffix}")
                                exp = row.get(f"export_{suffix}")
                                if imp is None:
                                    imp = (
                                        row.get("import", 0.0) if zone == "L1" else 0.0
                                    )
                                if exp is None:
                                    exp = (
                                        row.get("export", 0.0) if zone == "L1" else 0.0
                                    )
                                rows.append(
                                    (y, m, float(imp or 0.0), float(exp or 0.0))
                                )
                            return rows

                        ledger = cross_zone_ledger(
                            {"L1": _flows("L1"), "L2": _flows("L2")},
                            coefficient,
                            today=last_dt.date(),
                            start_idx=start_ym[0] * 12 + start_ym[1],
                        )
                        billed_1 = float(ledger["billed_kwh"].get("L1", 0.0))
                        billed_2 = float(ledger["billed_kwh"].get("L2", 0.0))
                        cover_day = max(0.0, import_day - billed_1)
                        cover_night = max(0.0, import_night - billed_2)
                        bank_close_override_1 = float(ledger["bank_kwh_l1"])
                        bank_close_override_2 = float(ledger["bank_kwh_l2"])
                        cross_zone_used = True
                        bank_known = True
                        coverage_unknown = False
            except Exception:
                cross_zone_used = False
                bank_close_override_1 = None
                bank_close_override_2 = None

        if bank_known:
            # Warehouse covers up to the hourly-netted positive balance.
            available_day = bank_1 + export_credit_1
            available_night = bank_2 + export_credit_2
            if not cross_zone_used:
                cover_day = max(cover_day, min(available_day, import_day))
                cover_night = max(cover_night, min(available_night, import_night))
        elif explicit_cover:
            coverage_unknown = False
        else:
            coverage_unknown = True
            warnings.append(
                "Brak historii magazynu (net-metering): nie odtworzono stanu "
                "banku na początek okresu — pokrycie z magazynu przyjęto 0 kWh, "
                "a kwota do zapłaty może być zawyżona."
            )
        deposit_generated = 0.0
        deposit_open_out: float | None = 0.0
        deposit_total = 0.0
    else:
        cover_day = max(0.0, float(cover_day or 0.0))
        cover_night = max(0.0, float(cover_night or 0.0))

    # --- Opening deposit (net-billing) ----------------------------------
    if not old_system:
        if deposit_open_pln is None:
            deposit_open_calc = 0.0
            deposit_open_out = None
            coverage_unknown = True
            warnings.append(
                "Brak salda początkowego depozytu (net-billing): nie odtworzono "
                "wolnych środków z poprzednich okresów — kwota do zapłaty może "
                "się różnić od faktury."
            )
        else:
            deposit_open_calc = max(0.0, float(deposit_open_pln))
            deposit_open_out = deposit_open_calc
        deposit_price = (
            float(deposit_rcem) if deposit_rcem is not None else float(rcem or 0.0)
        )
        deposit_generated = _round2(float(bases["export"]) * deposit_price * 1.23)
        deposit_total = _round2(deposit_open_calc + deposit_generated)

    excise_day = float(bases["excise_day"])
    excise_night = float(bases["excise_night"])
    if old_system and is_prosumer:
        # Energa's net-metering invoice charges excise on physical import minus
        # the energy actually billed after warehouse coverage (the printed
        # "nakładka" on FES: 864 - 234 = 630 kWh; 1034 - 715 = 319 kWh).
        excise_day = float(
            round(max(0.0, excise_day - max(0.0, import_day - cover_day)))
        )
        excise_night = float(
            round(max(0.0, excise_night - max(0.0, import_night - cover_night)))
        )

    res = compute_bill(
        import_day=bases["import_day"],
        import_night=bases["import_night"],
        export_kwh=bases["export"],
        rcem=rcem,
        fees=fees,
        months=months,
        cover_day=cover_day,
        cover_night=cover_night,
        deposit_pln=deposit_total,
        deposit_generated=deposit_generated,
        excise_day=excise_day,
        excise_night=excise_night,
        add_excise=bases["add_excise"],
        abonament_months=abonament_months,
    )

    kwh = {key: float(saldos.get(key, 0.0)) for key in PERIOD_KWH_KEYS}
    # Invoice-aligned aliases and warehouse coverage/bank state.
    kwh["gross_import_1"] = float(saldos.get("gross_1", 0.0))
    kwh["gross_import_2"] = float(saldos.get("gross_2", 0.0))
    kwh["cover_1"] = round(cover_day, 3)
    kwh["cover_2"] = round(cover_night, 3)
    if old_system:
        kwh["bank_open_1"] = bank_1 if bank_known else None
        kwh["bank_open_2"] = bank_2 if bank_known else None
        kwh["bank_close_1"] = (
            round(
                max(
                    0.0,
                    bank_close_override_1
                    if bank_close_override_1 is not None
                    else bank_1 + export_credit_1 - cover_day,
                ),
                3,
            )
            if bank_known
            else None
        )
        kwh["bank_close_2"] = (
            round(
                max(
                    0.0,
                    bank_close_override_2
                    if bank_close_override_2 is not None
                    else bank_2 + export_credit_2 - cover_night,
                ),
                3,
            )
            if bank_known
            else None
        )

    out = dict(res)
    out["kwh"] = kwh
    out["rcem"] = float(rcem or 0.0)
    out["rcem_deposit"] = (
        float(deposit_rcem) if deposit_rcem is not None else float(rcem or 0.0)
    )
    out["months"] = max(1, int(months))
    out["old_system"] = bool(old_system)
    from ..settlement import settlement_system_name

    out["system"] = settlement_system_name(True, bool(old_system))
    out["tariff"] = tariff
    out["prosumer_coefficient"] = coefficient
    out["kwh_source"] = bases["source"]
    out["coverage_unknown"] = bool(coverage_unknown)
    out["warnings"] = list(warnings)
    # Explicit opening deposit (None = unknown) overrides compute_bill's
    # derived value (which assumes 0 when it cannot know the opening).
    out["deposit_open"] = deposit_open_out
    return out


def _round2(value: float) -> float:
    """Round to grosze with the invoice ROUND_HALF_UP convention."""
    from decimal import ROUND_HALF_UP, Decimal

    return float(
        Decimal(str(float(value))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def _sum_series(series) -> float:
    """Sum a ``{ts: kWh}`` series defensively (non-numeric -> 0)."""
    total = 0.0
    for value in (series or {}).values():
        try:
            total += float(value)
        except (ValueError, TypeError):
            continue
    return total


def opening_bank_from_monthly_flows(
    monthly_flows: dict,
    coefficient: float,
    *,
    has_zones: bool = False,
    period_start=None,
    initial_1: float = 0.0,
    initial_2: float = 0.0,
) -> tuple[float | None, float | None, dict]:
    """Warehouse level at the start of a period from prior monthly flows.

    Replays the Energa net-metering FIFO 12-month rule over the monthly
    import/export flows that precede ``period_start``. The reference month is
    the period-start month, so a mid-month start includes the flows already
    elapsed in that month (the month's expiry index is unchanged).

    Args:
        monthly_flows: ``{(year, month): {"import_1"/"export_1"/...}}``
            (single-zone flows may use ``import``/``export``).
        coefficient: opust (0.8 / 0.7).
        has_zones: use the per-zone suffixes when True.
        period_start: date/datetime of the period start.
        initial_1/initial_2: explicit starting balances added to the FIFO
            result (e.g. from a known invoice cut-off).

    Returns:
        ``(bank_1, bank_2, detail)``. Both banks are ``None`` when there is
        no usable history at all (so the caller reports ``coverage_unknown``).
    """
    ref = period_start
    if isinstance(ref, datetime):
        ref = ref.date()
    if not isinstance(ref, date):
        ref = date.today()

    def _zone_flows(imp_key: str, exp_key: str) -> list:
        flows: list = []
        # No sort here: fifo_kwh_bank sorts by (year, month) internally;
        # unsorted/mixed keys must not raise.
        for key in list(monthly_flows or {}):
            try:
                year, month = int(key[0]), int(key[1])
            except (TypeError, ValueError, IndexError):
                continue
            row = monthly_flows.get(key) or {}
            try:
                imp = max(0.0, float(row.get(imp_key, 0.0) or 0.0))
            except (ValueError, TypeError):
                imp = 0.0
            try:
                exp = max(0.0, float(row.get(exp_key, 0.0) or 0.0))
            except (ValueError, TypeError):
                exp = 0.0
            flows.append((year, month, imp, exp))
        return flows

    if has_zones:
        flows_1 = _zone_flows("import_1", "export_1")
        flows_2 = _zone_flows("import_2", "export_2")
    else:
        flows_1 = _zone_flows("import", "export")
        flows_2 = []

    has_data = any(imp > 0 or exp > 0 for _y, _m, imp, exp in (flows_1 + flows_2))
    if not has_data:
        return (None, None, {"months_used": 0, "has_data": False})

    try:
        coeff = float(coefficient)
    except (ValueError, TypeError):
        coeff = DEFAULT_COEFFICIENT

    if has_zones:
        ledger = cross_zone_ledger({"L1": flows_1, "L2": flows_2}, coeff, today=ref)
        bank_1 = ledger["bank_kwh_l1"]
        bank_2 = ledger["bank_kwh_l2"]
        months_used = ledger["months_used"]
        expired = ledger["expired_kwh"]
        uncovered = ledger["uncovered_kwh"]
        lots = ledger.get("lots", {})
    else:
        bank_1, detail_1 = fifo_kwh_bank(flows_1, coeff, today=ref)
        bank_2 = 0.0
        months_used = detail_1.get("months_used", 0)
        expired = detail_1.get("expired_kwh", 0.0)
        uncovered = detail_1.get("uncovered_kwh", 0.0)
        lots = {}
    bank_1 = round(max(0.0, bank_1) + max(0.0, float(initial_1 or 0.0)), 3)
    bank_2 = round(max(0.0, bank_2) + max(0.0, float(initial_2 or 0.0)), 3)
    detail = {
        "bank_kwh_l1": bank_1,
        "bank_kwh_l2": bank_2,
        "months_used": months_used,
        "expired_kwh": round(expired, 2),
        "uncovered_kwh": round(uncovered, 2),
        "has_data": True,
        "lots": lots,
    }
    return (bank_1, bank_2, detail)


def _monthly_flow_row(row: dict) -> tuple[float, float, float, float]:
    """Split a monthly flow row into (imp1, imp2, exp1, exp2), defensively."""

    def _num(name: str) -> float:
        try:
            return max(0.0, float(row.get(name, 0.0) or 0.0))
        except (ValueError, TypeError):
            return 0.0

    if any(k in row for k in ("import_1", "import_2", "export_1", "export_2")):
        return (_num("import_1"), _num("import_2"), _num("export_1"), _num("export_2"))
    return (_num("import"), 0.0, _num("export"), 0.0)


def opening_deposit_from_monthly_flows(
    monthly_flows: dict,
    monthly_rcem: dict | None = None,
    fees: dict | None = None,
    *,
    period_start=None,
    fallback_rcem: float | None = None,
) -> tuple[float | None, dict]:
    """Net-billing deposit balance at the start of a period from history.

    Replays the net-billing monetary FIFO ledger over the monthly import/export
    flows that precede ``period_start`` (oldest first):

    * deposit for month M is ``export_M * RCEm_M * 1.23`` (VAT on energy sold),
      credited on the 1st of M+1 and valid until the last day of M+13 — i.e. a
      rolling 12-month window (``deposit_valid_until``);
    * the same month draws its deposit down by at most its eligible energy
      charge (energy sale + excise, gross) — never distribution or fixed fees;
    * the remainder rolls over to the next month.

    Mid-month starts: the period-start month contributes its day-accurate
    (partial) flows when ``period_start.day > 1`` — the caller passes only the
    days from the 1st up to ``period_start`` so the result is the balance at
    ``period_start``, not at the 1st of the month. On the 1st the start month
    is ignored (there is nothing elapsed to settle).

    Args:
        monthly_flows: ``{(year, month): {"import_1"/"export_1"/...}}`` (single
            zone rows may use ``import``/``export``).
        monthly_rcem: ``{(year, month): PLN/kWh}`` historical RCEm table.
        fees: fee table (energy prices + excise) used to size the monthly cap.
        period_start: date/datetime of the period start.
        fallback_rcem: value used when a month's historical RCEm is missing.

    Returns:
        ``(deposit_open_pln, detail)``. ``None`` means no usable prior history
        (the caller reports ``coverage_unknown``). ``detail["missing_rcem"]``
        lists ``YYYY-MM`` months valued with the fallback (or skipped).
    """
    f = dict(G12W_DEFAULT_FEES)
    if fees:
        f.update(fees)

    def _fee(key: str) -> float:
        try:
            return max(0.0, float(f.get(key, 0.0) or 0.0))
        except (ValueError, TypeError):
            return 0.0

    energy_day = _fee("energy_day")
    energy_night = _fee("energy_night")
    excise_rate = _fee("excise_mwh") / 1000.0

    ref = period_start
    if isinstance(ref, datetime):
        ref = ref.date()
    if not isinstance(ref, date):
        ref = date.today()
    ref_ym = (ref.year, ref.month)

    rows: list[tuple[int, int, float, float, float, float]] = []
    for key in list(monthly_flows or {}):
        try:
            year, month = int(key[0]), int(key[1])
        except (TypeError, ValueError, IndexError):
            continue
        # Months after the reference month never contribute. The reference
        # month itself only contributes for a mid-month period start, where the
        # caller supplies the partial (day-accurate) flows; on the 1st there is
        # nothing elapsed to settle.
        if (year, month) > ref_ym:
            continue
        if (year, month) == ref_ym and ref.day <= 1:
            continue
        row = monthly_flows.get(key) or {}
        imp1, imp2, exp1, exp2 = _monthly_flow_row(row)
        rows.append((year, month, imp1, imp2, exp1, exp2))
    rows.sort(key=lambda r: (r[0], r[1]))

    has_data = any(
        imp1 or imp2 or exp1 or exp2 for (_y, _m, imp1, imp2, exp1, exp2) in rows
    )
    if not has_data:
        return (
            None,
            {
                "months_used": 0,
                "has_data": False,
                "opening_pln": None,
                "expired_pln": 0.0,
                "generated_pln": 0.0,
                "applied_pln": 0.0,
                "missing_rcem": [],
            },
        )

    lots: list[dict] = []
    expired = 0.0
    generated_total = 0.0
    applied_total = 0.0
    missing: list[str] = []

    for year, month, imp1, imp2, exp1, exp2 in rows:
        month_start = date(year, month, 1)

        # 1. Expire lots older than the rolling 12-month window.
        for lot in lots:
            if lot["remaining"] > 0.0 and lot["expires"] < month_start:
                expired += lot["remaining"]
                lot["remaining"] = 0.0

        # 2. Credit this month's export (the invoice applies it to this same
        #    month's energy charge; it is only *dated* on the 1st of M+1).
        export_kwh = exp1 + exp2
        if export_kwh > 0.0:
            rcem = None
            if monthly_rcem:
                rcem = monthly_rcem.get((year, month))
            used_fallback = False
            if rcem is None:
                rcem = fallback_rcem
                used_fallback = rcem is not None
            generated = 0.0
            if rcem is None:
                missing.append(f"{year:04d}-{month:02d}")
            else:
                try:
                    generated = _round2(export_kwh * float(rcem) * 1.23)
                except (ValueError, TypeError):
                    generated = 0.0
                if used_fallback:
                    missing.append(f"{year:04d}-{month:02d}")
            if generated > 0.0:
                lots.append(
                    {
                        "expires": deposit_valid_until(year, month),
                        "remaining": generated,
                    }
                )
                generated_total += generated

        # 3. Draw down by this month's eligible energy charge (gross).
        cap = _round2(
            (
                (imp1 * energy_day)
                + (imp2 * energy_night)
                + ((imp1 + imp2) * excise_rate)
            )
            * 1.23
        )
        remaining_cap = cap
        for lot in lots:
            if remaining_cap <= 0.0:
                break
            if lot["remaining"] <= 0.0:
                continue
            take = min(lot["remaining"], remaining_cap)
            lot["remaining"] -= take
            remaining_cap -= take
            applied_total += take

    # Final expiry as of the requested period start (a lot whose window ended
    # between the last monthly flow and the period start must not leak in).
    for lot in lots:
        if lot["remaining"] > 0.0 and lot["expires"] < ref:
            expired += lot["remaining"]
            lot["remaining"] = 0.0

    opening = _round2(sum(lot["remaining"] for lot in lots))
    detail = {
        "months_used": len(rows),
        "has_data": True,
        "opening_pln": opening,
        "expired_pln": _round2(expired),
        "generated_pln": _round2(generated_total),
        "applied_pln": _round2(applied_total),
        "missing_rcem": sorted(set(missing)),
    }
    return (opening, detail)


def deposit_ledger_close(entries, *, initial: float = 0.0) -> float:
    """Replay a net-billing deposit ledger oldest-first.

    Each entry is ``(generated_pln, use_cap_pln)`` for one settled period:
    the balance grows by ``generated_pln`` and is then drawn down by at most
    ``use_cap_pln`` (the period's eligible energy + excise gross). The
    remainder rolls over to the next period.

    Pure and defensive: invalid entries are skipped, the result never goes
    negative. Used to reconstruct the opening deposit of a period when the
    caller can supply per-period generated amounts and caps.
    """
    try:
        balance = max(0.0, float(initial))
    except (ValueError, TypeError):
        balance = 0.0
    for entry in entries or []:
        try:
            generated = max(0.0, float(entry[0]))
            cap = max(0.0, float(entry[1]))
        except (ValueError, TypeError, IndexError, KeyError):
            continue
        balance += generated
        balance -= min(balance, cap)
    return round(balance, 2)


__all__ = [
    "CANONICAL_HOURLY_REGISTERS",
    "CANONICAL_OPENING_RULE",
    "KWH_SOURCE_API",
    "KWH_SOURCE_BY_PERIOD_SOURCE",
    "KWH_SOURCE_CANONICAL",
    "KWH_SOURCE_OVERRIDE",
    "KWH_SOURCE_RECORDER",
    "OPENING_SOURCE_API",
    "OPENING_SOURCE_CANONICAL",
    "OPENING_SOURCE_OVERRIDE",
    "OPENING_SOURCE_RECORDER",
    "PERIOD_KWH_KEYS",
    "SOURCE_ENERGA_API",
    "SOURCE_RECORDER",
    "build_period_invoice",
    "canonical_missing_hours",
    "canonical_opening_lot_id",
    "canonical_series_covers_period",
    "canonical_series_has_zones",
    "choose_period_source",
    "deposit_ledger_close",
    "deposit_rcem_from_table",
    "deposit_rcem_month",
    "expected_hour_epochs",
    "format_period_date",
    "has_two_zones",
    "kwh_source_for_period_source",
    "opening_bank_from_monthly_flows",
    "opening_deposit_from_monthly_flows",
    "openings_from_canonical_lots",
    "parse_period_date",
    "period_is_historical",
]
