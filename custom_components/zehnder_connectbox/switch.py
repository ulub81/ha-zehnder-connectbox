"""Switches of the system and the boost of its rooms."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import GatewaySnapshot, RunMode, TemperatureMode
from .api.profiles import supports_boost
from .coordinator import ConnectBoxConfigEntry
from .entity import (
    EntityRequest,
    GatewayEntity,
    UnitEntity,
    async_add_when_reported,
    supported_units,
)
from .helpers import utc_text

PARALLEL_UPDATES = 0

CENTRAL_VENTILATION = SwitchEntityDescription(
    key="ventilation_power", translation_key="central_ventilation"
)
PRESENCE = SwitchEntityDescription(key="presence")
SUMMER_VENTILATION = SwitchEntityDescription(key="summer_ventilation")
SUMMER_FUNCTION = SwitchEntityDescription(
    key="summer_ventilation_enabled", entity_category=EntityCategory.CONFIG
)
ABSENCE_PLANNER = SwitchEntityDescription(
    key="absence_planner", entity_category=EntityCategory.CONFIG
)
REMOTE_ACCESS = SwitchEntityDescription(
    key="remote_access_switch",
    translation_key="remote_access",
    entity_category=EntityCategory.CONFIG,
)
BOOST = SwitchEntityDescription(key="boost")

# Run-state field 3 from the app's enumeration.
SITUATION_SOURCES = {
    1: "schedule",
    2: "user",
    3: "no_schedule",
    4: "presence_home",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the switches the ConnectBox and its units support."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        yield CentralVentilationSwitch, CENTRAL_VENTILATION
        yield PresenceSwitch, PRESENCE
        if snapshot.summer_ventilation_settings is not None:
            yield SummerVentilationSwitch, SUMMER_VENTILATION
            yield SummerFunctionSwitch, SUMMER_FUNCTION
        if snapshot.run_state.standby_mode is not None:
            yield AbsencePlannerSwitch, ABSENCE_PLANNER
        if snapshot.remote_access is not None:
            yield RemoteAccessSwitch, REMOTE_ACCESS
        for unit in supported_units(snapshot):
            if supports_boost(unit.room, unit.device):
                yield BoostSwitch, BOOST, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)


class CentralVentilationSwitch(GatewayEntity, SwitchEntity):
    """The whole system: off puts all units into standby."""

    @property
    def is_on(self) -> bool:
        """Return whether the system is outside standby."""
        return self.snapshot.run_state.run_mode != RunMode.OFF

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Restore the last operating mode."""
        await self.coordinator.async_set_power(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Put all units into standby."""
        await self.coordinator.async_set_power(False)


class PresenceSwitch(GatewayEntity, SwitchEntity):
    """At home or away while the schedule runs, like the house in the app.

    On is at home: the schedule's situations apply. Off is away until the
    switch is turned on again or the schedule switches; the operating mode
    stays automatic, unlike selecting a situation, which switches to manual.
    """

    @property
    def is_on(self) -> bool:
        """Return whether the system is at home."""
        return self.snapshot.run_state.temperature_mode != TemperatureMode.AWAY

    @property
    def available(self) -> bool:
        """Return whether the schedule runs, as in the app."""
        if not super().available:
            return False
        run_state = self.snapshot.run_state
        return (
            run_state.run_mode == RunMode.AUTOMATIC
            and run_state.temperature_mode
            in (TemperatureMode.AWAKE, TemperatureMode.ASLEEP, TemperatureMode.AWAY)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return why the current situation applies."""
        source = self.snapshot.run_state.situation_source
        return {"source": SITUATION_SOURCES.get(source, source) if source else None}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Return to at home."""
        await self._async_set_presence(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch to away while the schedule keeps running."""
        await self._async_set_presence(False)

    async def _async_set_presence(self, home: bool) -> None:
        await self.coordinator.async_execute(self.coordinator.client.set_presence(home))


class SummerVentilationSwitch(GatewayEntity, SwitchEntity):
    """The summer ventilation interval, which runs for the set duration."""

    @property
    def is_on(self) -> bool | None:
        """Return the reported flag, so a running interval can be stopped."""
        return self.snapshot.run_state.summer_ventilation

    @property
    def available(self) -> bool:
        """Return whether an interval can be started, or stopped if one runs."""
        if not super().available or self.is_on is None:
            return False
        run_state = self.snapshot.run_state
        settings = self.snapshot.summer_ventilation_settings
        if (
            settings is None
            or run_state.run_mode not in (RunMode.AUTOMATIC, RunMode.MANUAL)
            or run_state.temperature_mode
            not in (TemperatureMode.AWAKE, TemperatureMode.ASLEEP, TemperatureMode.AWAY)
        ):
            return False
        return self.is_on or (settings.enabled and settings.duration_valid)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the set duration and the end of the interval."""
        settings = self.snapshot.summer_ventilation_settings
        return {
            "duration_hours": settings.duration_hours if settings else None,
            "ends_at": utc_text(self.snapshot.run_state.summer_ventilation_end),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start an interval."""
        await self._async_set_running(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the running interval."""
        await self._async_set_running(False)

    async def _async_set_running(self, running: bool) -> None:
        await self.coordinator.async_execute(
            self.coordinator.client.set_summer_ventilation(running)
        )


class SummerFunctionSwitch(GatewayEntity, SwitchEntity):
    """Whether summer ventilation is allowed at all."""

    @property
    def is_on(self) -> bool | None:
        """Return the reported setting."""
        settings = self.snapshot.summer_ventilation_settings
        return settings.enabled if settings is not None else None

    @property
    def available(self) -> bool:
        """Return whether the setting can be changed, as between intervals."""
        return (
            super().available
            and self.is_on is not None
            and self.snapshot.run_state.summer_ventilation is False
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Allow summer ventilation."""
        await self._async_set_allowed(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Forbid summer ventilation and keep its duration."""
        await self._async_set_allowed(False)

    async def _async_set_allowed(self, allowed: bool) -> None:
        await self.coordinator.async_execute(
            self.coordinator.client.set_summer_configuration(enabled=allowed)
        )


class AbsencePlannerSwitch(GatewayEntity, SwitchEntity):
    """The app's absence planner (Abwesenheitsplaner).

    Switched on, the gateway puts the system into frost protection for the
    period set with the absence start and end; without one, the period starts
    now and lasts one day, as in the app.
    """

    @property
    def is_on(self) -> bool | None:
        """Return whether the planner is saved for a period."""
        return self.snapshot.run_state.absence_planned

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the period and whether it is running now."""
        start, end = self.coordinator.absence_period()
        return {
            "starts_at": utc_text(start),
            "ends_at": utc_text(end),
            "active": self.snapshot.run_state.standby,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Save the planner for the chosen period."""
        await self.coordinator.async_set_absence(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the planner off."""
        await self.coordinator.async_set_absence(False)


class RemoteAccessSwitch(GatewayEntity, SwitchEntity):
    """The app's access over the internet (Zugriff über Internet).

    Switched off, the official app only reaches the ConnectBox in the local
    network. This integration always connects locally.
    """

    @property
    def is_on(self) -> bool | None:
        """Return whether access over the internet is enabled."""
        return self.snapshot.remote_access

    @property
    def available(self) -> bool:
        """Return whether the setting is reported."""
        return super().available and self.is_on is not None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable access over the internet."""
        await self.coordinator.async_execute(
            self.coordinator.client.set_remote_access(True)
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable access over the internet."""
        await self.coordinator.async_execute(
            self.coordinator.client.set_remote_access(False)
        )


class BoostSwitch(UnitEntity, SwitchEntity):
    """The boost of the unit's room, like the app's Boost button.

    The state follows the end of the boost the gateway reports, so a boost
    started in the app or ended by its timer shows as well.
    """

    @property
    def is_on(self) -> bool | None:
        """Return whether a boost is running."""
        unit = self.unit
        return unit.room.boost_active(time.time()) if unit is not None else None

    @property
    def available(self) -> bool:
        """Return whether the room offers the boost."""
        unit = self.unit
        return (
            super().available
            and unit is not None
            and supports_boost(unit.room, unit.device)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the room's duration and the end of a running boost."""
        unit = self.unit
        if unit is None:
            return None
        return {
            "duration_minutes": unit.room.boost_duration,
            "ends_at": utc_text(unit.room.boost_until) if self.is_on else None,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start a boost for the room's duration."""
        await self._async_set_boost(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """End the running boost early."""
        await self._async_set_boost(False)

    async def _async_set_boost(self, active: bool) -> None:
        unit = self.unit
        if unit is not None:
            await self.coordinator.async_execute(
                self.coordinator.client.set_boost(unit.room.room_id, active)
            )
