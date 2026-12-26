"""Discovery, pairing, options and changes of a ConnectBox."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.data_entry_flow import FlowResultType

from custom_components.zehnder_connectbox import config_flow
from custom_components.zehnder_connectbox.api.models import DiscoveredGateway
from custom_components.zehnder_connectbox.const import DOMAIN

from ..conftest import HOST
from ..fake_gateway import CERTIFICATE, GATEWAY_UUID, NETWORK, FakeGateway

OTHER_UUID = UUID(int=9)
OTHER_HOST = "192.0.2.9"


def found(*gateways: tuple[UUID, str]) -> dict[UUID, DiscoveredGateway]:
    """Return an answer to the discovery."""
    return {uuid: DiscoveredGateway(host, uuid, "Home") for uuid, host in gateways}


@pytest.fixture(autouse=True)
def discovery() -> Iterator[AsyncMock]:
    """Answer the discovery without a network."""
    with patch.object(
        config_flow,
        "discover_gateways",
        AsyncMock(return_value=found((GATEWAY_UUID, HOST))),
    ) as search:
        yield search


async def start(hass, **context) -> dict:
    """Start a flow."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER, **context}
    )


async def answer(hass, result: dict, data: dict | None = None) -> dict:
    """Fill in the current form."""
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], data if data is not None else {}
    )


async def finish_pairing(hass, result: dict) -> dict:
    """Wait until the pairing ended and show what follows."""
    async with asyncio.timeout(5):
        while result["type"] is FlowResultType.SHOW_PROGRESS:
            await asyncio.sleep(0.01)
            await hass.async_block_till_done(wait_background_tasks=False)
            progress = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
            if not any(flow["flow_id"] == result["flow_id"] for flow in progress):
                return {"type": "ended"}
            result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


# --- a new ConnectBox -------------------------------------------------------


async def test_a_single_gateway_is_paired(hass, gateway: FakeGateway) -> None:
    result = await start(hass)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "confirm")
    assert result["description_placeholders"] == {
        "name": "Home",
        "host": HOST,
        "minutes": "2",
    }
    result = await answer(hass, result, {"pairing_name": "  My house "})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["description_placeholders"] == {"minutes": "2"}
    result = await finish_pairing(hass, result)
    assert gateway.apps[-1][1] == "My house"
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.title == "ConnectBox Home"
    assert entry.unique_id == str(GATEWAY_UUID)
    assert entry.data["host"] == HOST
    assert entry.data["app_id"] == 3
    assert entry.data["certificate_sha256"] == CERTIFICATE
    assert set(entry.data) == {
        "host",
        "app_uuid",
        "remote_uuid",
        "app_id",
        "certificate_sha256",
        "gateway_uuid",
    }
    async with asyncio.timeout(5):
        while entry.state is not ConfigEntryState.LOADED:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("name", ["", "   ", "x" * 33, "ä" * 17])
async def test_the_name_must_fit(hass, gateway, name: str) -> None:
    result = await answer(hass, await start(hass), {"pairing_name": name})
    assert result["errors"] == {"pairing_name": "invalid_pairing_name"}
    assert len(gateway.apps) == 2


async def test_pairing_can_be_repeated(hass, gateway, monkeypatch) -> None:
    monkeypatch.setattr(config_flow, "PAIRING_TIMEOUT", 0.05)
    gateway.button_pressed = False
    result = await answer(hass, await start(hass), {"pairing_name": "Test"})
    result = await finish_pairing(hass, result)
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "pair_failed")
    assert result["errors"] == {"base": "pairing_failed"}
    assert not hass.config_entries.async_entries(DOMAIN)
    gateway.button_pressed = True
    result = await answer(hass, result)
    await finish_pairing(hass, result)
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_one_of_several_gateways(hass, gateway, discovery) -> None:
    discovery.return_value = found((OTHER_UUID, OTHER_HOST), (GATEWAY_UUID, HOST))
    result = await start(hass)
    assert result["step_id"] == "select"
    result = await answer(hass, result, {"discovered_gateway": str(GATEWAY_UUID)})
    assert result["description_placeholders"]["host"] == HOST


async def test_nothing_found(hass, gateway, discovery) -> None:
    discovery.return_value = {}
    result = await start(hass)
    assert result["type"] is FlowResultType.MENU
    result = await answer(hass, result, {"next_step_id": "manual"})
    assert result["step_id"] == "manual"
    result = await answer(hass, result, {"host": " 192.0.2.1 "})
    assert result["errors"] == {"base": "cannot_connect"}
    discovery.assert_awaited_with([HOST], first=True)
    discovery.return_value = found((GATEWAY_UUID, HOST))
    result = await answer(hass, result, {"host": HOST})
    assert result["step_id"] == "confirm"


async def test_searching_again(hass, gateway, discovery) -> None:
    discovery.return_value = {}
    result = await start(hass)
    discovery.return_value = found((GATEWAY_UUID, HOST))
    result = await answer(hass, result, {"next_step_id": "retry"})
    assert result["step_id"] == "confirm"


