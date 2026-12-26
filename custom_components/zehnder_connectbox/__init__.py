"""Zehnder ConnectBox integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import (
    ConnectBoxConfigEntry,
    ConnectBoxCoordinator,
    async_remove_stored_data,
)
from .services import async_setup_services

PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DATETIME,
    Platform.FAN,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.UPDATE,
)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Entities of earlier test builds, by platform and unique-ID suffix: the
# switches that read a unit's app properties for the diagnostics, and the
# internet access, which was briefly an indicator and is now a switch.
STALE_ENTITIES = (
    (Platform.SWITCH, "_property_capture"),
    (Platform.BINARY_SENSOR, "_remote_access"),
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services that edit the schedules."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConnectBoxConfigEntry) -> bool:
    """Set up one paired ConnectBox."""
    coordinator = ConnectBoxCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _remove_stale_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConnectBoxConfigEntry) -> bool:
    """Unload an entry; its coordinator then ends the connection."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConnectBoxConfigEntry) -> None:
    """Forget what was remembered for a removed ConnectBox."""
    await async_remove_stored_data(hass, entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConnectBoxConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow to delete a unit that is no longer attached to the ConnectBox."""
    coordinator: ConnectBoxCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return False  # it is not known what is attached
    identifiers = {
        identifier for domain, identifier in device.identifiers if domain == DOMAIN
    }
    attached = {
        coordinator.gateway_uuid,
        *(
            coordinator.unit_identifier(unit.device.device_id)
            for unit in coordinator.data.units
        ),
    }
    if identifiers & attached:
        return False
    coordinator.deletions.update(identifiers)
    return True


@callback
def _remove_stale_entities(hass: HomeAssistant, entry: ConnectBoxConfigEntry) -> None:
    """Remove registry entries that no entity provides any more."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if any(
            item.domain == platform and item.unique_id.endswith(suffix)
            for platform, suffix in STALE_ENTITIES
        ):
            registry.async_remove(item.entity_id)
