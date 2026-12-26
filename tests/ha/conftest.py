"""Fixtures for the integration in Home Assistant with a simulated ConnectBox.

They need pytest-homeassistant-custom-component.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from unittest.mock import patch
from uuid import UUID

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zehnder_connectbox.const import DOMAIN

from ..conftest import HOST
from ..fake_gateway import APP_UUID, CERTIFICATE, GATEWAY_UUID, FakeGateway


@pytest.fixture(autouse=True)
def _load_from_custom_components(enable_custom_integrations: None) -> None:
    """Let Home Assistant find the integration."""


@pytest.fixture(autouse=True)
def _short_delays(monkeypatch: pytest.MonkeyPatch, fast: None) -> None:
    """Do not wait for a simulated gateway."""
    module = "custom_components.zehnder_connectbox.coordinator"
    monkeypatch.setattr(f"{module}.SETUP_PATIENCE", 0.0)
    monkeypatch.setattr(f"{module}.UPDATE_PATIENCE", 0.05)


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Provide the config entry of a paired ConnectBox."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Home",
        unique_id=str(GATEWAY_UUID),
        data={
            "host": HOST,
            "gateway_uuid": str(GATEWAY_UUID),
            "app_uuid": str(APP_UUID),
            "remote_uuid": str(UUID(int=3)),
            "app_id": 1,
            "certificate_sha256": CERTIFICATE,
        },
    )
    config_entry.add_to_hass(hass)
    return config_entry


@pytest.fixture
def all_enabled() -> Iterator[None]:
    """Also create the entities that are disabled at first."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
    ):
        yield


@pytest.fixture
async def loaded(
    hass: HomeAssistant, gateway: FakeGateway, entry: MockConfigEntry
) -> MockConfigEntry:
    """Set the integration up and wait until everything was read once."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    return entry


async def settle(hass: HomeAssistant) -> None:
    """Wait for the background reads and what follows from them."""
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=False)
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is not None:
                await wait_until_idle(coordinator.client)


async def wait_until_idle(client) -> None:
    """Wait until nothing is due and no request is under way."""
    import asyncio

    async with asyncio.timeout(5):
        while (
            client.connection._turns._busy
            or (client.telemetry.next_due() or 0) == 0
            or client._work.is_set()
        ):
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.005)


@pytest.fixture
def state(hass: HomeAssistant, entry: MockConfigEntry) -> Callable[[str], State]:
    """Look up a state by the end of the entity's unique ID."""

    def find(key: str) -> State:
        found = hass.states.get(entity_id(hass, key))
        assert found is not None, key
        return found

    return find


def entity_id(hass: HomeAssistant, key: str) -> str:
    """Return an entity ID by platform and the end of its unique ID."""
    platform, _, suffix = key.partition(".")
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{GATEWAY_UUID}_{suffix}"
    )
    assert found is not None, key
    return found
