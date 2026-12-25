"""Shared fixtures for Energa integration tests."""

import sys
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

# Mock homeassistant modules so we can import integration code
# without installing the full homeassistant package
_HA_MODULES = [
    "homeassistant",
    "homeassistant.core",
    "homeassistant.config_entries",
    "homeassistant.data_entry_flow",
    "homeassistant.helpers",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.selector",
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.event",
    "homeassistant.helpers.frame",
    "homeassistant.helpers.restore_state",
    "homeassistant.helpers.storage",
    "homeassistant.loader",
    "homeassistant.components",
    "homeassistant.components.sensor",
    "homeassistant.components.button",
    "homeassistant.components.binary_sensor",
    "homeassistant.components.date",
    "homeassistant.components.frontend",
    "homeassistant.components.lovelace",
    "homeassistant.components.recorder",
    "homeassistant.components.recorder.models",
    "homeassistant.components.recorder.models.statistics",
    "homeassistant.components.recorder.statistics",
    "homeassistant.components.persistent_notification",
    "homeassistant.components.energy",
    "homeassistant.components.energy.data",
    "homeassistant.const",
    "homeassistant.util",
    "homeassistant.util.dt",
    "homeassistant.exceptions",
]

for mod_name in _HA_MODULES:
    if mod_name not in sys.modules:
        sys.modules[mod_name] = MagicMock()


# Ensure AbortFlow is a real exception class (needed for pytest.raises)
class _AbortFlow(Exception):
    def __init__(self, reason=""):
        self.reason = reason
        super().__init__(reason)


sys.modules["homeassistant.data_entry_flow"].AbortFlow = _AbortFlow


class _ConfigFlow:
    def __init_subclass__(cls, **kwargs):
        pass


class _OptionsFlow:
    def __init_subclass__(cls, **kwargs):
        pass


config_entries_mod = sys.modules["homeassistant.config_entries"]
config_entries_mod.ConfigFlow = _ConfigFlow
config_entries_mod.OptionsFlow = _OptionsFlow

# Ensure config_entries has the FlowResult type
sys.modules["homeassistant"].config_entries = config_entries_mod

# Provide SensorDeviceClass, SensorStateClass, SensorEntity as mock enums
sensor_mod = sys.modules["homeassistant.components.sensor"]
sensor_mod.SensorDeviceClass = MagicMock()
sensor_mod.SensorStateClass = MagicMock()


class _MockSensorEntity:
    @property
    def extra_state_attributes(self):
        return getattr(self, "_attr_extra_state_attributes", {})


sensor_mod.SensorEntity = _MockSensorEntity

# Provide ButtonEntity as mock class
button_mod = sys.modules["homeassistant.components.button"]
button_mod.ButtonEntity = type("ButtonEntity", (), {})

# Provide DateEntity as mock class
date_mod = sys.modules["homeassistant.components.date"]
date_mod.DateEntity = type("DateEntity", (), {})

# Provide BinarySensorEntity and BinarySensorDeviceClass as mock class
binary_sensor_mod = sys.modules["homeassistant.components.binary_sensor"]
binary_sensor_mod.BinarySensorDeviceClass = MagicMock()


class _MockBinarySensorEntity:
    @property
    def extra_state_attributes(self):
        return getattr(self, "_attr_extra_state_attributes", {})


binary_sensor_mod.BinarySensorEntity = _MockBinarySensorEntity


comp_mod = sys.modules["homeassistant.components"]
comp_mod.sensor = sensor_mod
comp_mod.button = button_mod
comp_mod.binary_sensor = binary_sensor_mod
comp_mod.date = date_mod
comp_mod.frontend = sys.modules["homeassistant.components.frontend"]
comp_mod.lovelace = sys.modules["homeassistant.components.lovelace"]
comp_mod.recorder = sys.modules["homeassistant.components.recorder"]
comp_mod.persistent_notification = sys.modules[
    "homeassistant.components.persistent_notification"
]


