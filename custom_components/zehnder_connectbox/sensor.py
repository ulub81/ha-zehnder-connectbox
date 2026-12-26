"""Sensors of the ConnectBox and its ventilation units."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .api.const import VENTILATION_LEVELS
from .api.models import (
    ActionLogEntry,
    DayPlan,
    GatewaySnapshot,
    Schedules,
    Unit,
    UpdateProgress,
)
from .api.profiles import (
    AUTOMATIC_SENSOR_STATES,
    BATH_FUNCTION_STATES,
    EXHAUST_FAN_SPEED,
    FILTER_REMAINING,
    SUMMER_VENTILATION_ROLES,
    SUPPLY_FAN_SPEED,
    automatic_sensors,
    bath_function,
    co2,
    error_codes,
    error_log,
    extract_air_temperature,
    filter_maximum,
    filter_runtime,
    format_version,
    humidity,
    incoming_air_temperature,
    reports_error_log,
    summer_ventilation_role,
    supply_only_operation,
)
from .api.reader import is_duty_cycle
from .api.status import FAN_STATUS_OPTIONS, fan_status, situation, situation_name
from .const import CONF_APP_ID
from .coordinator import ConnectBoxConfigEntry
from .entity import (
    EntityRequest,
    GatewayEntity,
    UnitEntity,
    async_add_when_reported,
    supported_units,
)
from .helpers import utc_datetime, utc_text

try:
    from homeassistant.const import UnitOfRatio

    PARTS_PER_MILLION: str = UnitOfRatio.PARTS_PER_MILLION
except ImportError:  # older Home Assistant without UnitOfRatio
    from homeassistant.const import (  # type: ignore[no-redef]
        CONCENTRATION_PARTS_PER_MILLION as PARTS_PER_MILLION,
    )

PARALLEL_UPDATES = 0

type Attributes = dict[str, Any]


# --- sensors of a unit ------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class UnitSensorDescription(SensorEntityDescription):
    """Describe a value of a unit or its room."""

    value_fn: Callable[[Unit], StateType | datetime]
    exists_fn: Callable[[Unit], bool] = lambda _unit: True
    """Whether the unit has the value; it is added once this is true."""
    may_be_unknown: bool = False
    """Whether a missing value has a meaning, such as no running boost."""
    attributes_fn: Callable[[Unit], Attributes] | None = None


def _boost_until(unit: Unit) -> datetime | None:
    """Return the end of the room's boost while one is running."""
    if not unit.room.boost_active(time.time()):
        return None
    return utc_datetime(unit.room.boost_until)


def _temporary_until(unit: Unit) -> datetime | None:
    """Return the end of a temporary change of the room, if one is active."""
    return utc_datetime(unit.room.temporary_until)


