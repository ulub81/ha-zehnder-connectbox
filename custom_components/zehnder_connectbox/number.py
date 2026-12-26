"""Durations that can be set for the system and its ventilation units."""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.client import ConnectBoxClient
from .api.models import GatewaySnapshot, Unit
from .api.profiles import (
    BOOST_DURATION_MAXIMUM,
    BOOST_DURATION_MINIMUM,
    BOOST_DURATION_STEP,
    LEVEL_ONE_RUNTIME_VALUES,
    level_one_runtime,
    supports_boost,
)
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


@dataclass(frozen=True, kw_only=True)
class UnitNumberDescription(NumberEntityDescription):
    """Describe a duration that belongs to a unit or its room."""

    value_fn: Callable[[Unit], int | None]
    """Return the duration, or none while it cannot be changed."""
    set_fn: Callable[[ConnectBoxClient, Unit, int], Coroutine[Any, Any, None]]
    invalid_key: str
    """What is told for a value that is not a whole number."""


UNIT_NUMBERS = (
    # The app offers 15 to 120 minutes per room.
    UnitNumberDescription(
        key="boost_duration",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=BOOST_DURATION_MINIMUM,
        native_max_value=BOOST_DURATION_MAXIMUM,
        native_step=BOOST_DURATION_STEP,
        mode=NumberMode.BOX,
        value_fn=lambda unit: (
            unit.room.boost_duration if supports_boost(unit.room, unit.device) else None
        ),
        set_fn=lambda client, unit, value: client.set_boost_duration(
            unit.room.room_id, value
        ),
        invalid_key="invalid_boost_duration",
    ),
    # Set on the unit's page in the app to 15, 30, 45 or 60 minutes.
    UnitNumberDescription(
        key="level_one_runtime",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=LEVEL_ONE_RUNTIME_VALUES[0],
        native_max_value=LEVEL_ONE_RUNTIME_VALUES[-1],
        native_step=LEVEL_ONE_RUNTIME_VALUES[1] - LEVEL_ONE_RUNTIME_VALUES[0],
        mode=NumberMode.BOX,
        value_fn=lambda unit: level_one_runtime(unit.device),
        set_fn=lambda client, unit, value: client.set_level_one_runtime(
            unit.device.device_id, value
        ),
        invalid_key="invalid_level_one_runtime",
    ),
)
SUMMER_DURATION = NumberEntityDescription(
    key="summer_ventilation_duration",
    entity_category=EntityCategory.CONFIG,
    device_class=NumberDeviceClass.DURATION,
    native_unit_of_measurement=UnitOfTime.HOURS,
    native_min_value=1,
    native_max_value=24,
    native_step=1,
    mode=NumberMode.BOX,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the durations once they are reported."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        if snapshot.summer_ventilation_settings is not None:
            yield SummerDurationNumber, SUMMER_DURATION
        for unit in supported_units(snapshot):
            for description in UNIT_NUMBERS:
                if description.value_fn(unit) is not None:
                    yield UnitNumber, description, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


def _whole(value: float, invalid_key: str) -> int:
    """Return a whole number, or refuse any other."""
    if not float(value).is_integer():
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key=invalid_key
        )
    return int(value)


class UnitNumber(UnitEntity, NumberEntity):
    """One duration of a unit or its room."""

    entity_description: UnitNumberDescription

    @property
    def native_value(self) -> int | None:
        """Return the reported duration."""
        unit = self.unit
        return self.entity_description.value_fn(unit) if unit is not None else None

    @property
    def available(self) -> bool:
        """Return whether the duration is reported and can be changed."""
        return super().available and self.native_value is not None

    async def async_set_native_value(self, value: float) -> None:
        """Write the duration, unless it is set already."""
        minutes = _whole(value, self.entity_description.invalid_key)
        unit = self.unit
        if unit is not None and minutes != self.native_value:
            await self.coordinator.async_execute(
                self.entity_description.set_fn(self.coordinator.client, unit, minutes)
            )


class SummerDurationNumber(GatewayEntity, NumberEntity):
    """Duration of the next summer ventilation interval in hours."""

    @property
    def native_value(self) -> int | None:
        """Return the reported duration."""
        settings = self.snapshot.summer_ventilation_settings
        return settings.duration_hours if settings is not None else None

    @property
    def available(self) -> bool:
        """Allow changes between two intervals, also with the function off."""
        settings = self.snapshot.summer_ventilation_settings
        return (
            super().available
            and settings is not None
            and settings.duration_valid
            and self.snapshot.run_state.summer_ventilation is False
        )

    async def async_set_native_value(self, value: float) -> None:
        """Write the duration and keep the function setting."""
        await self.coordinator.async_execute(
            self.coordinator.client.set_summer_configuration(
                duration_hours=_whole(value, "invalid_summer_duration")
            )
        )
