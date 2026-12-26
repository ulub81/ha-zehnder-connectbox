"""Names of the system and of its rooms, as set in the app."""

from __future__ import annotations

from collections.abc import Iterator

from homeassistant.components.text import TextEntity, TextEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import GatewaySnapshot
from .api.protocol import ROOM_NAME_MAX_BYTES, SITE_NAME_MAX_BYTES
from .const import DOMAIN
from .coordinator import ConnectBoxConfigEntry
from .entity import (
    EntityRequest,
    GatewayEntity,
    UnitEntity,
    async_add_when_reported,
    supported_units,
)

PARALLEL_UPDATES = 0

SITE_NAME = TextEntityDescription(
    key="site_name",
    entity_category=EntityCategory.CONFIG,
    native_min=1,
    native_max=SITE_NAME_MAX_BYTES,
)
ROOM_NAME = TextEntityDescription(
    key="room_name",
    entity_category=EntityCategory.CONFIG,
    native_min=1,
    native_max=ROOM_NAME_MAX_BYTES,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the system name once it is reported, and a room name per unit."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        if snapshot.site is not None:
            yield SiteName, SITE_NAME
        for unit in supported_units(snapshot):
            yield RoomName, ROOM_NAME, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


def _checked_name(value: str, max_bytes: int) -> str:
    """Return the trimmed name, or refuse an empty or too long one."""
    name = value.strip()
    if not name or len(name.encode()) > max_bytes:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_name",
            translation_placeholders={"max_bytes": str(max_bytes)},
        )
    return name


class SiteName(GatewayEntity, TextEntity):
    """Name of the system, as on the app's system name and language page."""

    @property
    def native_value(self) -> str | None:
        """Return the reported name."""
        site = self.snapshot.site
        return site.name if site is not None else None

    @property
    def available(self) -> bool:
        """Return whether the name is reported."""
        return super().available and self.snapshot.site is not None

    async def async_set_value(self, value: str) -> None:
        """Write the name."""
        name = _checked_name(value, SITE_NAME_MAX_BYTES)
        if name != self.native_value:
            await self.coordinator.async_execute(
                self.coordinator.client.set_site_info(name=name)
            )


class RoomName(UnitEntity, TextEntity):
    """Name of the unit's room, as on the app's room page."""

    @property
    def native_value(self) -> str | None:
        """Return the reported name."""
        unit = self.unit
        return unit.room.name if unit is not None else None

    async def async_set_value(self, value: str) -> None:
        """Write the name."""
        name = _checked_name(value, ROOM_NAME_MAX_BYTES)
        unit = self.unit
        if unit is not None and name != unit.room.name:
            await self.coordinator.async_execute(
                self.coordinator.client.set_room_settings(unit.room.room_id, name=name)
            )
