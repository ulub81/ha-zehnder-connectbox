"""Maintenance actions of the ventilation units."""

from __future__ import annotations

from collections.abc import Iterator

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import GatewaySnapshot
from .api.profiles import supports_filter_reset
from .coordinator import ConnectBoxConfigEntry
from .entity import EntityRequest, UnitEntity, async_add_when_reported, supported_units

PARALLEL_UPDATES = 0

FILTER_RESET = ButtonEntityDescription(
    key="reset_filter_timer", entity_category=EntityCategory.CONFIG
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a filter reset for each unit that reports its filter runtime."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        for unit in supported_units(snapshot):
            if supports_filter_reset(unit.device):
                yield FilterResetButton, FILTER_RESET, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


class FilterResetButton(UnitEntity, ButtonEntity):
    """Reset the filter timer after the filter was replaced."""

    @property
    def available(self) -> bool:
        """Return whether the unit reports a runtime that can be reset."""
        unit = self.unit
        return (
            super().available
            and unit is not None
            and supports_filter_reset(unit.device)
        )

    async def async_press(self) -> None:
        """Acknowledge the replacement and reset the runtime."""
        await self.coordinator.async_execute(
            self.coordinator.client.reset_filter_timer(self.device_id)
        )
