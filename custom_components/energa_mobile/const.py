from __future__ import annotations

"""Constants for Energa My Meter integration."""

DOMAIN = "energa_mobile"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_DEVICE_TOKEN = "device_token"
CONF_IMPORT_PRICE = "import_price"  # PLN/kWh for consumption (single-zone G11)
CONF_EXPORT_PRICE = "export_price"  # PLN/kWh for production compensation
CONF_IMPORT_PRICE_1 = "import_price_1"  # PLN/kWh zone 1 / peak (G12w)
CONF_IMPORT_PRICE_2 = "import_price_2"  # PLN/kWh zone 2 / off-peak (G12w)
CONF_PROSUMER_COEFFICIENT = "prosumer_coefficient"  # Net billing coefficient (0.0-1.0)
CONF_BALANCE_BASELINE_IMPORT = (
    "balance_baseline_import"  # Meter import reading at period start (kWh)
)
CONF_BALANCE_BASELINE_EXPORT = (
    "balance_baseline_export"  # Meter export reading at period start (kWh)
)
CONF_BANK_RCE_PRICE = (
    "bank_rce_price"  # PLN/kWh for net-billing (RCE/RCEm, e.g. 0.26288 for 07.2026)
)
# Initial kWh bank for old prosumer (e.g. 1358 from the 06.2026 invoice)
CONF_BANK_INITIAL_KWH = "bank_initial_kwh"
# Initial kWh bank for zone 1 / peak (e.g. 752 from 06.2026 invoice)
CONF_BANK_INITIAL_KWH_L1 = "bank_initial_kwh_l1"
# Initial kWh bank for zone 2 / off-peak (e.g. 606 from 06.2026 invoice)
CONF_BANK_INITIAL_KWH_L2 = "bank_initial_kwh_l2"
# Initial PLN bank for new prosumer
# (e.g. 0.0 on 01.08.2026 after the 07.2026 settlement)
CONF_BANK_INITIAL_PLN = "bank_initial_pln"
# Invoice verification overrides (v1.9.11): the seller prices the generated
# deposit with a contract-specific rate that is not the PSE RCEm, and the
# opening balance may be read directly from the invoice. Both are optional;
# empty/0 means "reconstruct automatically".
CONF_DEPOSIT_OPEN_PLN = "deposit_open_pln"
CONF_RCEM_DEPOSIT = "rcem_deposit_pln"
CONF_INVERTER_ENERGY_ENTITY = (
    "inverter_energy_entity"  # Inverter total/daily energy entity for autoconsumption
)
DEFAULT_INVERTER_ENERGY_ENTITY = ""

# Virtual storage & Energy Dashboard presentation modes (v1.6.0)
CONF_ENERGY_DASHBOARD_MODE = "energy_dashboard_mode"
CONF_ENABLE_SYNTHETIC_STORAGE = "enable_synthetic_storage"
CONF_PROSUMER_POWER_GROUP = "prosumer_power_group"

# Dedicated "Energa — Rozliczenia" Lovelace dashboard auto-provisioning (v1.9.0).
# Missing key on legacy entries is treated as True (backward compatible).
CONF_CREATE_SETTLEMENT_DASHBOARD = "create_settlement_dashboard"
DEFAULT_CREATE_SETTLEMENT_DASHBOARD = True
# v1.9.9: startup may create a missing dashboard, but must not overwrite one
# the user has customized. Regeneration stays available via button/service.
CONF_UPDATE_SETTLEMENT_DASHBOARD = "update_settlement_dashboard"
DEFAULT_UPDATE_SETTLEMENT_DASHBOARD = False

ENERGY_MODE_VIRTUAL_STORAGE = "virtual_storage"
ENERGY_MODE_PHYSICAL_GRID = "physical_grid"

POWER_GROUP_LE_10KW = "le_10kw"  # <= 10 kW (współczynnik 0.8)
POWER_GROUP_GT_10KW = "gt_10kw"  # > 10 kW (współczynnik 0.7)

DEFAULT_ENABLE_SYNTHETIC_STORAGE = True
DEFAULT_ENERGY_DASHBOARD_MODE = ENERGY_MODE_VIRTUAL_STORAGE
DEFAULT_PROSUMER_POWER_GROUP = POWER_GROUP_LE_10KW

