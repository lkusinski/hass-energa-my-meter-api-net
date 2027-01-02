"""Regression tests for issue #13: current-month bank froze between reloads."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from custom_components.energa_mobile.coordinator import (
    TIMEZONE,
    EnergaCoordinator,
)


def _coordinator(monthly=None, fetched_at=None):
    api = MagicMock()
    api._meters_data = []
    api.async_get_monthly_history = AsyncMock()
    entry = MagicMock()
    entry.options = {}

    coord = EnergaCoordinator(MagicMock(), api, entry)
    coord._meter_totals = {"55932": {"import": 100.0, "export": 50.0}}
    coord._monthly = monthly or {}
    coord._monthly_api_fetched_at = fetched_at or {}
    coord._async_compute_period_sums = AsyncMock(return_value={})
    coord._async_compute_monthly_sums = AsyncMock(return_value={})
    coord._async_compute_hourly_saldos = AsyncMock(return_value={})
    return coord


async def test_current_year_is_refreshed_after_ttl():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    old = datetime(now.year - 1, 1, 1, tzinfo=TIMEZONE)
    prev = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    monthly = {"55932": {prev: {"import": 1.0, "export": 2.0}}}
    coord = _coordinator(monthly, {"55932": old})
    coord.api.async_get_monthly_history.return_value = {
        current: {"import": 826.11, "export": 208.43}
    }

    await coord.async_refresh_settlement(notify=False)

    coord.api.async_get_monthly_history.assert_awaited_once_with(
        "55932",
        years=[now.year - 1, now.year] if now.month == 1 else [now.year],
    )
    assert coord._monthly["55932"][current]["import"] == 826.11
    assert coord._monthly["55932"][current]["export"] == 208.43


async def test_current_year_is_not_refetched_within_ttl():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    monthly = {"55932": {current: {"import": 826.11, "export": 208.43}}}
    coord = _coordinator(monthly, {"55932": now})
    coord.api.async_get_monthly_history.return_value = {
        current: {"import": 900.0, "export": 300.0}
    }

    await coord.async_refresh_settlement(notify=False)

    coord.api.async_get_monthly_history.assert_not_awaited()
    assert coord._monthly["55932"][current]["import"] == 826.11


async def test_fresh_api_snapshot_never_moves_current_month_backwards():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    old = now - timedelta(hours=2)
    monthly = {"55932": {current: {"import": 826.11, "export": 208.43}}}
    coord = _coordinator(monthly, {"55932": old})
    coord.api.async_get_monthly_history.return_value = {
        current: {"import": 800.0, "export": 200.0}
    }

    await coord.async_refresh_settlement(notify=False)

    assert coord._monthly["55932"][current]["import"] == 826.11
    assert coord._monthly["55932"][current]["export"] == 208.43


async def test_recorder_merge_updates_directions_independently_for_current_month():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    monthly = {"55932": {current: {"import": 826.11, "export": 208.43}}}
    coord = _coordinator(monthly, {"55932": now})
    coord._async_compute_monthly_sums = AsyncMock(
        return_value={"55932": {current: {"import": 900.0, "export": 40.0}}}
    )

    await coord.async_refresh_settlement(notify=False)

    assert coord._monthly["55932"][current]["import"] == 900.0
    assert coord._monthly["55932"][current]["export"] == 208.43


async def test_closed_month_is_finalized_from_api():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    prev = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    monthly = {"55932": {prev: {"import": 100.0, "export": 20.0}}}
    coord = _coordinator(monthly, {"55932": now - timedelta(hours=2)})
    coord.api.async_get_monthly_history.return_value = {
        prev: {"import": 110.0, "export": 25.0},
        current: {"import": 5.0, "export": 1.0},
    }

    await coord.async_refresh_settlement(notify=False)

    assert coord._monthly["55932"][prev] == {"import": 110.0, "export": 25.0}


async def test_empty_closed_month_snapshot_does_not_wipe_cache():
    now = datetime.now(TIMEZONE)
    current = (now.year, now.month)
    prev = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    monthly = {"55932": {prev: {"import": 100.0, "export": 20.0}}}
    coord = _coordinator(monthly, {"55932": now - timedelta(hours=2)})
    coord.api.async_get_monthly_history.return_value = {
        prev: {"import": 0.0, "export": 0.0},
        current: {"import": 5.0, "export": 1.0},
    }

    await coord.async_refresh_settlement(notify=False)

    assert coord._monthly["55932"][prev] == {"import": 100.0, "export": 20.0}
