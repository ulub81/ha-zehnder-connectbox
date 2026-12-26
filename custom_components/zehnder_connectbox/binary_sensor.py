"""Indicators of the ConnectBox and its ventilation units."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import GatewaySnapshot, Unit
from .api.profiles import (
    CO2_SENSOR_STATUS,
    EXTRACT_AIR_SENSOR_STATUS,
    HUMIDITY_SENSOR_STATUS,
    INCOMING_AIR_SENSOR_STATUS,
    VALUE_NAMES,
    PropertySpec,
    error_codes,
    has_fault,
    has_filter_warning,
    sensor_available,
    settings_verified,
    supply_only_operation,
)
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
class UnitIndicatorDescription(BinarySensorEntityDescription):
    """Describe an indicator of a unit."""

    value_fn: Callable[[Unit], bool | None]
    exists_fn: Callable[[Unit], bool] = lambda _unit: True
    attributes_fn: Callable[[Unit], dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class GatewayIndicatorDescription(BinarySensorEntityDescription):
    """Describe an indicator of the ConnectBox itself."""

    value_fn: Callable[[GatewaySnapshot], bool | None]


def _sensor_indicator(key: str, spec: PropertySpec) -> UnitIndicatorDescription:
    """Describe whether the unit has one of its sensors.

    The reading of a missing sensor is unavailable, so this tells little more.
    """
    return UnitIndicatorDescription(
        key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda unit: sensor_available(unit.device, spec),
        exists_fn=lambda unit: settings_verified(unit.device),
    )


UNIT_INDICATORS = (
    # Whether the unit sends all the values the ConnectBox asks it for.
    UnitIndicatorDescription(
        key="responding",
        translation_key="readings_complete",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: unit.device.complete,
        attributes_fn=lambda unit: {
            "missing_values": [
                VALUE_NAMES[value_id] for value_id in unit.device.missing_values
            ]
        },
    ),
    UnitIndicatorDescription(
        key="supply_only",
        value_fn=lambda unit: supply_only_operation(unit.device),
        exists_fn=lambda unit: settings_verified(unit.device),
    ),
    UnitIndicatorDescription(
        key="filter_warning",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: has_filter_warning(unit.device),
    ),
    UnitIndicatorDescription(
        key="fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: has_fault(unit.device),
        attributes_fn=lambda unit: {"error_codes": error_codes(unit.device)},
    ),
    _sensor_indicator("extract_air_sensor_available", EXTRACT_AIR_SENSOR_STATUS),
    _sensor_indicator("incoming_air_sensor_available", INCOMING_AIR_SENSOR_STATUS),
    _sensor_indicator("humidity_sensor_available", HUMIDITY_SENSOR_STATUS),
    _sensor_indicator("co2_sensor_available", CO2_SENSOR_STATUS),
)
GATEWAY_INDICATORS = (
    # The run state's standbyModeActive: the absence planner's period runs.
    GatewayIndicatorDescription(
        key="absence_active", value_fn=lambda snapshot: snapshot.run_state.standby
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the indicators of the ConnectBox and its units."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        for description in GATEWAY_INDICATORS:
            if description.value_fn(snapshot) is not None:
                yield GatewayIndicator, description
        for unit in supported_units(snapshot):
            for indicator in UNIT_INDICATORS:
                if indicator.exists_fn(unit):
                    yield UnitIndicator, indicator, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


class UnitIndicator(UnitEntity, BinarySensorEntity):
    """One indicator of a unit."""

    entity_description: UnitIndicatorDescription

    @property
    def is_on(self) -> bool | None:
        """Return the state the unit reported."""
        unit = self.unit
        return self.entity_description.value_fn(unit) if unit is not None else None

    @property
    def available(self) -> bool:
        """Return whether the state is known."""
        return super().available and self.is_on is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the details, if the indicator has any."""
        unit = self.unit
        if unit is None or self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(unit)


class GatewayIndicator(GatewayEntity, BinarySensorEntity):
    """One indicator of the ConnectBox itself."""

    entity_description: GatewayIndicatorDescription

    @property
    def is_on(self) -> bool | None:
        """Return the reported state."""
        return self.entity_description.value_fn(self.snapshot)

    @property
    def available(self) -> bool:
        """Return whether the ConnectBox reports the state."""
        return super().available and self.is_on is not None