# Default prices (PLN/kWh) - G12w tariff from 2026-01-01
DEFAULT_IMPORT_PRICE = 1.188
DEFAULT_IMPORT_PRICE_1 = 1.2453  # Zone 1 (peak)
DEFAULT_IMPORT_PRICE_2 = 0.5955  # Zone 2 (off-peak)
DEFAULT_EXPORT_PRICE = 0.95
DEFAULT_PROSUMER_COEFFICIENT = 0.8
DEFAULT_BALANCE_BASELINE = 0.0  # 0 = count from meter installation (lifetime)
DEFAULT_BANK_RCE_PRICE = 0.26288  # RCEm for 07.2026, update monthly via PSE
DEFAULT_BANK_INITIAL_KWH = 0.0
DEFAULT_BANK_INITIAL_KWH_L1 = 0.0
DEFAULT_BANK_INITIAL_KWH_L2 = 0.0
DEFAULT_BANK_INITIAL_PLN = 0.0

# Tariff fee table overrides for the full-bill forecast (v0.2.14).
# Keys match tariff.py _OPTION_KEY_MAP ("tariff_*"); the fee tables in
# tariff.py (G11_DEFAULT_FEES / G12W_DEFAULT_FEES and the named product
# presets) are the single source of truth.
CONF_TARIFF_ENERGY_DAY = "tariff_energy_day"
CONF_TARIFF_ENERGY_NIGHT = "tariff_energy_night"
CONF_TARIFF_EXCISE_MWH = "tariff_excise_mwh"
CONF_TARIFF_TRADE_FEE = "tariff_trade_fee"
CONF_TARIFF_ABONAMENT = "tariff_abonament"
CONF_TARIFF_GRID_FIXED = "tariff_grid_fixed"
CONF_TARIFF_GRID_VAR_DAY = "tariff_grid_var_day"
CONF_TARIFF_GRID_VAR_NIGHT = "tariff_grid_var_night"
CONF_TARIFF_QUALITY = "tariff_quality"
CONF_TARIFF_OZE = "tariff_oze"
CONF_TARIFF_COGEN = "tariff_cogen"
CONF_TARIFF_CAPACITY = "tariff_capacity"
# Seller product selector (v1.9.2-beta.3): "auto" = automatic (settlement-
# system inference for G12W, named G11_STANDARD default for G11), or one of the
# named presets: G11_STANDARD, G11_OFERTA, G12W_URZEDOWA, G12W_OFERTA.
CONF_TARIFF_PRODUCT = "tariff_product"

# API endpoints
BASE_URL = "https://api-mojlicznik.energa-operator.pl/dp"
LOGIN_ENDPOINT = "/apihelper/UserLogin"
SESSION_ENDPOINT = "/apihelper/SessionStatus"
DATA_ENDPOINT = "/resources/user/data"
CHART_ENDPOINT = "/resources/mchart"

# API headers (iOS app user agent)
HEADERS = {
    "User-Agent": (
        "Energa/3.1.2 (pl.energa-operator.mojlicznik; build:1; "
        "iOS 16.6.1) Alamofire/5.6.4"
    ),
    "Accept": "application/json",
    "Accept-Language": "pl-PL;q=1.0, en-PL;q=0.9",
    "Content-Type": "application/json",
}

# Spike guard: maximum plausible hourly energy consumption in kWh
MAX_HOURLY_KWH = 100

# Verify-period (Faza 2): max days fetched day-by-day from the API per call.
MAX_HOURLY_RANGE_DAYS = 366

# User-selected verification period (date entities), stored in entry.options.
CONF_VERIFY_PERIOD_START = "verify_period_start"
CONF_VERIFY_PERIOD_END = "verify_period_end"

# Fired (with the entry_id) when only the verification period dates changed:
# options listener skips the full integration reload, entities refresh instead.
SIGNAL_PERIOD_OPTIONS_UPDATED = f"{DOMAIN}_period_options_updated"

# Fired (with the entry_id) after the period completeness status is recomputed,
# so dependent entities (the recalculate button) refresh their ``available``.
SIGNAL_PERIOD_COMPLETENESS_UPDATED = f"{DOMAIN}_period_completeness_updated"