recorder_models = sys.modules["homeassistant.components.recorder.models"]


class _StatisticMetaData:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


recorder_models.StatisticMetaData = _StatisticMetaData


class _StatisticMeanType:
    NONE = 0


recorder_models.StatisticMeanType = _StatisticMeanType

coord_mod = sys.modules["homeassistant.helpers.update_coordinator"]


class _CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator


coord_mod.CoordinatorEntity = _CoordinatorEntity


class _DataUpdateCoordinator:
    def __init__(self, *args, **kwargs):
        pass

    async def async_shutdown(self):
        """No-op base shutdown for tests."""


coord_mod.DataUpdateCoordinator = _DataUpdateCoordinator
coord_mod.UpdateFailed = Exception

restore_mod = sys.modules["homeassistant.helpers.restore_state"]


class _RestoreEntity:
    pass


restore_mod.RestoreEntity = _RestoreEntity

# Now safe to import (Home Assistant modules are mocked above)
from custom_components.energa_mobile.api import EnergaAPI  # noqa: E402


@pytest.fixture
def mock_session():
    """Create a mock aiohttp.ClientSession."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.cookie_jar = MagicMock()
    session.cookie_jar.__len__ = lambda self: 3
    return session


@pytest.fixture
def api(mock_session):
    """Create an EnergaAPI instance with mocked session."""
    return EnergaAPI(
        username="test@example.com",
        password="testpass",
        device_token="abc123",
        session=mock_session,
    )


@pytest.fixture
def g11_user_data():
    """Sample API response for a single-zone G11 meter."""
    return {
        "success": True,
        "response": {
            "meterPoints": [
                {
                    "id": 123456,
                    "dev": "30132815",
                    "tariff": "G11",
                    "name": "30132815",
                    "lastMeasurements": [
                        {"zone": "A+", "value": 26955.924, "unit": ""},
                        {"zone": "A-", "value": 27048.755, "unit": ""},
                    ],
                    "meterObjects": [
                        {"obis": "1-0:1.8.0*255", "name": None},
                        {"obis": "1-0:2.8.0*255", "name": None},
                    ],
                    "agreementPoints": [{"code": "590243800000000001"}],
                }
            ],
            "agreementPoints": [
                {
                    "code": "590243800000000001",
                    "address": "00-001 Warszawa, Testowa 1",
                }
            ],
            "activationDate": "2025-06-11",
        },
    }


@pytest.fixture
def g12w_user_data():
    """Sample API response for a multi-zone G12W meter."""
    return {
        "success": True,
        "response": {
            "meterPoints": [
                {
                    "id": 300001,
                    "dev": "12345678",
                    "tariff": "G12W",
                    "name": "12345678",
                    "lastMeasurements": [
                        {"zone": "A+ strefa 1", "value": 19279.234, "unit": ""},
                        {"zone": "A+ strefa 2", "value": 26170.309, "unit": ""},
                        {"zone": "A- strefa 1", "value": 15579.564, "unit": ""},
                        {"zone": "A- strefa 2", "value": 13947.306, "unit": ""},
                    ],
                    "meterObjects": [
                        {"obis": "1-0:1.8.1*255", "name": None},
                        {"obis": "1-0:1.8.2*255", "name": None},
                        {"obis": "1-0:2.8.1*255", "name": None},
                        {"obis": "1-0:2.8.2*255", "name": None},
                    ],
                    "agreementPoints": [{"code": "590243890000000001"}],
                }
            ],
            "agreementPoints": [
                {
                    "code": "590243890000000001",
                    "address": "ul. Testowa 1",
                }
            ],
            "activationDate": "2026-03-15",
        },
    }


def make_mock_response(status=200, json_data=None):
    """Create a mock aiohttp response with __aenter__/__aexit__."""
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=json_data or {})
    response.raise_for_status = MagicMock()
    if status >= 400:
        response.raise_for_status.side_effect = aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=status
        )

    # Context manager support
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx
