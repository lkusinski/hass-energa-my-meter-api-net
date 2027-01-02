"""API interface for Energa My Meter."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    BASE_URL,
    CHART_ENDPOINT,
    DATA_ENDPOINT,
    HEADERS,
    LOGIN_ENDPOINT,
    MAX_HOURLY_RANGE_DAYS,
    PSE_RCE_API_URL,
    SESSION_ENDPOINT,
    is_two_zone_tariff,
)

_LOGGER = logging.getLogger(__name__)


class EnergaAuthError(Exception):
    pass


class EnergaConnectionError(Exception):
    pass


class EnergaTokenExpiredError(Exception):
    pass


class EnergaAPI:
    def __init__(
        self,
        username,
        password,
        device_token: str,
        session: aiohttp.ClientSession,
        create_session_fn=None,
    ):
        self._username = username
        self._password = password
        self._device_token = device_token  # Unique per-installation token
        self._session = session
        self._create_session_fn = create_session_fn or (lambda: aiohttp.ClientSession())
        self._token = None  # Server-returned token (may be empty in newer API)
        self._meters_data = []
        self._hass = None  # Reference to HA instance for statistics queries
        self._api_warning = None  # Last non-null warning from API
        self._api_error = None  # Last non-null error from API
        self._data_lock = asyncio.Lock()
        # Lightweight non-sensitive API metrics (diagnostics / auth retries).
        self._request_count = 0
        self._login_count = 0
        self._auth_retry_count = 0
        # Bounded timeouts for every Energa request. Without them aiohttp falls
        # back to its 5-minute default, so one unresponsive/DNS-slow endpoint
        # could stall Core setup for minutes (observed 2026-09-18 on wisniowa).
        self._timeout = aiohttp.ClientTimeout(total=30, connect=10)
        # Meter ids whose daily charts (daily_pobor/daily_produkcja and their
        # per-zone variants) were already fetched. ``async_get_data`` is called
        # by every platform during setup with ``force_refresh=False``; without
        # this guard each of those calls re-issued up to 6 chart requests per
        # G12w meter, which made platform setup exceed HA's 10 s warning.
        self._daily_fetched: set[str] = set()

    def set_hass(self, hass):
        """Set Home Assistant instance reference for database queries."""
        self._hass = hass

    def has_multi_zone_meters(self) -> bool:
        """Check if any meter uses a multi-zone tariff (e.g. G12w)."""
        return any(m.get("zone_count", 1) > 1 for m in self._meters_data)

    def get_metrics(self) -> dict:
        """Return non-sensitive API client metrics."""
        return {
            "request_count": self._request_count,
            "login_count": self._login_count,
            "auth_retry_count": self._auth_retry_count,
            "meter_count": len(self._meters_data),
            "has_token": bool(self._token),
        }

    async def async_login(self) -> bool:
        try:
            # Clear old cookies/session state before re-login
            self._session.cookie_jar.clear()
            self._token = None
            _LOGGER.debug("Cleared session cookies, attempting fresh login")

            await self._api_get(SESSION_ENDPOINT)
            # Use persistent device token from config (generated during installation)
            params = {
                "clientOS": "ios",
                "notifyService": "APNs",
                "username": self._username,
                "password": self._password,
                "token": self._device_token,
            }
            async with self._session.get(
                f"{BASE_URL}{LOGIN_ENDPOINT}",
                headers=HEADERS,
                params=params,
                timeout=self._timeout,
            ) as resp:
                if resp.status != 200:
                    raise EnergaConnectionError(f"Login HTTP {resp.status}")
                try:
                    data = await resp.json()
                except (ValueError, TypeError, aiohttp.ContentTypeError) as err:
                    raise EnergaConnectionError("Invalid JSON") from err
                if not data.get("success"):
                    error_msg = str(data.get("error") or data.get("message") or "")
                    if error_msg and any(
                        kw in error_msg.lower()
                        for kw in (
                            "login",
                            "password",
                            "username",
                            "credentials",
                            "auth",
                        )
                    ):
                        raise EnergaAuthError(f"Invalid credentials (API: {error_msg})")
                    raise EnergaConnectionError(
                        "API returned success=False (possible server outage)"
                    )

                # Token might be missing in newer API versions;
                # session cookies are sufficient
                self._token = data.get("token") or (data.get("response") or {}).get(
                    "token"
                )
                self._login_count += 1
                _LOGGER.info(
                    "Login successful. Token received: %s, Cookies: %d",
                    bool(self._token),
                    len(self._session.cookie_jar),
                )
                return True
        except aiohttp.ClientError as err:
            _LOGGER.error("Login network error: %s", err)
            raise EnergaConnectionError from err

    async def async_get_data(self, force_refresh: bool = False) -> list[dict]:
        async with self._data_lock:
            if force_refresh:
                self._daily_fetched.clear()
                # Keep previous _meters_data intact until the fetch succeeds:
                # a transient API error must not wipe meter metadata/diagnostics.
                meters = await self._fetch_all_meters()
                self._meters_data = meters
            elif not self._meters_data:
                self._meters_data = await self._fetch_all_meters()

            tz = ZoneInfo("Europe/Warsaw")
            # Construct midnight using datetime constructor (not .replace())
            # to correctly resolve UTC offset on DST transition days (#26)
            today = datetime.now(tz).date()
            ts = int(
                datetime(
                    today.year, today.month, today.day, 0, 0, 0, tzinfo=tz
                ).timestamp()
                * 1000
            )

            updated_meters = []
            for meter in self._meters_data:
                m_data = meter.copy()
                mid = str(m_data.get("meter_point_id"))
                # Daily charts are refreshed on every coordinator cycle
                # (force_refresh=True). A plain ``Force_refresh=False`` call —
                # e.g. from platform setup — must stay a cheap cache read.
                fetch_daily = force_refresh or mid not in self._daily_fetched
                if fetch_daily and m_data.get("obis_plus"):
                    # Fetch raw mainChart once per OBIS and split zones locally
                    # (ergo5 #44: 3x fewer requests on G12w meters).
                    raw_plus = await self._fetch_chart_raw(
                        m_data["meter_point_id"], m_data["obis_plus"], ts
                    )
                    m_data["daily_pobor"] = sum(
                        self._extract_chart_points(raw_plus)
                    )

                    # Per-zone daily consumption for G12w
                    if m_data.get("zone_count", 1) > 1:
                        m_data["daily_pobor_1"] = sum(
                            self._extract_chart_points(raw_plus, zone_index=0)
                        )
                        m_data["daily_pobor_2"] = sum(
                            self._extract_chart_points(raw_plus, zone_index=1)
                        )

                if fetch_daily and m_data.get("obis_minus"):
                    raw_minus = await self._fetch_chart_raw(
                        m_data["meter_point_id"], m_data["obis_minus"], ts
                    )
                    m_data["daily_produkcja"] = sum(
                        self._extract_chart_points(raw_minus)
                    )

                if fetch_daily:
                    self._daily_fetched.add(mid)

                _LOGGER.debug(
                    "Energa Meter [%s]: Total(+)=%s, Total(-)=%s, "
                    "Daily(+)=%s, Daily(-)=%s",
                    m_data.get("meter_serial"),
                    m_data.get("total_plus"),
                    m_data.get("total_minus"),
                    m_data.get("daily_pobor"),
                    m_data.get("daily_produkcja"),
                )
                updated_meters.append(m_data)
            self._meters_data = updated_meters
            return updated_meters

    async def async_get_history_hourly(
        self, meter_point_id, date: datetime, include_timestamps: bool = False
    ):
        meter = next(
            (m for m in self._meters_data if m["meter_point_id"] == meter_point_id),
            None,
        )
        if not meter:
            await self.async_get_data()
            meter = next(
                (m for m in self._meters_data if m["meter_point_id"] == meter_point_id),
                None,
            )
            if not meter:
                return {"import": [], "export": []}

        # Construct midnight using datetime constructor (not .replace())
        # to correctly resolve UTC offset on DST transition days (#26).
        tz = ZoneInfo("Europe/Warsaw")
        day = date.date() if hasattr(date, "date") else date
        ts = int(
            datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz).timestamp()
            * 1000
        )

        has_zones = meter.get("zone_count", 1) > 1
        result = {"import": [], "export": []}
        raw_cache: dict[str, list] = {}

        async def _get_raw(obis: str) -> list:
            if obis not in raw_cache:
                raw_cache[obis] = await self._fetch_chart_raw(
                    meter["meter_point_id"], obis, ts
                )
            return raw_cache[obis]

        def _extract(raw: list, zone_index=None) -> list:
            return self._extract_chart_points(
                raw,
                zone_index=zone_index,
                include_timestamps=include_timestamps,
            )

        if meter.get("obis_plus"):
            # Fetch mainChart once per OBIS and split zones locally (#44).
            raw_import = await _get_raw(meter["obis_plus"])
            result["import"] = _extract(raw_import)
            if has_zones:
                result["import_1"] = _extract(raw_import, zone_index=0)
                result["import_2"] = _extract(raw_import, zone_index=1)
        if meter.get("obis_minus"):
            raw_export = await _get_raw(meter["obis_minus"])
            result["export"] = _extract(raw_export)
            if has_zones:
                result["export_1"] = _extract(raw_export, zone_index=0)
                result["export_2"] = _extract(raw_export, zone_index=1)

        _LOGGER.debug(
            "History %s (ts=%s): Import=%d pts, Export=%d pts",
            day,
            ts,
            len(result["import"]),
            len(result["export"]),
        )

        return result

    async def async_get_hourly_range(
        self, meter_point_id, start_date, end_date, on_progress=None
    ) -> dict[str, dict[int, float]]:
        """Fetch hourly per-zone energy for ``[start_date, end_date)``.

        Faza 2 data source for invoice verification over historical periods.
        Walks the Energa ``mchart`` DAY endpoint day by day (via
        :meth:`async_get_history_hourly` with timestamps) and returns the
        ``{zone: {epoch_hour: kWh}}`` mapping expected by
        :func:`core.verification.build_period_invoice`:

            {"import_1": {ts: kWh}, "import_2": {...},
             "export_1": {...}, "export_2": {...}}

        All four zone keys are always present; zones a meter does not have
        (or cannot export to) stay empty dicts. Keys are epoch seconds, the
        same hourly bucket shape the recorder series uses. Missing days and
        API failures are skipped (best effort — partial data is better than
        none), with a small delay between requests to avoid rate limits.
        The window is capped at ``MAX_HOURLY_RANGE_DAYS`` days.

        ``on_progress(done, total)`` — optional, called after each day with
        the number of processed days (successes *and* skipped failures) out of
        the total window, so a caller can show an ETA. Exceptions raised by
        the callback are swallowed and never abort the fetch.
        """
        from datetime import date as _date
        from datetime import timedelta as _timedelta

        from .settlement import is_export_prosumer

        def _as_date(value):
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, _date):
                return value
            try:
                return datetime.fromisoformat(str(value)[:10]).date()
            except (ValueError, TypeError):
                return None

        start = _as_date(start_date)
        end = _as_date(end_date)
        if start is None or end is None or end <= start:
            return {}

        max_days = MAX_HOURLY_RANGE_DAYS
        if (end - start).days > max_days:
            _LOGGER.warning(
                "Energa: hourly range %s..%s capped to %d days",
                start,
                end,
                max_days,
            )
            start = end - _timedelta(days=max_days)

        meter = next(
            (
                m
                for m in self._meters_data
                if str(m.get("meter_point_id")) == str(meter_point_id)
            ),
            None,
        )
        if not meter:
            await self.async_get_data()
            meter = next(
                (
                    m
                    for m in self._meters_data
                    if str(m.get("meter_point_id")) == str(meter_point_id)
                ),
                None,
            )
        if not meter:
            _LOGGER.warning(
                "Energa: meter %s not found for hourly range", meter_point_id
            )
            return {}

        has_zones = meter.get("zone_count", 1) > 1

        # Always expose all four invoice zones; absent ones stay empty so the
        # downstream consumer can rely on the shape.
        out: dict[str, dict[int, float]] = {
            "import_1": {},
            "import_2": {},
            "export_1": {},
            "export_2": {},
        }
        # Map invoice zone -> key returned by async_get_history_hourly.
        # Single-zone meters return "import"/"export"; multi-zone meters
        # return the per-zone "import_1"/"import_2" keys.
        source_map: dict[str, str] = {"import_1": "import_1" if has_zones else "import"}
        if has_zones:
            source_map["import_2"] = "import_2"
        if is_export_prosumer(meter):
            source_map["export_1"] = "export_1" if has_zones else "export"
            if has_zones:
                source_map["export_2"] = "export_2"

        if not self._meters_data:
            _LOGGER.warning(
                "Energa: meters_data empty while fetching hourly range for %s",
                meter_point_id,
            )

        total_days = (end - start).days

        def _report_progress(done: int) -> None:
            if on_progress is None:
                return
            try:
                on_progress(done, total_days)
            except Exception as err:  # noqa: BLE001 - progress must never abort
                _LOGGER.debug("Energa: hourly range progress callback failed: %s", err)

        for offset in range(total_days):
            day = start + _timedelta(days=offset)
            if offset:
                await asyncio.sleep(0.3)
            try:
                day_data = await self.async_get_history_hourly(
                    meter_point_id, day, include_timestamps=True
                )
            except Exception as err:  # noqa: BLE001 - keep partial results
                _LOGGER.warning(
                    "Energa: hourly range day %s failed for %s: %s",
                    day,
                    meter_point_id,
                    err,
                )
                _report_progress(offset + 1)
                continue
            if not isinstance(day_data, dict):
                _LOGGER.warning(
                    "Energa: hourly range day %s for %s returned %s, skipping",
                    day,
                    meter_point_id,
                    type(day_data).__name__,
                )
                _report_progress(offset + 1)
                continue

            day_points = 0
            for zone, source_key in source_map.items():
                for item in day_data.get(source_key, []) or []:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        continue
                    value, tm_ms = item
                    if value is None:
                        continue
                    try:
                        ts = int(tm_ms) // 1000
                        kwh = float(value)
                    except (TypeError, ValueError):
                        continue
                    # Hour bucket key is epoch seconds, matching the recorder
                    # series shape used by build_period_invoice.
                    if ts <= 0 or kwh < 0:
                        continue
                    out[zone][ts] = kwh
                    day_points += 1

            _LOGGER.debug(
                "Energa: hourly range day %s for %s: %d points%s",
                day,
                meter_point_id,
                day_points,
                "" if self._meters_data else " (meters_data empty)",
            )
            _report_progress(offset + 1)

        total = sum(len(z) for z in out.values())
        _LOGGER.info(
            "Energa: hourly range %s..%s for %s: %d points%s",
            start,
            end,
            meter_point_id,
            total,
            f" (imp_z1={len(out['import_1'])}, imp_z2={len(out['import_2'])}, "
            f"exp_z1={len(out['export_1'])}, exp_z2={len(out['export_2'])})",
        )
        return out

    async def async_get_monthly_history(
        self, meter_point_id: str, years: list[int] | None = None
    ) -> dict[tuple[int, int], dict[str, float]]:
        """Fetch monthly consumption and production flows from YEAR charts for
        FIFO calculation (v1.5.0).

        Returns:
            {(year, month): {
                'import': float, 'export': float,
                'import_1': float, 'import_2': float,
                'export_1': float, 'export_2': float,
            }}
        """
        meter = next(
            (
                m
                for m in self._meters_data
                if str(m.get("meter_point_id")) == str(meter_point_id)
            ),
            None,
        )
        if not meter:
            await self.async_get_data()
            meter = next(
                (
                    m
                    for m in self._meters_data
                    if str(m.get("meter_point_id")) == str(meter_point_id)
                ),
                None,
            )
            if not meter:
                return {}

        tz = ZoneInfo("Europe/Warsaw")
        now = datetime.now(tz)
        if years is None:
            years = [now.year - 1, now.year]

        obis_plus = meter.get("obis_plus")
        obis_minus = meter.get("obis_minus")

        out: dict[tuple[int, int], dict[str, float]] = {}

        for yr in sorted(years):
            ts = int(datetime(yr, 6, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000)

            for obis, prefix in [(obis_plus, "import"), (obis_minus, "export")]:
                if not obis:
                    continue
                params = {
                    "meterPoint": str(meter_point_id),
                    "type": "YEAR",
                    "meterObject": obis,
                    "mainChartDate": str(ts),
                }
                try:
                    res = await self._api_get(CHART_ENDPOINT, params=params)
                    chart = (res or {}).get("response", {}).get("mainChart", [])
                    for pt in chart:
                        tm_ms = int(pt.get("tm", 0))
                        if not tm_ms:
                            continue
                        pt_dt = datetime.fromtimestamp(tm_ms / 1000, tz=tz)
                        ym = (pt_dt.year, pt_dt.month)
                        zones = pt.get("zones", [])
                        z1 = float(zones[0] or 0.0) if len(zones) > 0 else 0.0
                        z2 = float(zones[1] or 0.0) if len(zones) > 1 else 0.0
                        total = sum(float(z or 0.0) for z in zones)

                        m_entry = out.setdefault(
                            ym,
                            {
                                "import": 0.0,
                                "export": 0.0,
                                "import_1": 0.0,
                                "import_2": 0.0,
                                "export_1": 0.0,
                                "export_2": 0.0,
                            },
                        )
                        m_entry[prefix] = round(total, 3)
                        m_entry[f"{prefix}_1"] = round(z1, 3)
                        m_entry[f"{prefix}_2"] = round(z2, 3)
                except Exception as err:
                    _LOGGER.warning(
                        "Failed to fetch %s YEAR chart for meter %s, year %d: %s",
                        prefix,
                        meter_point_id,
                        yr,
                        err,
                    )
        return out

    async def async_fetch_rcem(
        self, month: int = None, year: int = None
    ) -> float | None:
        """Fetch RCEm (monthly average RCE) from PSE API.

        Returns RCEm in PLN/kWh (e.g. 0.26288 for July 2026).
        If month/year not specified, uses the latest PUBLISHED month
        (PSE publishes ~11th of the next month - see settlement.target_rcem_month).
        Prefers the official RCEm table (volume-weighted, as billed);
        falls back to plain RCE average when the table is unreachable.
        """
        from .settlement import target_rcem_month

        tz = ZoneInfo("Europe/Warsaw")
        now = datetime.now(tz)
        if month is None or year is None:
            year, month = target_rcem_month(now.date())

        # 1) Official RCEm table (volume-weighted, matches invoices)
        official = await self.async_fetch_official_rcem(month, year)
        if official is not None:
            return official

        # 2) Fallback: plain average of hourly RCE (NOT volume-weighted,
        #    may differ from the invoiced RCEm by design)
        _LOGGER.debug(
            "Official RCEm unavailable for %04d-%02d, using RCE average fallback",
            year,
            month,
        )
        return await self.async_fetch_rce_average(month, year)

    async def async_fetch_official_rcem(self, month: int, year: int) -> float | None:
        """Fetch official RCEm for a month from the PSE RCEm page.

        RCEm is a volume-weighted average published ~11th of the next month
        (https://www.pse.pl/oire/rcem-rynkowa-miesieczna-cena-energii-elektrycznej).
        Returns PLN/kWh or None when unavailable.
        """
        table = await self.async_fetch_official_rcem_map()
        price = table.get((year, month))
        if price is not None:
            _LOGGER.info(
                "Official RCEm for %04d-%02d: %.5f PLN/kWh (PSE table)",
                year,
                month,
                price,
            )
            return price
        _LOGGER.debug("Official RCEm for %04d-%02d not on PSE page yet", year, month)
        return None

    async def async_fetch_official_rcem_map(self) -> dict[tuple[int, int], float]:
        """Return the whole official PSE RCEm table as ``{(year, month): PLN/kWh}``.

        The PSE page lists every published month at once, so the table is
        fetched at most once per day and cached on the API instance. This lets
        ``verify_period`` value a whole history of monthly deposits without one
        HTTP round-trip per month. Returns an empty dict when unreachable.
        """
        from .settlement import parse_official_rcem_table

        today = datetime.now(ZoneInfo("Europe/Warsaw")).date()
        cached = getattr(self, "_rcem_table_cache", None)
        cached_day = getattr(self, "_rcem_table_cache_day", None)
        if isinstance(cached, dict) and cached_day == today:
            return cached

        url = (
            "https://www.pse.pl/oire/rcem-rynkowa-miesieczna-cena-energii-elektrycznej"
        )
        table: dict[tuple[int, int], float] = {}
        try:
            async with self._create_session_fn() as session:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=30),
                    headers={
                        "User-Agent": "Mozilla/5.0 (compatible; hass-energa-my-meter)"
                    },
                ) as resp:
                    if resp.status == 200:
                        html = await resp.text()
                        for y, m, price in parse_official_rcem_table(html):
                            table[(y, m)] = price
                    else:
                        _LOGGER.debug("PSE RCEm page returned HTTP %d", resp.status)
        except aiohttp.ClientError as err:
            _LOGGER.debug("PSE RCEm page connection error: %s", err)
        except Exception as err:  # noqa: BLE001 - parsing must never raise
            _LOGGER.debug("PSE RCEm page error: %s", err)

        if table:
            self._rcem_table_cache = table
            self._rcem_table_cache_day = today
        return table

    async def async_fetch_rce_average(self, month: int, year: int) -> float | None:
        """Plain arithmetic average of hourly RCE for a month (fallback).

        NOTE: this is NOT the invoiced RCEm (which is volume-weighted).
        Kept as fallback when the official table is unreachable.
        """
        target_month_str = f"{year}-{month:02d}"

        try:
            # Fetch hourly RCE data from PSE
            # The API returns up to 100 records per call; we need a full month
            # (~96-288 records for 15-min intervals)
            # Use the $filter parameter to get records for the target month
            url = (
                f"{PSE_RCE_API_URL}?$filter=business_date ge "
                f"'{target_month_str}-01' and business_date lt "
                f"'{target_month_str}-31'"
            )

            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
                    if resp.status != 200:
                        _LOGGER.warning("PSE RCE API returned HTTP %d", resp.status)
                        return None
                    data = await resp.json()

            values = data.get("value", [])
            if not values:
                _LOGGER.warning("No RCE data from PSE for %s", target_month_str)
                return None

            # RCEm = volume-weighted average of hourly RCE prices
            # Since we don't have volume weights, use simple average
            # PSE returns rce_pln in PLN/MWh, convert to PLN/kWh by dividing by 1000
            total = sum(v.get("rce_pln", 0) for v in values)
            avg_rce_mwh = total / len(values)
            rcem_pln_kwh = round(avg_rce_mwh / 1000, 5)

            _LOGGER.info(
                "RCE average fallback for %s: %.2f PLN/MWh = %.5f PLN/kWh "
                "(from %d records)",
                target_month_str,
                avg_rce_mwh,
                rcem_pln_kwh,
                len(values),
            )
            return rcem_pln_kwh

        except aiohttp.ClientError as err:
            _LOGGER.warning("PSE RCE API connection error: %s", err)
            return None
        except Exception as err:
            _LOGGER.warning("PSE RCE API error: %s", err)
            return None

    async def async_find_first_data_date(self, meter_point_id: str) -> datetime | None:
        """Hierarchically find first day with data (year → month → day).

        Uses single-day mchart probes per level (1 request per check, not 365),
        with 0.7s sleep for discretion. API holds ~730 days, so window is
        today-730d → today. Activation_date is used only to clamp start if later.
        Returns datetime of first day with import or export data, or None.
        Month scan is deliberately LINEAR (max 12 probes): half-level probing
        used to skip over the true first months (v0.2.20 fix).
        ~20 requests typical vs 730 linear.
        """
        import asyncio
        from datetime import timedelta

        tz = ZoneInfo("Europe/Warsaw")
        today = datetime.now(tz)

        # API retention: ~730 days (2 years). Start from today-730d.
        window_start = today - timedelta(days=730)

        # Clamp to activation_date if later than window (prosumer started later)
        meter = next(
            (m for m in self._meters_data if m["meter_point_id"] == meter_point_id),
            None,
        )
        if not meter and self._meters_data:
            meter = self._meters_data[0]
        if meter and meter.get("activation_date"):
            try:
                act = datetime.fromtimestamp(
                    int(meter["activation_date"]) / 1000, tz=tz
                )
                if act > window_start:
                    window_start = act
            except (ValueError, TypeError, OSError):
                pass

        # Helper to check if a specific day has data (1 mchart call).
        # Retried once: a single API blip must not shift the found date.
        async def has_data_for_day(dt: datetime) -> bool:
            for _attempt in range(2):
                try:
                    await asyncio.sleep(0.7)
                    data = await self.async_get_history_hourly(
                        meter_point_id, dt, include_timestamps=False
                    )
                    # Any zone with sum > 0 means real data
                    # (avoid false-positive on all-zero empty day)
                    for vals in data.values():
                        if vals and any(
                            isinstance(v, (int, float)) and float(v) > 0
                            for v in vals
                            if v is not None
                        ):
                            return True
                    return False
                except Exception:
                    continue
            return False

        # If window_start itself has data, it's the first (common for
        # long-running prosumers). We still need hierarchical walk to find
        # earliest in window if window_start empty.
        start_year = window_start.year
        end_year = today.year

        # Year level: probe late in the year first (a year with any data must
        # have data near its end), then fall back to July and January probes.
        first_year = None
        for y in range(start_year, end_year + 1):
            year_end = datetime(y, 12, 31, tzinfo=tz)
            if year_end > today:
                year_end = today
            probes = [
                today if y == end_year else year_end,
                datetime(y, 7, 1, tzinfo=tz),
                datetime(y, 1, 15, tzinfo=tz),
            ]
            for probe in probes:
                if probe < window_start:
                    probe = datetime(y, window_start.month, 15, tzinfo=tz)
                if probe < window_start or probe > today:
                    continue
                if await has_data_for_day(probe):
                    first_year = y
                    break
            if first_year is not None:
                break
        if first_year is None:
            return None

        # Month level: LINEAR scan from month_start (max 12 probes).
        # v0.2.20: no half-level skipping — probing Jan then Jul skipped over
        # real first months (e.g. May/June), returning e.g. 07-01 instead.
        month_start = window_start.month if first_year == start_year else 1
        first_month = None
        for m in range(month_start, 13):
            probe = datetime(first_year, m, 15, tzinfo=tz)
            if probe < window_start:
                continue
            if await has_data_for_day(probe):
                first_month = m
                break
            # Also check the last day of month in case activation was late
            if m == 12:
                last_day = 31
            else:
                last_day = (
                    datetime(first_year, m + 1, 1, tzinfo=tz) - timedelta(days=1)
                ).day
            probe_late = datetime(first_year, m, last_day, tzinfo=tz)
            if probe_late > today:
                probe_late = today
            if probe_late >= window_start and await has_data_for_day(probe_late):
                first_month = m
                break
        if first_month is None:
            first_month = month_start

        # Day: linear within month (max 31 requests, discreet)
        # If first_month == window_start.month and first_year == start_year,
        # start from window_start.day
        day_start = (
            window_start.day
            if (first_year == start_year and first_month == window_start.month)
            else 1
        )
        for d in range(day_start, 32):
            try:
                probe = datetime(first_year, first_month, d, tzinfo=tz)
            except ValueError:
                continue
            if probe < window_start:
                continue
            if probe > today:
                break
            if await has_data_for_day(probe):
                return probe

        return datetime(first_year, first_month, day_start, tzinfo=tz)

    async def async_get_hourly_statistics(
        self, meter_point_id: str, start_date: datetime = None
    ):
        """Fetch hourly data from start_date to now (smart fetch).

        Returns:
            dict with keys like "import", "import_1", "import_2", "export"
            containing lists of: {"start": datetime, "state": float}
        """
        from datetime import timedelta

        tz = ZoneInfo("Europe/Warsaw")
        now = datetime.now(tz)

        # Default: 1 day ago if no start_date provided (v1.0.1)
        if start_date is None:
            start_date = now - timedelta(days=1)

        # Ensure start_date is timezone-aware
        if start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=tz)

        # Get current meter data
        meter = next(
            (m for m in self._meters_data if m["meter_point_id"] == meter_point_id),
            None,
        )
        if not meter:
            _LOGGER.warning("Meter %s not found for statistics", meter_point_id)
            return {"import": [], "export": []}

        has_zones = meter.get("zone_count", 1) > 1

        # Calculate how many days to fetch
        days_to_fetch = (now.date() - start_date.date()).days + 1
        days_to_fetch = max(1, min(days_to_fetch, 365))  # Cap at 365 days

        _LOGGER.debug(
            "Smart fetch for %s: from %s (%d days, zones=%s)",
            meter_point_id,
            start_date.date(),
            days_to_fetch,
            has_zones,
        )

        # Collect hourly data points
        keys = ["import", "export"]
        if has_zones:
            keys.extend(["import_1", "import_2", "export_1", "export_2"])
        all_points = {k: [] for k in keys}

        for day_offset in range(days_to_fetch):
            target_date = start_date + timedelta(days=day_offset)

            # Skip future dates
            if target_date.date() > now.date():
                break

            if day_offset > 0:
                await asyncio.sleep(0.3)

            day_data = await self.async_get_history_hourly(
                meter_point_id, target_date, include_timestamps=True
            )

            # Process each data key — use API-provided timestamps
            # instead of computing from array index (#26).
            # On DST spring-forward, the API returns 23 points (not 24)
            # with correct Unix timestamps for each hour.
            for key in keys:
                for item in day_data.get(key, []):
                    # With include_timestamps=True, items are
                    # (value, timestamp_ms) tuples
                    if isinstance(item, (list, tuple)):
                        hourly_value, tm_ms = item
                    else:
                        # Fallback for unexpected format
                        continue

                    if hourly_value is not None and hourly_value >= 0:
                        hour_dt = datetime.fromtimestamp(tm_ms / 1000, tz=tz)

                        # Only include points after start_date
                        if hour_dt >= start_date:
                            all_points[key].append(
                                {
                                    "start": hour_dt,
                                    "state": hourly_value,
                                }
                            )

        # Sort by time (oldest first)
        for key in keys:
            all_points[key].sort(key=lambda x: x["start"])

        _LOGGER.info(
            "Smart fetch for %s: %d import, %d export points (from %s)%s",
            meter_point_id,
            len(all_points["import"]),
            len(all_points["export"]),
            start_date.date(),
            (
                f", imp_z1={len(all_points.get('import_1', []))}"
                f", imp_z2={len(all_points.get('import_2', []))}"
                f", exp_z1={len(all_points.get('export_1', []))}"
                f", exp_z2={len(all_points.get('export_2', []))}"
            )
            if has_zones
            else "",
        )

        return all_points

    async def _fetch_all_meters(self):
        data = await self._api_get(DATA_ENDPOINT)
        if not data.get("response"):
            raise EnergaConnectionError("Empty response in fetch_all_meters")

        meters_found = []
        for mp in data["response"].get("meterPoints") or []:
            if not isinstance(mp, dict):
                continue
            # Nested agreementPoints are per-meter and reliable (issue #5).
            nested_ag = mp.get("agreementPoints") or []
            ppe = next(
                (
                    a.get("code")
                    for a in nested_ag
                    if isinstance(a, dict) and a.get("code")
                ),
                None,
            )

            # Match top-level agreementPoint by PPE code (NOT by id — the API
            # returns `code`, not `id`; `a.get("id")` always returns None and
            # every meter was getting the address/date of the first one).
            agreement_points = data["response"].get("agreementPoints") or []
            ag = next(
                (
                    a
                    for a in agreement_points
                    if isinstance(a, dict)
                    and a.get("code")
                    and a.get("code") == ppe
                ),
                {},
            )
            # Unambiguous fallback: a single agreement point belongs to this meter.
            if not ag and len(agreement_points) == 1:
                ag = agreement_points[0]
            # Per-meter nested agreement is authoritative when the top-level
            # list has several points and none matches by code; without this the
            # seller flag (type/dealer) and contract date were silently lost for
            # multi-meter accounts.
            if not ag and nested_ag and isinstance(nested_ag[0], dict):
                ag = nested_ag[0]

            # Resolve PPE from the matched agreement point if still unknown.
            if not ppe:
                ppe = ag.get("code") or mp.get("ppe") or mp.get("dev") or "Unknown"

            serial = mp.get("dev") or mp.get("meterNumber") or "Unknown"

            # Address: from agreement, or use meter name as fallback
            address = ag.get("address")
            if not address and mp.get("name") and mp.get("name") != serial:
                address = mp.get("name")

            # Contract date from top-level agreement (dealer.start)
            c_date = None
            dealer = ag.get("dealer") or {}
            try:
                start_ts = (
                    dealer.get("start") if isinstance(dealer, dict) else None
                )
                if start_ts:
                    c_date = datetime.fromtimestamp(int(start_ts) / 1000).date()
            except (ValueError, TypeError, OSError):
                pass

            # activationDate is at response level, not meterPoint level
            # This is the date the prosumer agreement was activated
            activation_ts = data["response"].get("activationDate")
            if not activation_ts and isinstance(dealer, dict):
                # Fallback to dealer.start if activationDate not at response level
                activation_ts = dealer.get("start")

            # Seller flag ONLY (type Wytwórca). Do NOT OR with obis_minus
            # here: consumer meters (e.g. G11 without PV) also report
            # export OBIS codes with zero readings. Real export ability is
            # detected separately from non-zero export totals
            # (see settlement.is_export_prosumer, v0.2.15+).
            is_prosumer = ag.get("type") == "Wytwórca"

            last_meas_list = mp.get("lastMeasurements") or []
            last_reading_dt = None
            if (
                last_meas_list
                and isinstance(last_meas_list[0], dict)
                and last_meas_list[0].get("date")
            ):
                try:
                    ts_val = int(last_meas_list[0]["date"])
                    last_reading_dt = (
                        datetime.fromtimestamp(
                            ts_val / 1000, tz=ZoneInfo("Europe/Warsaw")
                        )
                        .date()
                        .isoformat()
                    )
                except (ValueError, TypeError, OSError):
                    pass

            last_msg = mp.get("lastMeasurementMsg")

            meter_obj = {
                "meter_point_id": mp.get("id"),
                "ppe": ppe,
                "meter_serial": serial,
                "name": mp.get("name"),
                "tariff": mp.get("tariff"),
                "address": address,
                "contract_date": c_date,
                "activation_date": activation_ts,
                "is_prosumer": is_prosumer,
                "last_measurement_date": last_reading_dt,
                "last_measurement_msg": last_msg,
                "daily_pobor": None,
                "daily_produkcja": None,
                "total_plus": None,
                "total_minus": None,
                "total_plus_1": None,
                "total_plus_2": None,
                "total_minus_1": None,
                "total_minus_2": None,
                "obis_plus": None,
                "obis_minus": None,
                "obis_balance": None,
                "obis_yearly": None,
                "zone_count": 1,
            }

            # Sum all A+ and A- zones; detect multi-zone tariffs (G12w).
            # Track presence separately so genuine 0.0 readings stay 0.0 (#47).
            total_plus_sum = 0.0
            total_minus_sum = 0.0
            saw_plus = False
            saw_minus = False
            zone_numbers_seen = set()
            for m in mp.get("lastMeasurements") or []:
                if not isinstance(m, dict):
                    continue
                zone_name = m.get("zone") or ""
                raw_val = m.get("value")
                if raw_val is None:
                    continue
                try:
                    value = float(raw_val)
                except (TypeError, ValueError):
                    continue
                if "A+" in zone_name:
                    total_plus_sum += value
                    saw_plus = True
                    if "strefa 1" in zone_name:
                        meter_obj["total_plus_1"] = value
                        zone_numbers_seen.add(1)
                    elif "strefa 2" in zone_name:
                        meter_obj["total_plus_2"] = value
                        zone_numbers_seen.add(2)
                if "A-" in zone_name:
                    total_minus_sum += value
                    saw_minus = True
                    if "strefa 1" in zone_name:
                        meter_obj["total_minus_1"] = value
                    elif "strefa 2" in zone_name:
                        meter_obj["total_minus_2"] = value

            if saw_plus:
                meter_obj["total_plus"] = total_plus_sum
            if saw_minus:
                meter_obj["total_minus"] = total_minus_sum

            # Detect zone count from lastMeasurements, with fallback to the
            # tariff name (#45: G11→G12W switch / empty lastMeasurements).
            if len(zone_numbers_seen) > 1:
                meter_obj["zone_count"] = len(zone_numbers_seen)
                _LOGGER.info(
                    "Meter %s: multi-zone tariff detected (%s), %d zones",
                    serial,
                    mp.get("tariff"),
                    meter_obj["zone_count"],
                )
            elif is_two_zone_tariff(mp.get("tariff")):
                meter_obj["zone_count"] = 2
                _LOGGER.info(
                    "Meter %s: multi-zone tariff detected from tariff name "
                    "(%s), 2 zones",
                    serial,
                    mp.get("tariff"),
                )

            for obj in mp.get("meterObjects") or []:
                if not isinstance(obj, dict):
                    continue
                obis = obj.get("obis") or ""
                if obis.startswith("1-0:1.8.0"):
                    meter_obj["obis_plus"] = obis
                elif obis.startswith("1-0:2.8.0"):
                    meter_obj["obis_minus"] = obis
                elif obis == "BP":
                    meter_obj["obis_balance"] = obis
                elif obis == "WytworzonaOddana":
                    meter_obj["obis_yearly"] = obis
            meters_found.append(meter_obj)
        return meters_found

    @staticmethod
    def _extract_chart_points(
        main_chart: list,
        zone_index: int | None = None,
        include_timestamps: bool = False,
    ) -> list:
        """Extract values (or (value, tm_ms) tuples) from raw mainChart points."""
        results = []
        for p in main_chart or []:
            if not isinstance(p, dict):
                continue
            zones = p.get("zones") or []
            if zone_index is not None:
                val = zones[zone_index] if zone_index < len(zones) else None
                val = val or 0.0
            else:
                val = sum(z or 0.0 for z in zones)

            if include_timestamps:
                tm_ms = int(p.get("tm", 0) or 0)
                results.append((val, tm_ms))
            else:
                results.append(val)
        return results

    async def _fetch_chart_raw(
        self, meter_id: str, obis: str, timestamp: int
    ) -> list:
        """Fetch raw mainChart list once for a meter/OBIS/day."""
        params = {
            "meterPoint": meter_id,
            "type": "DAY",
            "meterObject": obis,
            "mainChartDate": str(timestamp),
        }
        # Only add token if it exists, otherwise rely on cookies
        if self._token:
            params["token"] = self._token
        try:
            data = await self._api_get(CHART_ENDPOINT, params=params)
            if not isinstance(data, dict) or not isinstance(
                data.get("response"), dict
            ):
                raise ValueError("Malformed chart response")
            main_chart = data["response"].get("mainChart")
            return main_chart if isinstance(main_chart, list) else []
        except EnergaTokenExpiredError:
            raise  # Propagate to coordinator for re-login
        except Exception as e:
            _LOGGER.error("Error fetching chart for %s: %s", meter_id, e)
            return []

    async def _fetch_chart(
        self,
        meter_id: str,
        obis: str,
        timestamp: int,
        zone_index: int | None = None,
        include_timestamps: bool = False,
    ) -> list:
        """Fetch chart data for a meter.

        Args:
            meter_id: Meter point ID
            obis: OBIS code (e.g. 1-0:1.8.0*255)
            timestamp: Day timestamp in milliseconds
            zone_index: None=sum all zones, 0=zone 1, 1=zone 2
            include_timestamps: If True, return list of (value, tm_ms) tuples
                               instead of just values. Used for statistics
                               to correctly handle DST transitions (#26).
        """
        raw = await self._fetch_chart_raw(meter_id, obis, timestamp)
        return self._extract_chart_points(
            raw,
            zone_index=zone_index,
            include_timestamps=include_timestamps,
        )

    async def _api_get(self, path, params=None):
        for attempt in range(2):
            # Recover from closed session
            if self._session.closed:
                _LOGGER.warning(
                    "Session closed (attempt %d), creating new session and "
                    "re-logging in",
                    attempt + 1,
                )
                self._session = self._create_session_fn()
                await self.async_login()

            url = f"{BASE_URL}{path}"

            # Build params INSIDE the loop so that after re-login
            # the fresh token is used (fixes stale token on retry)
            final_params = params.copy() if params else {}
            if self._token and "token" not in final_params:
                final_params["token"] = self._token

            try:
                self._request_count += 1
                async with self._session.get(
                    url, headers=HEADERS, params=final_params, timeout=self._timeout
                ) as resp:
                    if resp.status in (401, 403):
                        if attempt == 0:
                            self._auth_retry_count += 1
                            _LOGGER.debug(
                                "Token expired (HTTP %d), re-logging in", resp.status
                            )
                            await self.async_login()
                            continue
                        raise EnergaTokenExpiredError(
                            f"API returned {resp.status} for {url}"
                        )
                    resp.raise_for_status()
                    data = await resp.json()

                    # Capture API warnings/errors for HA notifications
                    api_warning = (
                        data.get("warning") if isinstance(data, dict) else None
                    )
                    api_error = data.get("error") if isinstance(data, dict) else None
                    if api_warning and api_warning != self._api_warning:
                        self._api_warning = api_warning
                        _LOGGER.warning("Energa API warning: %s", api_warning)
                        if self._hass:
                            from homeassistant.components import persistent_notification

                            persistent_notification.async_create(
                                self._hass,
                                str(api_warning),
                                title="Energa: Komunikat",
                                notification_id="energa_api_warning",
                            )
                    if api_error and api_error != self._api_error:
                        self._api_error = api_error
                        _LOGGER.error("Energa API error: %s", api_error)
                        if self._hass:
                            from homeassistant.components import persistent_notification

                            persistent_notification.async_create(
                                self._hass,
                                str(api_error),
                                title="Energa: Błąd API",
                                notification_id="energa_api_error",
                            )

                    return data
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                TimeoutError,
                RuntimeError,
            ) as err:
                if attempt == 0:
                    _LOGGER.warning(
                        "Request to %s failed (%s: %s), retrying in 2s...",
                        url,
                        type(err).__name__,
                        err,
                    )
                    await asyncio.sleep(2)
                    continue
                raise EnergaConnectionError(str(err)) from err
        # Should not reach here, but safety net
        raise EnergaConnectionError("Max retries exceeded in _api_get")