# PSE API for RCE (Rynkowa Cena Energii)
PSE_RCE_API_URL = "https://api.raporty.pse.pl/api/rce-pln"
CONF_RCE_AUTO_FETCH = "rce_auto_fetch"  # Enable/disable auto RCE fetch
DEFAULT_RCE_AUTO_FETCH = False

# Settlement / auto-calibration (v0.2.11)
# Sources (verified 2026-09-04):
# - Old net-metering (opusty 0.8/0.7): energy valid 12 months from introduction
#   (counted from last day of introduction month), FIFO oldest-first.
#   See: energa.pl/dom/strefa-prosumenta/net-metering,
#   enerad.pl/net-metering-system-opustow
# - New net-billing: deposit valid 12 months from assignment (assigned next
#   calendar month, x1.23), FIFO oldest-first, refund cap 20% (RCEm) /
#   30% (RCE since 01.02.2025).
#   See: energa.pl/dom/strefa-prosumenta/net-billing, gov.pl 27.12.2024 (Dz.U. 1847)
# NOTE: a plain calendar reset (Jan 1 / each month) would NOT comply — both systems
# are rolling 12-month FIFO windows.
# YYYY-MM-DD: annual settlement anniversary
# (old system, e.g. invoice date 2026-06-30)
CONF_SETTLEMENT_DATE = "settlement_date"
CONF_ENABLE_AUTO_SETTLEMENT = (
    "enable_auto_settlement"  # Show settlement/expiry calibration attributes
)
# Old system: compute bank from last 365d of statistics (FIFO)
# instead of lifetime baseline
CONF_USE_ROLLING_365D = "use_rolling_365d"
# empty = anniversary derived from baselines/invoice not set;
# attributes show validity note only
DEFAULT_SETTLEMENT_DATE = ""
DEFAULT_ENABLE_AUTO_SETTLEMENT = True
DEFAULT_USE_ROLLING_365D = False
ROLLING_MIN_COVERAGE_DAYS = (
    300  # minimum statistics coverage to trust rolling 365d mode
)
FIFO_MIN_COVERAGE_MONTHS = (
    3  # minimum months with flows for graceful estimation (v1.3.4, formerly 11)
)


def get_price_for_key(
    options: dict,
    data_key: str,
    meter_id: str | None = None,
    serial: str | None = None,
) -> float:
    """Get the configured price for a given data key.

    Supports per-meter pricing: if serial or meter_id is provided, looks for
    meter-specific keys first (e.g. 'meter_10000001_import_price'),
    then falls back to global keys.
    """
    key_map = {
        "import": (CONF_IMPORT_PRICE, DEFAULT_IMPORT_PRICE),
        "import_1": (CONF_IMPORT_PRICE_1, DEFAULT_IMPORT_PRICE_1),
        "import_2": (CONF_IMPORT_PRICE_2, DEFAULT_IMPORT_PRICE_2),
        "export": (CONF_EXPORT_PRICE, DEFAULT_EXPORT_PRICE),
        "export_1": (CONF_EXPORT_PRICE, DEFAULT_EXPORT_PRICE),
        "export_2": (CONF_EXPORT_PRICE, DEFAULT_EXPORT_PRICE),
    }

    conf_key, default_val = key_map.get(
        data_key, (CONF_IMPORT_PRICE, DEFAULT_IMPORT_PRICE)
    )

    for mid in (serial, meter_id):
        if mid:
            meter_key = f"meter_{mid}_{conf_key}"
            if meter_key in options:
                try:
                    return float(options[meter_key])
                except (ValueError, TypeError):
                    pass

    return float(options.get(conf_key, default_val))


def get_prosumer_coefficient(
    options: dict,
    meter_id: str | None = None,
    serial: str | None = None,
) -> float:
    """Get prosumer coefficient with per-meter override support."""
    for mid in (serial, meter_id):
        if mid:
            meter_key = f"meter_{mid}_{CONF_PROSUMER_COEFFICIENT}"
            if meter_key in options:
                try:
                    return float(options[meter_key])
                except (ValueError, TypeError):
                    pass
    val = options.get(CONF_PROSUMER_COEFFICIENT, DEFAULT_PROSUMER_COEFFICIENT)
    try:
        return float(val)
    except (ValueError, TypeError):
        return DEFAULT_PROSUMER_COEFFICIENT


