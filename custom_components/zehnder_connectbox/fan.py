"""Level control of the ventilation units."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from homeassistant.components.fan import (
    FanEntity,
    FanEntityDescription,
    FanEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.const import SENSOR_MODE_LEVEL, VENTILATION_LEVELS
from .api.models import GatewaySnapshot, RunMode, RunState
from .api.profiles import running_level, supports_sensor_mode
from .coordinator import ConnectBoxConfigEntry
from .entity import EntityRequest, UnitEntity, async_add_when_reported, supported_units

PARALLEL_UPDATES = 0

VENTILATION = FanEntityDescription(key="ventilation")
# The names are translation keys, so the frontend shows them in the user's
# language.
PRESET_LEVELS = {
    "level_1": 1,
    "level_2": 2,
    "level_3": 3,
    "level_4": 4,
    "auto": SENSOR_MODE_LEVEL,
}
LEVEL_PRESETS = {level: name for name, level in PRESET_LEVELS.items()}
HIGHEST_LEVEL = VENTILATION_LEVELS[-1]
DEFAULT_LEVEL = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a fan for each unit."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        for unit in supported_units(snapshot):
            yield VentilationFan, VENTILATION, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


class VentilationFan(UnitEntity, FanEntity):
    """Level of a unit's room for the active situation."""

    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )
    _attr_speed_count = HIGHEST_LEVEL

    @property
    def _run_state(self) -> RunState:
        return self.coordinator.data.run_state

    @property
    def _level(self) -> int | None:
        """Return the room's current level, including changes on the unit."""
        unit = self.unit
        if unit is None:
            return None
        return unit.room.current_level(self._run_state.temperature_mode)

    @property
    def is_on(self) -> bool | None:
        """Return whether the unit is ventilating."""
        if self._run_state.run_mode == RunMode.OFF:
            return False
        level = self._level
        if level not in (*VENTILATION_LEVELS, SENSOR_MODE_LEVEL):
            return None
        return level != 0

    @property
    def percentage(self) -> int | None:
        """Return the level as a share of the highest one.

        In sensor-controlled operation, this is the level closest to the
        measured fan speeds, if the unit reports them.
        """
        level, unit = self._level, self.unit
        if level == SENSOR_MODE_LEVEL and unit is not None:
            level = running_level(unit.device)
        if level is None or level not in VENTILATION_LEVELS:
            return None
        return level * 100 // HIGHEST_LEVEL

    @property
    def preset_modes(self) -> list[str]:
        """Return the levels, and sensor operation with a sensor board."""
        unit = self.unit
        sensor_mode = unit is not None and supports_sensor_mode(unit.room, unit.device)
        return [
            name
            for name, level in PRESET_LEVELS.items()
            if sensor_mode or level != SENSOR_MODE_LEVEL
        ]

    @property
    def preset_mode(self) -> str | None:
        """Return the current level or sensor-controlled operation."""
        return LEVEL_PRESETS.get(self._level or 0)

    async def async_set_percentage(self, percentage: int) -> None:
        """Set the nearest level, or switch off for zero percent."""
        if percentage == 0:
            await self.async_turn_off()
            return
        await self._async_set_level(
            max(1, min(HIGHEST_LEVEL, round(percentage * HIGHEST_LEVEL / 100)))
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set a level or sensor-controlled operation."""
        await self._async_set_level(PRESET_LEVELS[preset_mode])

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Leave standby; without a speed, the level stays as it is.

        A unit whose own level is standby returns to its last one. Another
        situation may apply after the standby of the system, and the units need
        a moment to report its level, so then the configured one counts.
        """
        if preset_mode is not None:
            await self.async_set_preset_mode(preset_mode)
            return
        if percentage is not None:
            await self.async_set_percentage(percentage)
            return
        standby = self._run_state.run_mode == RunMode.OFF
        await self.coordinator.async_wake()
        unit = self.unit
        if unit is None:
            return
        configured = unit.room.level_for_mode(self._run_state.temperature_mode)
        if not (configured if standby else self._level):
            await self._async_set_level(
                configured or self.coordinator.last_level(unit.room) or DEFAULT_LEVEL
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Set the unit's own standby, or that of the system if it has none."""
        unit = self.unit
        if unit is None or self._run_state.run_mode == RunMode.OFF:
            return
        if unit.device.level_zero_supported:
            await self.coordinator.async_execute(
                self.coordinator.client.set_level(unit.room.room_id, 0)
            )
        else:
            await self.coordinator.async_set_power(False)

    async def _async_set_level(self, level: int) -> None:
        """Leave standby if needed and set the level of the room."""
        unit = self.unit
        if unit is None:
            return
        await self.coordinator.async_wake()
        await self.coordinator.async_execute(
            self.coordinator.client.set_level(unit.room.room_id, level)
        )