async def test_a_configured_gateway_is_not_offered_again(
    hass, gateway, loaded, discovery
) -> None:
    result = await start(hass)
    assert result["type"] is FlowResultType.MENU
    result = await answer(hass, result, {"next_step_id": "manual"})
    result = await answer(hass, result, {"host": HOST})
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "already_configured",
    )


async def test_the_search_finds_a_configured_gateway_that_moved(
    hass, gateway, loaded, discovery
) -> None:
    NETWORK[OTHER_HOST] = NETWORK.pop(HOST)
    discovery.return_value = found((GATEWAY_UUID, OTHER_HOST))
    await start(hass)
    assert loaded.data["host"] == OTHER_HOST
    async with asyncio.timeout(5):
        while (
            loaded.state is not ConfigEntryState.LOADED
            or loaded.runtime_data.client.connection.host != OTHER_HOST
        ):
            await asyncio.sleep(0.01)
    assert gateway.connections


# --- a ConnectBox that is already set up ------------------------------------


async def test_a_new_address(hass, gateway, loaded, discovery) -> None:
    result = await start(hass, source=SOURCE_RECONFIGURE, entry_id=loaded.entry_id)
    assert result["step_id"] == "reconfigure"
    discovery.return_value = found((OTHER_UUID, OTHER_HOST))
    result = await answer(hass, result, {"host": OTHER_HOST})
    assert result["errors"] == {"base": "wrong_gateway"}
    assert loaded.data["host"] == HOST

    # Discovery may be blocked; then the gateway is asked over TLS.
    discovery.return_value = {}
    result = await answer(hass, result, {"host": OTHER_HOST})
    assert result["errors"] == {"base": "cannot_connect"}
    NETWORK[OTHER_HOST] = gateway
    result = await answer(hass, result, {"host": OTHER_HOST})
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "reconfigure_successful",
    )
    assert loaded.data["host"] == OTHER_HOST
    assert loaded.data["app_id"] == 1
    await hass.async_block_till_done(wait_background_tasks=False)


async def test_reauth_replaces_the_pairing(hass, gateway, loaded, discovery) -> None:
    before = dict(loaded.data)
    gateway.certificate = "b" * 64
    result = await loaded.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert len(gateway.apps) == 2  # nothing happens before the confirmation

    result = await answer(hass, result, {"host": HOST, "pairing_name": ""})
    assert result["errors"] == {"pairing_name": "invalid_pairing_name"}
    discovery.return_value = found((OTHER_UUID, HOST))
    form = {"host": HOST, "pairing_name": "Home Assistant"}
    result = await answer(hass, result, form)
    assert result["errors"] == {"base": "wrong_gateway"}
    assert dict(loaded.data) == before

    discovery.return_value = {}
    result = await answer(hass, result, form)
    await finish_pairing(hass, result)
    assert loaded.data["certificate_sha256"] == "b" * 64
    assert loaded.data["app_id"] == 3
    assert loaded.data["gateway_uuid"] == before["gateway_uuid"]
    assert loaded.data["app_uuid"] != before["app_uuid"]
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    await hass.async_block_till_done(wait_background_tasks=False)


async def test_reauth_that_fails_keeps_the_old_pairing(
    hass, gateway, loaded, monkeypatch
) -> None:
    before = dict(loaded.data)
    monkeypatch.setattr(config_flow, "PAIRING_TIMEOUT", 0.05)
    gateway.button_pressed = False
    result = await loaded.start_reauth_flow(hass)
    result = await answer(hass, result, {"host": HOST, "pairing_name": "Test"})
    result = await finish_pairing(hass, result)
    assert result["step_id"] == "pair_failed"
    assert dict(loaded.data) == before


async def test_reauth_checks_who_answers(hass, gateway, loaded, discovery) -> None:
    discovery.return_value = {}
    with patch.object(
        config_flow,
        "check_gateway_identity",
        side_effect=config_flow.ProtocolError("someone else"),
    ):
        result = await loaded.start_reauth_flow(hass)
        result = await answer(hass, result, {"host": HOST, "pairing_name": "Test"})
    assert result["errors"] == {"base": "cannot_verify_gateway"}
    assert len(gateway.apps) == 2


# --- options ----------------------------------------------------------------


async def test_options(hass, gateway, loaded) -> None:
    assert loaded.runtime_data.client.telemetry.live_interval == 120
    result = await hass.config_entries.options.async_init(loaded.entry_id)
    assert result["step_id"] == "init"
    # It helps to decide whether the units can be asked more often.
    assert result["description_placeholders"] == {"duty_cycle": "38 %"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"telemetry_interval": 5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(loaded.options) == {"telemetry_interval": 5}
    async with asyncio.timeout(5):
        while (
            loaded.state is not ConfigEntryState.LOADED
            or loaded.runtime_data.client.telemetry.live_interval != 300
        ):
            await asyncio.sleep(0.01)


async def test_options_without_a_connection(hass, entry) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    assert result["description_placeholders"] == {"duty_cycle": "?"}