def get_meter_baseline(
    options: dict,
    baseline_type: str,
    meter_id: str | None = None,
    serial: str | None = None,
    default: float = DEFAULT_BALANCE_BASELINE,
) -> float:
    """Get balance baseline with per-meter and per-zone override support.

    baseline_type can be:
      'import', 'export', 'import_1', 'import_2', 'export_1', 'export_2'
    """
    key_suffix = f"balance_baseline_{baseline_type}"
    for mid in (serial, meter_id):
        if mid:
            k = f"meter_{mid}_{key_suffix}"
            if k in options:
                try:
                    return float(options[k])
                except (ValueError, TypeError):
                    pass
    if key_suffix in options:
        try:
            return float(options[key_suffix])
        except (ValueError, TypeError):
            pass
    if "_" in baseline_type:
        base_prefix = baseline_type.rsplit("_", 1)[0]
        for mid in (serial, meter_id):
            if mid:
                k = f"meter_{mid}_balance_baseline_{base_prefix}"
                if k in options:
                    try:
                        return float(options[k])
                    except (ValueError, TypeError):
                        pass
        gen_k = f"balance_baseline_{base_prefix}"
        if gen_k in options:
            try:
                return float(options[gen_k])
            except (ValueError, TypeError):
                pass
    return float(default)


def get_meter_initial_bank(
    options: dict,
    bank_type: str,
    meter_id: str | None = None,
    serial: str | None = None,
    default: float = 0.0,
) -> float:
    """Get initial bank value (kwh, pln, kwh_l1, kwh_l2) with per-meter support."""
    key_suffix = f"bank_initial_{bank_type}"
    for mid in (serial, meter_id):
        if mid:
            k = f"meter_{mid}_{key_suffix}"
            if k in options:
                try:
                    return float(options[k])
                except (ValueError, TypeError):
                    pass
    if key_suffix in options:
        try:
            return float(options[key_suffix])
        except (ValueError, TypeError):
            pass
    return float(default)


# Supported two-zone tariff prefixes (e.g. G12, G12W, G12R, G12N, G12AS,
# C12A, C12B). Used as a fallback when lastMeasurements is empty/incomplete
# (ergo5 issue #45: switching from G11 to G12W, brand-new meters).
TWO_ZONE_TARIFFS = ("G12", "G12W", "G12R", "G12N", "G12AS", "C12A", "C12B")


def is_two_zone_tariff(tariff: str | None) -> bool:
    """Return True if a tariff name denotes a two-zone Energa tariff.

    Normalises case and whitespace; matches exact codes or codes followed by
    a separator so G11/G13 are never treated as two-zone.
    """
    if not tariff:
        return False
    normalized = str(tariff).strip().upper()
    if normalized in TWO_ZONE_TARIFFS:
        return True
    for code in TWO_ZONE_TARIFFS:
        if any(normalized.startswith(code + sep) for sep in (" ", "-", "/", "_")):
            return True
    return False


def filter_active_meters(meters: list[dict] | None, logger=None) -> list[dict]:
    """Select active meters from the API meter list.

    Prefers meters with positive ``total_plus`` readings so inactive/archived
    PPEs on multi-meter accounts stay excluded. When no meter has readings yet
    (a brand-new contract, ergo5 issue #41), falls back to meters with OBIS
    definitions, then to any meter carrying a ``meter_point_id``, so sensors
    are still created for a meter that has no readings yet.
    """
    if not meters:
        return []

    active = [
        m
        for m in meters
        if m.get("total_plus") is not None
        and float(m.get("total_plus") or 0) > 0
    ]
    if active:
        if logger is not None and len(active) < len(meters):
            for meter in meters:
                if meter not in active:
                    logger.warning(
                        "Energa: Skipping meter %s (PPE: %s) - no positive "
                        "import reading yet (total_plus=%s)",
                        meter.get("meter_serial") or meter.get("meter_point_id"),
                        meter.get("ppe", "Unknown"),
                        meter.get("total_plus"),
                    )
        return active

    with_obis = [
        m
        for m in meters
        if m.get("meter_point_id") and (m.get("obis_plus") or m.get("obis_minus"))
    ]
    fallback = with_obis or [m for m in meters if m.get("meter_point_id")]
    if logger is not None and fallback:
        logger.warning(
            "Energa: No meters have positive readings yet; using %d meter(s) "
            "without initial readings",
            len(fallback),
        )
    return fallback
