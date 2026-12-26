"""Base of all entities and the way they are added."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Iterator
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.models import GatewaySnapshot, Unit
from .api.profiles import is_supported
from .const import DOMAIN
from .coordinator import ConnectBoxConfigEntry, ConnectBoxCoordinator


class GatewayEntity(CoordinatorEntity[ConnectBoxCoordinator]):
    """Entity of the ConnectBox itself."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: ConnectBoxCoordinator, description: EntityDescription
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_translation_key = description.translation_key or description.key
        self._attr_unique_id = f"{coordinator.gateway_uuid}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.gateway_uuid)}
        )

    @property
    def snapshot(self) -> GatewaySnapshot:
        """Return the latest state of the system."""
        return self.coordinator.data


class UnitEntity(CoordinatorEntity[ConnectBoxCoordinator]):
    """Entity of a ventilation unit and the room it is attached to."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ConnectBoxCoordinator,
        description: EntityDescription,
        device_id: int,
    ) -> None:
        super().__init__(coordinator)
        self.device_id = device_id
        self.entity_description = description
        self._attr_translation_key = description.translation_key or description.key
        self._attr_unique_id = (
            f"{coordinator.gateway_uuid}_{device_id}_{description.key}"
        )
        # The coordinator links the device to the ConnectBox.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.unit_identifier(device_id))}
        )

    @property
    def unit(self) -> Unit | None:
        """Return the latest state of the unit, if it is still attached."""
        return self.coordinator.data.unit(self.device_id)

    @property
    def available(self) -> bool:
        """Return whether the unit is still attached to the ConnectBox."""
        return super().available and self.unit is not None


def supported_units(snapshot: GatewaySnapshot) -> Iterator[Unit]:
    """Return the attached units of the models that were verified."""
    return (unit for unit in snapshot.units if is_supported(unit.device))


type EntityRequest = tuple[Callable[..., Entity], EntityDescription, *tuple[int, ...]]
"""Class and description of an entity, and the device ID of its unit."""


@callback
def async_add_when_reported(
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    reported: Callable[[GatewaySnapshot], Iterable[EntityRequest]],
) -> None:
    """Add each entity once, as soon as the ConnectBox reports what it shows.

    Units can be attached later, also again after their device was deleted, and
    some values are only known after they were requested from the unit.
    """
    coordinator = entry.runtime_data
    known: set[Hashable] = set()

    @callback
    def add_new_entities() -> None:
        new: list[Entity] = []
        for create, description, *arguments in reported(coordinator.data):
            deletions = (
                coordinator.deletions[coordinator.unit_identifier(device_id)]
                for device_id in arguments
            )
            identity: tuple[Any, ...] = (description.key, *arguments, *deletions)
            if identity not in known:
                known.add(identity)
                new.append(create(coordinator, description, *arguments))
        if new:
            async_add_entities(new)

    add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(add_new_entities))
