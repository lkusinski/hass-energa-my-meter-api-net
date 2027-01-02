"""Tests for EnergaAPI — login, retry, token refresh."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.energa_mobile.api import (
    EnergaAuthError,
    EnergaConnectionError,
    EnergaTokenExpiredError,
)
from tests.conftest import make_mock_response


class TestAsyncLogin:
    """Tests for EnergaAPI.async_login()."""

    @pytest.mark.asyncio
    async def test_login_success(self, api, mock_session):
        """Login succeeds when API returns success=True."""
        # Session init call
        session_resp = make_mock_response(200, {})
        # Login call
        login_resp = make_mock_response(200, {"success": True, "token": "tok123"})

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        result = await api.async_login()

        assert result is True
        assert api._token == "tok123"

    @pytest.mark.asyncio
    async def test_login_invalid_credentials(self, api, mock_session):
        """Login raises EnergaAuthError on invalid credentials."""
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(
            200, {"success": False, "error": "error.login.password"}
        )

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        with pytest.raises(EnergaAuthError):
            await api.async_login()

    @pytest.mark.asyncio
    async def test_login_server_outage_no_error(self, api, mock_session):
        """Login raises EnergaConnectionError when success=false with no auth error."""
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": False})

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        with pytest.raises(EnergaConnectionError):
            await api.async_login()

    @pytest.mark.asyncio
    async def test_login_server_outage_generic_error(self, api, mock_session):
        """Login raises EnergaConnectionError when success=false with non-auth error."""
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(
            200, {"success": False, "error": "server.unavailable"}
        )

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        with pytest.raises(EnergaConnectionError):
            await api.async_login()

    @pytest.mark.asyncio
    async def test_login_http_error(self, api, mock_session):
        """Login raises EnergaConnectionError on HTTP error."""
        session_resp = make_mock_response(200, {})
        # Override: don't raise on resp.json, raise on status check to match code logic
        inner_resp = AsyncMock()
        inner_resp.status = 500
        login_ctx = AsyncMock()
        login_ctx.__aenter__ = AsyncMock(return_value=inner_resp)
        login_ctx.__aexit__ = AsyncMock(return_value=False)

        mock_session.get = MagicMock(side_effect=[session_resp, login_ctx])

        with pytest.raises(EnergaConnectionError):
            await api.async_login()

    @pytest.mark.asyncio
    async def test_login_invalid_json_chains_cause(self, api, mock_session):
        """Invalid JSON body keeps the original error as ``__cause__`` (B904)."""
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(200, {})
        login_resp.__aenter__.return_value.json = AsyncMock(
            side_effect=ValueError("not json")
        )

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        with pytest.raises(EnergaConnectionError) as excinfo:
            await api.async_login()

        assert isinstance(excinfo.value.__cause__, ValueError)

    @pytest.mark.asyncio
    async def test_login_clears_cookies(self, api, mock_session):
        """Login clears cookies and token before re-login."""
        api._token = "old_token"

        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True, "token": "new_token"})
        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        await api.async_login()

        mock_session.cookie_jar.clear.assert_called_once()
        assert api._token == "new_token"

    @pytest.mark.asyncio
    async def test_login_without_token_in_response(self, api, mock_session):
        """Login works even if server doesn't return a token (session-only auth)."""
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True})

        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        result = await api.async_login()

        assert result is True
        assert api._token is None  # No token, but login still succeeded


class TestApiGetRetry:
    """Tests for _api_get retry logic — regression for #25."""

    @pytest.mark.asyncio
    async def test_403_triggers_relogin_and_uses_fresh_token(self, api, mock_session):
        """Regression test for #25: after 403, retry must use the NEW token."""
        api._token = "old_token"

        # First call: 403
        resp_403 = make_mock_response(403, {})
        # Login calls (session init + login)
        login_session = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True, "token": "fresh_token"})
        # Second call: 200 with data
        resp_200 = make_mock_response(200, {"response": {"data": "ok"}})

        mock_session.get = MagicMock(
            side_effect=[resp_403, login_session, login_resp, resp_200]
        )

        result = await api._api_get("/resources/user/data")

        assert result == {"response": {"data": "ok"}}
        # Verify the retried request used fresh_token, not old_token
        # The 4th call (resp_200) should have token=fresh_token in params
        final_call = mock_session.get.call_args_list[-1]
        final_params = final_call[1].get("params", {}) if final_call[1] else {}
        assert final_params.get("token") == "fresh_token"

    @pytest.mark.asyncio
    async def test_double_403_raises_token_expired(self, api, mock_session):
        """Two consecutive 403s should raise EnergaTokenExpiredError."""
        api._token = "bad_token"

        # First 403
        resp_403_1 = make_mock_response(403, {})
        # Re-login
        login_session = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True, "token": "still_bad"})
        # Second 403
        resp_403_2 = make_mock_response(403, {})

        mock_session.get = MagicMock(
            side_effect=[resp_403_1, login_session, login_resp, resp_403_2]
        )

        with pytest.raises(EnergaTokenExpiredError):
            await api._api_get("/resources/user/data")

    @pytest.mark.asyncio
    async def test_successful_request_no_retry(self, api, mock_session):
        """Normal 200 response requires no retry."""
        api._token = "valid_token"
        resp = make_mock_response(200, {"response": {"ok": True}})
        mock_session.get = MagicMock(return_value=resp)

        result = await api._api_get("/resources/user/data")

        assert result == {"response": {"ok": True}}
        assert mock_session.get.call_count == 1

    @pytest.mark.asyncio
    async def test_closed_session_recovery(self, api, mock_session):
        """Closed session triggers new session creation and re-login."""
        mock_session.closed = True

        new_session = MagicMock(spec=aiohttp.ClientSession)
        new_session.closed = False
        new_session.cookie_jar = MagicMock()
        new_session.cookie_jar.__len__ = lambda self: 1

        # After session creation: login calls + actual request
        login_session = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True, "token": "new_tok"})
        data_resp = make_mock_response(200, {"response": "data"})
        new_session.get = MagicMock(side_effect=[login_session, login_resp, data_resp])

        api._create_session_fn = lambda: new_session

        result = await api._api_get("/resources/user/data")

        assert result == {"response": "data"}
        assert api._session is new_session


