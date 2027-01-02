"""Regression tests backported from ergo5 v4.16.1–v4.18.2 (#41-#47).

These cover null-safe API parsing, two-zone tariff fallback, genuine zero
readings, fetching mainChart once per OBIS, preserving meter metadata on a
failed refresh, and the new-meter fallback in ``filter_active_meters``.
"""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.energa_mobile.api import EnergaAPI, EnergaConnectionError
from custom_components.energa_mobile.const import (
    filter_active_meters,
    is_two_zone_tariff,
)


class TestIsTwoZoneTariff:
    @pytest.mark.parametrize(
        "tariff",
        [
            "G12",
            "G12W",
            "g12w",
            " G12r ",
            "G12N",
            "G12AS",
            "C12A",
            "C12B",
            "G12W - dom",
        ],
    )
    def test_two_zone_tariffs_match(self, tariff):
        assert is_two_zone_tariff(tariff) is True

    @pytest.mark.parametrize("tariff", [None, "", "G11", "g11", "G13", "C11"])
    def test_non_two_zone_tariffs_excluded(self, tariff):
        assert is_two_zone_tariff(tariff) is False


class TestFilterActiveMeters:
    def test_prefers_positive_readings(self):
        meters = [
            {"meter_point_id": "1", "total_plus": 100.0},
            {"meter_point_id": "2", "total_plus": 0.0, "obis_plus": "X"},
        ]
        assert [m["meter_point_id"] for m in filter_active_meters(meters)] == ["1"]

    def test_new_meter_without_readings_is_kept(self):
        meters = [
            {
                "meter_point_id": "1",
                "total_plus": None,
                "obis_plus": "1-0:1.8.0*255",
            }
        ]
        assert filter_active_meters(meters) == meters

    def test_meter_without_point_id_is_not_active(self):
        assert filter_active_meters([{"total_plus": 0.0}]) == []
        assert filter_active_meters(None) == []


class TestNullSafeMeterParsing:
    @pytest.mark.asyncio
    async def test_null_meter_points(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        api._api_get = AsyncMock(
            return_value={"success": True, "response": {"meterPoints": None}}
        )
        assert await api._fetch_all_meters() == []

    @pytest.mark.asyncio
    async def test_null_nested_fields_and_tariff_fallback(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        api._api_get = AsyncMock(
            return_value={
                "success": True,
                "response": {
                    "agreementPoints": [{"code": "PPE1", "dealer": None}],
                    "meterPoints": [
                        {
                            "id": "123",
                            "dev": "DEV1",
                            "tariff": "G12w",
                            "agreementPoints": None,
                            "lastMeasurements": None,
                            "meterObjects": None,
                        }
                    ],
                },
            }
        )
        meters = await api._fetch_all_meters()
        assert len(meters) == 1
        assert meters[0]["total_plus"] is None
        assert meters[0]["obis_plus"] is None
        assert meters[0]["zone_count"] == 2

    @pytest.mark.asyncio
    async def test_genuine_zero_reading_is_preserved(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        api._api_get = AsyncMock(
            return_value={
                "success": True,
                "response": {
                    "meterPoints": [
                        {
                            "id": "123",
                            "dev": "DEV1",
                            "tariff": "G11",
                            "lastMeasurements": [{"zone": "A+", "value": 0.0}],
                            "meterObjects": None,
                        }
                    ]
                },
            }
        )
        meters = await api._fetch_all_meters()
        assert meters[0]["total_plus"] == 0.0
        assert meters[0]["zone_count"] == 1

    @pytest.mark.asyncio
    async def test_tariff_fallback_with_empty_measurements(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        api._api_get = AsyncMock(
            return_value={
                "success": True,
                "response": {
                    "meterPoints": [
                        {
                            "id": "1",
                            "dev": "D1",
                            "tariff": "G12W",
                            "lastMeasurements": [],
                            "meterObjects": [{"obis": "1-0:1.8.0*255"}],
                        },
                        {
                            "id": "2",
                            "dev": "D2",
                            "tariff": "G11",
                            "lastMeasurements": [],
                            "meterObjects": [{"obis": "1-0:1.8.0*255"}],
                        },
                    ]
                },
            }
        )
        meters = await api._fetch_all_meters()
        assert meters[0]["zone_count"] == 2
        assert meters[1]["zone_count"] == 1


class TestChartFetchOptimization:
    @pytest.mark.asyncio
    async def test_g12w_history_fetches_once_per_obis(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        api._token = None
        api._meters_data = [
            {
                "meter_point_id": "360074",
                "zone_count": 2,
                "obis_plus": "1-0:1.8.0*255",
                "obis_minus": "1-0:2.8.0*255",
            }
        ]
        sample_chart = {
            "response": {
                "mainChart": [
                    {"tm": 1798326000000, "zones": [0.25, 0.981]},
                    {"tm": 1798329600000, "zones": [0.5, 0.0]},
                ]
            }
        }
        api._api_get = AsyncMock(return_value=sample_chart)

        res = await api.async_get_history_hourly(
            "360074",
            datetime(2026, 12, 27, tzinfo=timezone.utc),
            include_timestamps=True,
        )

        assert api._api_get.await_count == 2
        assert res["import"][0][0] == pytest.approx(1.231)
        assert res["import"][0][1] == 1798326000000
        assert res["import"][1] == (0.5, 1798329600000)
        assert res["import_1"] == [(0.25, 1798326000000), (0.5, 1798329600000)]
        assert res["import_2"] == [(0.981, 1798326000000), (0.0, 1798329600000)]
        assert res["export_1"] == res["import_1"]

    @pytest.mark.asyncio
    async def test_daily_charts_fetch_once_per_obis(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        meter = {
            "meter_point_id": "360074",
            "meter_serial": "00069839",
            "zone_count": 2,
            "obis_plus": "1-0:1.8.0*255",
            "obis_minus": "1-0:2.8.0*255",
            "total_plus": 10.0,
            "total_minus": 5.0,
        }
        api._fetch_all_meters = AsyncMock(return_value=[meter])
        api._api_get = AsyncMock(
            return_value={
                "response": {
                    "mainChart": [{"tm": 0, "zones": [1.0, 2.0]}],
                }
            }
        )

        result = await api.async_get_data(force_refresh=True)

        assert api._api_get.await_count == 2
        assert result[0]["daily_pobor"] == 3.0
        assert result[0]["daily_pobor_1"] == 1.0
        assert result[0]["daily_pobor_2"] == 2.0


class TestForceRefreshPreservesMeters:
    def test_force_refresh_keeps_meters_on_fetch_error(self):
        api = EnergaAPI("u", "p", "tok", MagicMock())
        existing = [{"meter_point_id": "1", "meter_serial": "S1", "zone_count": 1}]
        api._meters_data = list(existing)
        api._fetch_all_meters = AsyncMock(
            side_effect=EnergaConnectionError("boom")
        )

        with pytest.raises(EnergaConnectionError):
            asyncio.run(api.async_get_data(force_refresh=True))

        assert api._meters_data == existing
        assert api.get_metrics()["meter_count"] == 1
