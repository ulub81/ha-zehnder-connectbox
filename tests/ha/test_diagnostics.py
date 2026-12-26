"""The diagnostics help with a fault and give nothing private away."""

from __future__ import annotations

import json
from unittest.mock import patch

from custom_components.zehnder_connectbox import coordinator as coordinator_module
from custom_components.zehnder_connectbox.diagnostics import (
    async_get_config_entry_diagnostics,
)

from ..conftest import HOST
from ..fake_gateway import CERTIFICATE, FakeGateway


async def test_diagnostics(hass, gateway: FakeGateway, entry) -> None:
    from .conftest import settle

    gateway.unit(7).refused = {(25, 0, 1): 2}
    gateway.unit(7).sensors[42] = 99
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    data = await async_get_config_entry_diagnostics(hass, entry)
    office, bedroom = data["attached_devices"]
    refused = office["values"]["values"]["extract_air_temperature"]
    assert refused == {
        "reported": False,
        "confirmed_minutes_ago": None,
        "waiting_minutes": None,
        "failures": 1,
        "last_result": 2,
    }
    assert bedroom["values"]["values"]["supply_fan_speed"] == {
        "reported": True,
        "confirmed_minutes_ago": 0,
        "waiting_minutes": None,
        "failures": 0,
        "last_result": None,
    }
    assert office["other_sensor_readings"] == {"42": 99}
    assert office["model"] == "ComfoSpot 50"
    assert data["radio"]["requests_last_hour"] == data["radio"]["requests"] >= 44
    assert data["connection"]["connected"] == 2  # a refusal costs a connection
    assert data["connection"]["answer_times_ms"]["ROOMS_REQUEST"]["count"] >= 2
    assert data["gateway"]["run_mode"] == "automatic"
    assert data["gateway"]["refused_data"] == []


async def test_nothing_private_is_given_away(hass, gateway, loaded) -> None:
    text = json.dumps(await async_get_config_entry_diagnostics(hass, loaded))
    for secret in (
        HOST,
        CERTIFICATE,
        loaded.data["gateway_uuid"],
        loaded.data["app_uuid"],
        loaded.data["remote_uuid"],
        "SERIAL-1",
        "Office",
        "Bedroom",
        "Phone",
        "Winter",
        "Weekday",
        "Berlin",
    ):
        assert secret not in text, secret


async def test_diagnostics_without_a_connectbox(hass, gateway, entry) -> None:
    """They are asked for in particular when the setup fails."""
    gateway.offline = True
    with patch.object(coordinator_module, "discover_gateways", return_value={}):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data == {"available": False, "state": "setup_retry", "options": {}}