class TestFindFirstDataDate:
    """v0.2.20: hierarchical detection must not skip months (May/June bug)."""

    @pytest.mark.asyncio
    async def test_finds_true_first_month(self, api, mock_session):
        """Data since May 9 -> detected date is May 9, not July 1."""
        from datetime import date, timedelta
        from unittest.mock import patch

        first = date.today() - timedelta(days=120)

        async def fake_hourly(meter_point_id, dt, include_timestamps=False):
            if dt.date() >= first:
                return {"import": [1.0] * 24}
            return {"import": [0.0] * 24}

        api._meters_data = [{"meter_point_id": "m1"}]
        api.async_get_history_hourly = fake_hourly
        with patch("asyncio.sleep", new=AsyncMock()):
            found = await api.async_find_first_data_date("m1")
        assert found is not None
        assert found.date() == first

    @pytest.mark.asyncio
    async def test_finds_recent_month_start(self, api, mock_session):
        """Data started a few days ago -> probes near today, not just Jan/Jul."""
        from datetime import date, timedelta
        from unittest.mock import patch

        first = date.today() - timedelta(days=3)

        async def fake_hourly(meter_point_id, dt, include_timestamps=False):
            if dt.date() >= first:
                return {"import": [1.0] * 24}
            return {"import": [0.0] * 24}

        api._meters_data = [{"meter_point_id": "m1"}]
        api.async_get_history_hourly = fake_hourly
        with patch("asyncio.sleep", new=AsyncMock()):
            found = await api.async_find_first_data_date("m1")
        assert found is not None
        assert found.date() == first

    @pytest.mark.asyncio
    async def test_no_data_returns_none(self, api, mock_session):
        """Empty window -> None (no crash)."""
        from unittest.mock import patch

        async def fake_hourly(meter_point_id, dt, include_timestamps=False):
            return {"import": [0.0] * 24}

        api._meters_data = [{"meter_point_id": "m1"}]
        api.async_get_history_hourly = fake_hourly
        with patch("asyncio.sleep", new=AsyncMock()):
            assert await api.async_find_first_data_date("m1") is None


class TestBoundedTimeouts:
    """Regression for 2026-09-18 startup stall: every Energa request must be
    bounded so a slow/hanging endpoint can never hold Core setup for the
    aiohttp 5-minute default."""

    def test_default_timeout_is_bounded(self, api):
        assert isinstance(api._timeout, aiohttp.ClientTimeout)
        assert api._timeout.total == 30
        assert api._timeout.connect == 10

    @pytest.mark.asyncio
    async def test_api_get_passes_timeout(self, api, mock_session):
        resp = make_mock_response(200, {"response": {}})
        mock_session.get = MagicMock(return_value=resp)

        await api._api_get("/x")

        _, kwargs = mock_session.get.call_args
        assert kwargs.get("timeout") is api._timeout

    @pytest.mark.asyncio
    async def test_login_passes_timeout(self, api, mock_session):
        session_resp = make_mock_response(200, {})
        login_resp = make_mock_response(200, {"success": True, "token": "t"})
        mock_session.get = MagicMock(side_effect=[session_resp, login_resp])

        await api.async_login()

        assert mock_session.get.call_count == 2
        for call in mock_session.get.call_args_list:
            assert call.kwargs.get("timeout") is api._timeout


class TestAsyncGetDataDailyCache:
    """Regression for 2026-09-18: ``force_refresh=False`` (called by every
    platform during setup) must NOT re-issue the daily chart requests."""

    def _meter(self):
        return {
            "meter_point_id": 123456,
            "meter_serial": "30132815",
            "obis_plus": "1-0:1.8.0*255",
            "obis_minus": "1-0:2.8.0*255",
            "zone_count": 1,
            "total_plus": 100.0,
            "total_minus": 50.0,
        }

    @pytest.mark.asyncio
    async def test_force_refresh_false_is_a_cache_read(self, api):
        api._fetch_all_meters = AsyncMock(return_value=[self._meter()])
        api._fetch_chart_raw = AsyncMock(return_value=[{"tm": 0, "zones": [3.0]}])

        first = await api.async_get_data(force_refresh=True)
        assert first[0]["daily_pobor"] == 3.0
        assert api._fetch_chart_raw.await_count > 0

        api._fetch_chart_raw.reset_mock()
        cached = await api.async_get_data(force_refresh=False)

        assert api._fetch_chart_raw.await_count == 0
        assert api._fetch_all_meters.await_count == 1
        assert cached[0]["daily_pobor"] == 3.0

    @pytest.mark.asyncio
    async def test_force_refresh_true_refetches_daily_charts(self, api):
        api._fetch_all_meters = AsyncMock(return_value=[self._meter()])
        api._fetch_chart_raw = AsyncMock(return_value=[{"tm": 0, "zones": [1.0]}])

        await api.async_get_data(force_refresh=True)
        await api.async_get_data(force_refresh=False)
        assert api._fetch_chart_raw.await_count > 0

        api._fetch_chart_raw.reset_mock()
        await api.async_get_data(force_refresh=True)
        assert api._fetch_chart_raw.await_count > 0
