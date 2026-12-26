"""Operating mode, situation, schedules and settings to choose from."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.const import SENSOR_MODE_LEVEL
from .api.models import GatewaySnapshot, RunMode, Schedules, TemperatureMode
from .api.profiles import (
    SUMMER_VENTILATION_ROLE_VALUES,
    summer_ventilation_role,
    supports_sensor_mode,
)
from .api.status import SITUATIONS, situation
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

RUN_MODES = {
    "automatic": RunMode.AUTOMATIC,
    "manual": RunMode.MANUAL,
    "antifreeze": RunMode.ANTIFREEZE,
    "off": RunMode.OFF,
}
# Only the situations of the app's manual mode can be selected; the others are
# shown while a schedule or mode applies them.
SELECTABLE_SITUATIONS = {
    SITUATIONS[mode]: mode for mode in (TemperatureMode.AWAKE, TemperatureMode.AWAY)
}
LEVELS = {
    "standby": 0,
    "level_1": 1,
    "level_2": 2,
    "level_3": 3,
    "level_4": 4,
    "auto": SENSOR_MODE_LEVEL,
}
LEVEL_NAMES = {level: name for name, level in LEVELS.items()}
# Languages of the app's enumeration. The app's system name and language page
# offers the first four; the others are shown when the gateway reports them.
LANGUAGES = {
    "german": 2,
    "english": 1,
    "french": 3,
    "dutch": 4,
    "spanish": 5,
    "portuguese": 6,
    "italian": 7,
}
LANGUAGE_NAMES = {value: name for name, value in LANGUAGES.items()}
SELECTABLE_LANGUAGES = ("german", "english", "french", "dutch")
# Room types of the app's enumeration, as on its room page. Type 1 (device
# pool) is not a room.
ROOM_TYPES = {
    "living_room": 2,
    "kitchen": 3,
    "bathroom": 4,
    "toilet": 5,
    "bedroom": 6,
    "dining_room": 7,
    "office": 8,
    "other": 9,
}
ROOM_TYPE_NAMES = {value: name for name, value in ROOM_TYPES.items()}

OPERATING_MODE = SelectEntityDescription(key="operating_mode", options=list(RUN_MODES))
SITUATION = SelectEntityDescription(key="situation")
ACTIVE_WEEK_PLAN = SelectEntityDescription(key="active_week_plan")
SYSTEM_LANGUAGE = SelectEntityDescription(
    key="system_language", entity_category=EntityCategory.CONFIG
)
SUMMER_ROLE = SelectEntityDescription(
    key="summer_ventilation_role",
    entity_category=EntityCategory.CONFIG,
    options=list(SUMMER_VENTILATION_ROLE_VALUES),
)
ROOM_TYPE = SelectEntityDescription(
    key="room_type", entity_category=EntityCategory.CONFIG, options=list(ROOM_TYPES)
)


@dataclass(frozen=True, kw_only=True)
class SituationLevelDescription(SelectEntityDescription):
    """Describe the level of one situation."""

    mode: TemperatureMode


SITUATION_LEVELS = tuple(
    SituationLevelDescription(
        key=f"situation_level_{SITUATIONS[mode]}",
        entity_category=EntityCategory.CONFIG,
        mode=mode,
    )
    for mode in (
        TemperatureMode.AWAKE,
        TemperatureMode.ASLEEP,
        TemperatureMode.AWAY,
        TemperatureMode.ANTIFREEZE,
    )
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the selects once their current value is reported."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        yield OperatingModeSelect, OPERATING_MODE
        yield SituationSelect, SITUATION
        if snapshot.schedules is not None:
            yield ActiveWeekPlanSelect, ACTIVE_WEEK_PLAN
        if snapshot.site is not None and snapshot.site.language is not None:
            yield SystemLanguageSelect, SYSTEM_LANGUAGE
        for unit in supported_units(snapshot):
            device_id = unit.device.device_id
            if unit.room.room_type is not None:
                yield RoomTypeSelect, ROOM_TYPE, device_id
            if summer_ventilation_role(unit.device) is not None:
                yield SummerRoleSelect, SUMMER_ROLE, device_id
            for description in SITUATION_LEVELS:
                if unit.room.configured_level(description.mode) is not None:
                    yield SituationLevelSelect, description, device_id

    async_add_when_reported(entry, async_add_entities, reported)


def _with_current(options: list[str], current: str | None) -> list[str]:
    """Add the current option when it is shown but cannot be selected."""
    if current is not None and current not in options:
        return [*options, current]
    return options


class OperatingModeSelect(GatewayEntity, SelectEntity):
    """Operating mode of the whole system."""

    @property
    def current_option(self) -> str | None:
        """Return the current operating mode."""
        run_mode = self.snapshot.run_state.run_mode
        return next(
            (name for name, mode in RUN_MODES.items() if mode == run_mode), None
        )

    async def async_select_option(self, option: str) -> None:
        """Set an operating mode."""
        await self.coordinator.async_execute(
            self.coordinator.client.set_run_mode(RUN_MODES[option])
        )


class SituationSelect(GatewayEntity, SelectEntity):
    """The active situation; selecting one switches to the manual mode."""

    @property
    def options(self) -> list[str]:
        """Return the manual mode's situations and the active one."""
        return _with_current(list(SELECTABLE_SITUATIONS), self.current_option)

    @property
    def current_option(self) -> str | None:
        """Return the active situation."""
        return situation(self.snapshot.run_state)

    async def async_select_option(self, option: str) -> None:
        """Switch to the manual mode with a situation."""
        if (
            option == self.current_option
            and self.snapshot.run_state.run_mode == RunMode.MANUAL
        ):
            return
        if option not in SELECTABLE_SITUATIONS:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="situation_not_selectable"
            )
        await self.coordinator.async_execute(
            self.coordinator.client.set_situation(SELECTABLE_SITUATIONS[option])
        )