UNIT_SENSORS = (
    UnitSensorDescription(
        key="extract_air_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda unit: extract_air_temperature(unit.device),
        exists_fn=lambda unit: extract_air_temperature(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="incoming_air_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda unit: incoming_air_temperature(unit.device),
    ),
    UnitSensorDescription(
        key="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: humidity(unit.device),
        exists_fn=lambda unit: humidity(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="co2",
        device_class=SensorDeviceClass.CO2,
        native_unit_of_measurement=PARTS_PER_MILLION,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: co2(unit.device),
        exists_fn=lambda unit: co2(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="temporary_until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_temporary_until,
        may_be_unknown=True,
    ),
    UnitSensorDescription(
        key="boost_until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_boost_until,
        may_be_unknown=True,
    ),
    UnitSensorDescription(
        key="exhaust_fan_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: EXHAUST_FAN_SPEED.value(unit.device),
    ),
    UnitSensorDescription(
        key="supply_fan_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: SUPPLY_FAN_SPEED.value(unit.device),
    ),
    UnitSensorDescription(
        key="filter_runtime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: filter_runtime(unit.device),
    ),
    UnitSensorDescription(
        key="filter_remaining",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda unit: FILTER_REMAINING.value(unit.device),
    ),
    UnitSensorDescription(
        key="filter_maximum",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: filter_maximum(unit.device),
    ),
    # The role can be changed with the select of the same name.
    UnitSensorDescription(
        key="summer_ventilation_role",
        device_class=SensorDeviceClass.ENUM,
        options=list(SUMMER_VENTILATION_ROLES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda unit: summer_ventilation_role(unit.device),
        exists_fn=lambda unit: summer_ventilation_role(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="bath_function",
        device_class=SensorDeviceClass.ENUM,
        options=list(BATH_FUNCTION_STATES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: bath_function(unit.device),
        exists_fn=lambda unit: bath_function(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="automatic_sensors",
        device_class=SensorDeviceClass.ENUM,
        options=list(AUTOMATIC_SENSOR_STATES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: automatic_sensors(unit.device),
        exists_fn=lambda unit: automatic_sensors(unit.device) is not None,
    ),
    UnitSensorDescription(
        key="error_log",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: (
            len(error_log(unit.device)) if reports_error_log(unit.device) else None
        ),
        exists_fn=lambda unit: reports_error_log(unit.device),
        attributes_fn=lambda unit: {"entries": error_log(unit.device)},
    ),
    UnitSensorDescription(
        key="signal_strength",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda unit: unit.device.signal_strength,
    ),
)
FAN_STATUS = SensorEntityDescription(
    key="fan_status",
    device_class=SensorDeviceClass.ENUM,
    options=FAN_STATUS_OPTIONS,
)


class UnitSensor(UnitEntity, SensorEntity):
    """One value of a unit."""

    entity_description: UnitSensorDescription

    @property
    def native_value(self) -> StateType | datetime:
        """Return the value the unit reported."""
        unit = self.unit
        return self.entity_description.value_fn(unit) if unit is not None else None

    @property
    def available(self) -> bool:
        """Return whether the unit reports the value."""
        return super().available and (
            self.entity_description.may_be_unknown or self.native_value is not None
        )

    @property
    def extra_state_attributes(self) -> Attributes | None:
        """Return the details, if the value has any."""
        unit = self.unit
        if unit is None or self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(unit)


class FanStatusSensor(UnitEntity, SensorEntity):
    """What the unit is doing right now, with the details as attributes.

    One entity for dashboards: global standby, boost, summer ventilation,
    standby, level 1 to 4 or sensor-controlled operation, plus the fan speeds,
    the active situation, end times and active fault codes.
    """

    # The speeds have sensors of their own, which are recorded.
    _unrecorded_attributes = frozenset({"supply_fan_speed", "exhaust_fan_speed"})

    @property
    def native_value(self) -> str | None:
        """Return the combined operating status."""
        unit = self.unit
        if unit is None:
            return None
        return fan_status(
            self.coordinator.data.run_state, unit.room, unit.device, time.time()
        )

    @property
    def available(self) -> bool:
        """Return whether the status can be determined."""
        return super().available and self.native_value is not None

    @property
    def extra_state_attributes(self) -> Attributes | None:
        """Return the values a status card needs in one place."""
        unit = self.unit
        if unit is None:
            return None
        run_state = self.coordinator.data.run_state
        level = unit.room.current_level(run_state.temperature_mode)
        codes = error_codes(unit.device)
        return {
            "level": level if level in VENTILATION_LEVELS else None,
            "situation": situation(run_state),
            "supply_fan_speed": SUPPLY_FAN_SPEED.value(unit.device),
            "exhaust_fan_speed": EXHAUST_FAN_SPEED.value(unit.device),
            "supply_only": supply_only_operation(unit.device),
            "temporary_until": _temporary_until(unit),
            "boost_until": _boost_until(unit),
            "fault": bool(codes),
            "error_codes": codes,
        }


# --- sensors of the ConnectBox ----------------------------------------------


@dataclass(frozen=True, kw_only=True)
class GatewaySensorDescription(SensorEntityDescription):
    """Describe a value of the ConnectBox itself."""

    value_fn: Callable[[GatewaySnapshot], StateType]
    exists_fn: Callable[[GatewaySnapshot], bool] | None = None
    """Whether the value is offered; by default once it is reported."""
    may_be_unknown: bool = False
    attributes_fn: Callable[[GatewaySnapshot], Attributes | None] | None = None

    def exists(self, snapshot: GatewaySnapshot) -> bool:
        """Return whether the ConnectBox offers the value."""
        if self.exists_fn is not None:
            return self.exists_fn(snapshot)
        return self.value_fn(snapshot) is not None


SCHEDULED_FUNCTIONS = {2: "boost", 5: "summer_ventilation"}


def _clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _plan_name(plan: DayPlan | None) -> str | None:
    return (plan.name or str(plan.plan_id)) if plan is not None else None


def _plan_slots(plan: DayPlan) -> list[Attributes]:
    """Return the plan's switching times with their situation."""
    return [
        {"start": _clock(minute), "situation": situation_name(mode)}
        for minute, mode in plan.slots
    ]


def _plan_functions(plan: DayPlan, snapshot: GatewaySnapshot) -> list[Attributes]:
    """Return the plan's timed functions with the room they apply to."""
    rooms = {room.room_id: room.name for room in snapshot.rooms}
    return [
        {
            "start": _clock(item.start_minute),
            "function": SCHEDULED_FUNCTIONS.get(item.function, item.function),
            "duration_minutes": item.duration_minutes,
            "room": rooms.get(item.room_id) if item.room_id else None,
        }
        for item in plan.functions
    ]


def _day_plan_attributes(snapshot: GatewaySnapshot) -> Attributes | None:
    """Return today's switching times and the plan numbers."""
    plan = snapshot.run_state.day_plan
    if plan is None:
        return None
    attributes: Attributes = {
        "day_plan": plan.plan_id,
        "week_plan": snapshot.run_state.week_plan,
        "slots": _plan_slots(plan),
    }
    # The run state leaves out the plan's timed functions.
    listed = snapshot.schedules.day_plan(plan.plan_id) if snapshot.schedules else None
    if listed is not None:
        attributes["functions"] = _plan_functions(listed, snapshot)
    return attributes


def _week_plan(snapshot: GatewaySnapshot) -> str | None:
    """Return the name of the active weekly schedule."""
    if snapshot.schedules is None:
        return None
    plan = snapshot.schedules.week_plan(snapshot.run_state.week_plan)
    return (plan.name or str(plan.plan_id)) if plan is not None else None


def _day_names(schedules: Schedules, days: tuple[int, ...]) -> list[str | None]:
    return [_plan_name(schedules.day_plan(plan_id)) for plan_id in days]


def _week_plan_attributes(snapshot: GatewaySnapshot) -> Attributes | None:
    """Return the active plan's days and all stored schedules."""
    schedules = snapshot.schedules
    if schedules is None:
        return None
    active = schedules.week_plan(snapshot.run_state.week_plan)
    return {
        "week_plan": snapshot.run_state.week_plan,
        "days": _day_names(schedules, active.days) if active is not None else None,
        "week_plans": [
            {
                "id": plan.plan_id,
                "name": plan.name,
                "days": _day_names(schedules, plan.days),
            }
            for plan in schedules.week_plans
        ],
        "day_plans": [
            {
                "id": plan.plan_id,
                "name": plan.name,
                "slots": _plan_slots(plan),
                "functions": _plan_functions(plan, snapshot),
            }
            for plan in schedules.day_plans
        ],
    }


HISTORY_STATE_MAX_LENGTH = 255
# The gateway logs three numbers, such as "53 24h:53 MAX:55".
DUTY_CYCLE_PATTERN = re.compile(r"^\s*(\d+)\s+24h:\s*(\d+)\s+MAX:\s*(\d+)\s*$")


def _changes(snapshot: GatewaySnapshot) -> list[ActionLogEntry]:
    """Return the logged changes, the latest first."""
    return [entry for entry in snapshot.action_log or () if not is_duty_cycle(entry)]


def _latest_change(snapshot: GatewaySnapshot) -> str | None:
    """Return the latest change with its details."""
    entry = next(iter(_changes(snapshot)), None)
    if entry is None or not entry.message:
        return None
    text = entry.message
    if entry.params:
        text = f"{text}: {', '.join(entry.params)}"
    return text[:HISTORY_STATE_MAX_LENGTH]


def _history_attributes(snapshot: GatewaySnapshot) -> Attributes:
    """Return who made the latest change, when, and all entries."""
    changes = _changes(snapshot)
    latest = changes[0] if changes else None
    return {
        "by": latest.nickname if latest else None,
        "time": utc_text(latest.timestamp) if latest else None,
        "entries": [
            {
                "time": utc_text(entry.timestamp),
                "by": entry.nickname,
                "event": entry.message,
                "details": list(entry.params),
            }
            for entry in changes
        ],
    }


def _duty_cycle(snapshot: GatewaySnapshot) -> tuple[int, int, int] | None:
    """Return the current, the 24-hour and the highest radio duty cycle."""
    for entry in snapshot.action_log or ():
        if is_duty_cycle(entry) and (
            match := DUTY_CYCLE_PATTERN.match(entry.message or "")
        ):
            current, day, maximum = match.groups()
            return int(current), int(day), int(maximum)
    return None


def _duty_cycle_attributes(snapshot: GatewaySnapshot) -> Attributes | None:
    values = _duty_cycle(snapshot)
    if values is None:
        return None
    return {"last_24_hours": values[1], "maximum": values[2]}


# Countries of the app's enumeration, as on its system name and language page.
COUNTRIES = {
    1: "united_kingdom",
    2: "germany",
    3: "france",
    4: "netherlands",
    5: "spain",
    6: "portugal",
    7: "italy",
    8: "switzerland",
    9: "austria",
    10: "belgium",
}
# How the ConnectBox is connected, from the app's enumeration.
NETWORK_MODES = {0: "lan", 1: "wifi_access_point", 2: "wifi"}
UPDATE_STATES = ["up_to_date", "updating", "queued"]


def _update_state(progress: UpdateProgress | None) -> str | None:
    """Summarise the firmware update of the units, as on the app's page."""
    if progress is None:
        return None
    if progress.updating_device_id:
        return "updating"
    return "queued" if progress.queued_device_ids else "up_to_date"


def _update_attributes(snapshot: GatewaySnapshot) -> Attributes | None:
    progress = snapshot.update_progress
    if progress is None:
        return None
    rooms = {unit.device.device_id: unit.room.name for unit in snapshot.units}

    def names(device_ids: tuple[int, ...]) -> list[str]:
        return [rooms.get(device_id, str(device_id)) for device_id in device_ids]

    updating = (
        names((progress.updating_device_id,))[0]
        if progress.updating_device_id
        else None
    )
    return {
        "updating": updating,
        "progress": progress.progress if updating else None,
        "remaining_minutes": progress.remaining_minutes if updating else None,
        "up_to_date": names(progress.up_to_date_device_ids),
        "queued": names(progress.queued_device_ids),
    }


GATEWAY_SENSORS = (
    # Today's daily schedule of the active weekly schedule. The state is its
    # name as set in the app.
    GatewaySensorDescription(
        key="day_plan",
        value_fn=lambda snapshot: _plan_name(snapshot.run_state.day_plan),
        attributes_fn=_day_plan_attributes,
    ),
    GatewaySensorDescription(
        key="week_plan",
        value_fn=_week_plan,
        attributes_fn=_week_plan_attributes,
    ),
    # The app's history (Verlauf), such as "CHANGED_DAYPLAN: Test". The radio
    # traffic, which is logged there as well, has a sensor of its own.
    GatewaySensorDescription(
        key="history",
        value_fn=_latest_change,
        exists_fn=lambda snapshot: snapshot.action_log is not None,
        may_be_unknown=True,
        attributes_fn=_history_attributes,
    ),
    GatewaySensorDescription(
        key="radio_duty_cycle",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda snapshot: (values := _duty_cycle(snapshot)) and values[0],
        exists_fn=lambda snapshot: snapshot.action_log is not None,
        attributes_fn=_duty_cycle_attributes,
    ),
    GatewaySensorDescription(
        key="country",
        device_class=SensorDeviceClass.ENUM,
        options=list(COUNTRIES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda snapshot: (
            COUNTRIES.get(snapshot.site.location or 0) if snapshot.site else None
        ),
        attributes_fn=lambda snapshot: (
            {"time_zone": snapshot.site.timezone_name} if snapshot.site else None
        ),
    ),
    GatewaySensorDescription(
        key="network_connection",
        device_class=SensorDeviceClass.ENUM,
        options=list(NETWORK_MODES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda snapshot: (
            NETWORK_MODES.get(snapshot.site.network_mode or 0)
            if snapshot.site
            else None
        ),
    ),
    # The app's service page: the version of the whole system.
    GatewaySensorDescription(
        key="system_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda snapshot: format_version(snapshot.version.system_version),
    ),
    # The app's update page: the firmware update of the units.
    GatewaySensorDescription(
        key="firmware_update",
        device_class=SensorDeviceClass.ENUM,
        options=UPDATE_STATES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda snapshot: _update_state(snapshot.update_progress),
        attributes_fn=_update_attributes,
    ),
)
# The app's user page (Benutzer): the paired clients.
USERS = SensorEntityDescription(key="users", entity_category=EntityCategory.DIAGNOSTIC)


class GatewaySensor(GatewayEntity, SensorEntity):
    """One value of the ConnectBox itself."""

    # Long lists, which are looked up here but not needed in the past.
    _unrecorded_attributes = frozenset({"entries", "week_plans", "day_plans"})

    entity_description: GatewaySensorDescription

    @property
    def native_value(self) -> StateType:
        """Return the reported value."""
        return self.entity_description.value_fn(self.snapshot)

    @property
    def available(self) -> bool:
        """Return whether the ConnectBox reports the value."""
        return super().available and (
            self.entity_description.exists(self.snapshot)
            if self.entity_description.may_be_unknown
            else self.native_value is not None
        )

    @property
    def extra_state_attributes(self) -> Attributes | None:
        """Return the details, if the value has any."""
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.snapshot)


class UsersSensor(GatewayEntity, SensorEntity):
    """Number of the paired clients, with their names as attributes."""

    @property
    def native_value(self) -> int | None:
        """Return the number of paired clients."""
        apps = self.snapshot.paired_apps
        return len(apps) if apps is not None else None

    @property
    def available(self) -> bool:
        """Return whether the ConnectBox reports its users."""
        return super().available and self.snapshot.paired_apps is not None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return the names and when each was connected last.

        Home Assistant is connected all the time, so its own time says nothing.
        """
        own = self.coordinator.config_entry.data.get(CONF_APP_ID)
        return {
            "users": [
                {
                    "name": app.nickname,
                    "last_active": (
                        utc_text(app.last_active) if app.app_id != own else None
                    ),
                }
                for app in self.snapshot.paired_apps or ()
            ]
        }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors of the ConnectBox and its units."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        for description in GATEWAY_SENSORS:
            if description.exists(snapshot):
                yield GatewaySensor, description
        if snapshot.paired_apps is not None:
            yield UsersSensor, USERS
        for unit in supported_units(snapshot):
            yield FanStatusSensor, FAN_STATUS, unit.device.device_id
            for sensor in UNIT_SENSORS:
                if sensor.exists_fn(unit):
                    yield UnitSensor, sensor, unit.device.device_id

    async_add_when_reported(entry, async_add_entities, reported)