class SituationLevelSelect(UnitEntity, SelectEntity):
    """Level of the unit's room for one situation."""

    entity_description: SituationLevelDescription

    @property
    def options(self) -> list[str]:
        """Return the levels; standby and Auto only where they are supported."""
        unit = self.unit
        unavailable = set()
        if unit is None or not unit.device.level_zero_supported:
            unavailable.add("standby")
        if unit is None or not supports_sensor_mode(unit.room, unit.device):
            unavailable.add("auto")
        return _with_current(
            [name for name in LEVELS if name not in unavailable], self.current_option
        )

    @property
    def current_option(self) -> str | None:
        """Return the level that is set for the situation."""
        unit = self.unit
        if unit is None:
            return None
        level = unit.room.configured_level(self.entity_description.mode)
        return LEVEL_NAMES.get(level) if level is not None else None

    async def async_select_option(self, option: str) -> None:
        """Write the level of the situation."""
        unit = self.unit
        if unit is not None:
            await self.coordinator.async_execute(
                self.coordinator.client.set_level(
                    unit.room.room_id, LEVELS[option], int(self.entity_description.mode)
                )
            )


class SummerRoleSelect(UnitEntity, SelectEntity):
    """Role of the unit in the summer ventilation, as set in the app.

    The app offers supply and exhaust (the unit takes no part), supply, or
    exhaust on the unit's settings page. The role cannot be changed while a
    summer ventilation interval runs.
    """

    @property
    def current_option(self) -> str | None:
        """Return the role the unit reported."""
        unit = self.unit
        return summer_ventilation_role(unit.device) if unit is not None else None

    @property
    def available(self) -> bool:
        """Return whether the unit reports its role."""
        return super().available and self.current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Write the role."""
        if option != self.current_option:
            await self.coordinator.async_execute(
                self.coordinator.client.set_summer_ventilation_role(
                    self.device_id, SUMMER_VENTILATION_ROLE_VALUES[option]
                )
            )


def week_plan_options(schedules: Schedules) -> dict[str, int]:
    """Name each weekly schedule as in the app; add the ID where needed.

    A schedule without a name, or with a name another one shares, is shown
    with its ID so every option stays unique.
    """
    names = [plan.name for plan in schedules.week_plans]
    options: dict[str, int] = {}
    for plan in schedules.week_plans:
        if plan.name and names.count(plan.name) == 1:
            options[plan.name] = plan.plan_id
        else:
            options[f"{plan.name or ''} ({plan.plan_id})".strip()] = plan.plan_id
    return options


class ActiveWeekPlanSelect(GatewayEntity, SelectEntity):
    """The active weekly schedule, as on the app's plan page."""

    def _plans(self) -> dict[str, int]:
        schedules = self.snapshot.schedules
        return week_plan_options(schedules) if schedules is not None else {}

    @property
    def options(self) -> list[str]:
        """Return the weekly schedules stored on the ConnectBox."""
        return list(self._plans())

    @property
    def current_option(self) -> str | None:
        """Return the active weekly schedule."""
        active = self.snapshot.run_state.week_plan
        return next(
            (name for name, plan_id in self._plans().items() if plan_id == active), None
        )

    @property
    def available(self) -> bool:
        """Return whether the schedules are known."""
        return super().available and bool(self._plans())

    async def async_select_option(self, option: str) -> None:
        """Activate a weekly schedule."""
        if option != self.current_option:
            await self.coordinator.async_execute(
                self.coordinator.client.set_active_week_plan(self._plans()[option])
            )


class SystemLanguageSelect(GatewayEntity, SelectEntity):
    """System language, as on the app's system name and language page."""

    @property
    def options(self) -> list[str]:
        """Return the app's languages and the reported one."""
        return _with_current(list(SELECTABLE_LANGUAGES), self.current_option)

    @property
    def current_option(self) -> str | None:
        """Return the reported language."""
        site = self.snapshot.site
        return LANGUAGE_NAMES.get(site.language or 0) if site is not None else None

    @property
    def available(self) -> bool:
        """Return whether a known language is reported."""
        return super().available and self.current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Write the language."""
        if option == self.current_option:
            return
        if option not in SELECTABLE_LANGUAGES:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="language_not_selectable"
            )
        await self.coordinator.async_execute(
            self.coordinator.client.set_site_info(language=LANGUAGES[option])
        )


class RoomTypeSelect(UnitEntity, SelectEntity):
    """Type of the unit's room, as on the app's room page."""

    @property
    def current_option(self) -> str | None:
        """Return the reported room type."""
        unit = self.unit
        return (
            ROOM_TYPE_NAMES.get(unit.room.room_type or 0) if unit is not None else None
        )

    @property
    def available(self) -> bool:
        """Return whether a known type is reported."""
        return super().available and self.current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Write the room type."""
        unit = self.unit
        if unit is not None and option != self.current_option:
            await self.coordinator.async_execute(
                self.coordinator.client.set_room_settings(
                    unit.room.room_id, room_type=ROOM_TYPES[option]
                )
            )
