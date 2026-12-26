"""Verified device profiles and value decoders."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .const import (
    PRODUCT_VARIANT_COMFOAIR_70,
    PRODUCT_VARIANT_COMFOSPOT_50,
    SENSOR_MODE_LEVEL,
    SUPPORTED_PRODUCT_TYPE,
)
from .models import AttachedDevice, PropertyKey, Room, ValueId


@dataclass(frozen=True, slots=True)
class PropertySpec:
    """One device-specific value the gateway fetches from a unit by radio."""

    name: str
    value_id: ValueId
    length: int
    signed: bool = False
    scale: int = 1

    def request_key(self, product_type: int) -> PropertyKey:
        """Build the full read identity used by the gateway."""
        return PropertyKey(product_type, 255, 0, *self.value_id)

    def value(self, device: AttachedDevice) -> int | float | None:
        """Decode the value from a device snapshot."""
        raw = device.property_bytes(self.value_id)
        if raw is None or len(raw) < self.length:
            return None
        value = int.from_bytes(raw[: self.length], "little", signed=self.signed)
        return value / self.scale if self.scale != 1 else value


EXTRACT_AIR_TEMPERATURE = PropertySpec(
    "extract_air_temperature", (25, 0, 1), 2, signed=True, scale=1000
)
INCOMING_AIR_TEMPERATURE = PropertySpec(
    "incoming_air_temperature", (25, 1, 1), 2, signed=True, scale=1000
)
EXTRACT_AIR_SENSOR_STATUS = PropertySpec("extract_air_sensor", (25, 0, 4), 1)
INCOMING_AIR_SENSOR_STATUS = PropertySpec("incoming_air_sensor", (25, 1, 4), 1)
HUMIDITY_SENSOR_STATUS = PropertySpec("humidity_sensor", (26, 0, 1), 1)
CO2_SENSOR_STATUS = PropertySpec("co2_sensor", (39, 0, 1), 1)
EXHAUST_FAN_SPEED = PropertySpec("exhaust_fan_speed", (38, 0, 3), 2)
SUPPLY_FAN_SPEED = PropertySpec("supply_fan_speed", (38, 1, 3), 2)
FILTER_RUNTIME = PropertySpec("filter_runtime", (38, 0, 15), 2)
FILTER_REMAINING = PropertySpec("filter_remaining", (38, 0, 16), 2)
FILTER_MAXIMUM = PropertySpec("filter_maximum", (38, 0, 17), 2)

# Whether the exhaust fan is enabled (1) or switched off (0). On a ComfoSpot 50,
# supply-only operation switched on at the unit's control panel set it to 0,
# and switching the operation off set it back to 1; the exhaust fan stood still
# in between. The ConnectBox confirms a write of this value, but the unit does
# not change, so it is only read.
EXHAUST_FAN_ENABLED = PropertySpec("exhaust_fan_enabled", (38, 0, 5), 1)

# Role of a unit in the app's summer ventilation, which ventilates with
# outdoor air without heat recovery. Matched against the room settings in the
# official app for five ComfoSpot 50 units.
SUMMER_VENTILATION_ROLE = PropertySpec("summer_ventilation_role", (38, 0, 11), 1)
SUMMER_VENTILATION_ROLES = {
    0: "supply_and_exhaust",
    1: "supply",
    2: "exhaust",
}
SUMMER_VENTILATION_ROLE_VALUES = {
    name: value for value, name in SUMMER_VENTILATION_ROLES.items()
}

# Settings on the unit's page in the official app, matched on one ComfoSpot 50:
# the runtime of level 1 per hour in minutes (15, 30, 45 or 60; the app's
# 45 min showed as 45), and the bath function, which the app shows as
# "gesperrt" (locked) for 0 and does not let the user change.
LEVEL_ONE_RUNTIME = PropertySpec("level_one_runtime", (38, 0, 9), 1)
LEVEL_ONE_RUNTIME_VALUES = (15, 30, 45, 60)
BATH_FUNCTION = PropertySpec("bath_function", (38, 0, 10), 1)
BATH_FUNCTION_STATES = {0: "locked", 1: "enabled"}
# The sensors used by the unit's automatic (sensor) operation, shown read-only
# in the app as "Betriebs-Modus Automatik"; "beide" (both) was 3.
AUTOMATIC_SENSORS = PropertySpec("automatic_sensors", (38, 0, 14), 1)
AUTOMATIC_SENSOR_STATES = {1: "humidity", 2: "air_quality", 3: "both"}

# The unit's error log, shown on its page in the official app as up to three
# entries "PRID_SINGLE_VENT_UNIT.Error.<code>" with the operating hour at which
# the error occurred: 37.n.1 is the code as a signed byte (133 shows as -123)
# and 37.n.2 the operating hour. A ComfoSpot 50 without an active fault and
# without a warning in the app reported three entries, so the log is history,
# not the list of active faults (device field 10).
ERROR_CODE_SPECS = tuple(
    PropertySpec(f"error_code_{number + 1}", (37, number, 1), 1) for number in range(3)
)
ERROR_HOURS_SPECS = tuple(
    PropertySpec(f"error_hours_{number + 1}", (37, number, 2), 2) for number in range(3)
)

# Boost of a room. The app offers a duration of 15 to 120 minutes per room in
# steps of 15 and starts and stops the boost on its ventilation page. A
# duration written as room field 22 showed in the app; starting and stopping
# uses the app's room-value update (protocol.ROOM_VALUE_BOOST_UNTIL).
BOOST_DURATION_MINIMUM = 15
BOOST_DURATION_MAXIMUM = 120
BOOST_DURATION_STEP = 15

# Sensor types in a unit's sensor list (device field 8 of the room model).
SENSOR_TYPE_TEMPERATURE = 1
SENSOR_TYPE_HUMIDITY = 2
SENSOR_TYPE_CO2 = 3
KNOWN_SENSOR_TYPES = (SENSOR_TYPE_TEMPERATURE, SENSOR_TYPE_HUMIDITY, SENSOR_TYPE_CO2)

FAN_SPECS = (EXHAUST_FAN_SPEED, SUPPLY_FAN_SPEED)
# Speeds of a ComfoSpot 50 in levels 1 to 4 in rpm. Levels 1 and 4 were read from
# several units; the others lie between them like the air volumes of the levels
# in the data sheets (15, 25, 40 and 50 to 55 m³/h).
COMFOSPOT_50_SPEEDS = (
    (EXHAUST_FAN_SPEED, (1030, 1510, 2240, 2840)),
    (SUPPLY_FAN_SPEED, (870, 1210, 1740, 2160)),
)


@dataclass(frozen=True, slots=True)
class UnitProfile:
    """What was verified for one ventilation unit model.

    Every value costs a radio request, which uses up the transmission time the
    ConnectBox is allowed, so only the live values are read all the time. The
    levels, the active faults and the readings of the sensor board are not
    listed: the units report them to the ConnectBox on their own.
    """

    model: str
    live: tuple[PropertySpec, ...]
    """Values that change all the time."""
    slow: tuple[PropertySpec, ...]
    """Settings, counters in days and the error log."""
    settings_verified: bool
    """Whether settings and sensor states were checked on this model."""

    @property
    def values(self) -> tuple[PropertySpec, ...]:
        """Return every value this model is asked for."""
        return self.live + self.slow


# The fan values come first: units that refused their temperatures still
# answered these.
COMFOSPOT_50 = UnitProfile(
    model="ComfoSpot 50",
    live=(
        *FAN_SPECS,
        EXHAUST_FAN_ENABLED,
        EXTRACT_AIR_TEMPERATURE,
        INCOMING_AIR_TEMPERATURE,
    ),
    slow=(
        FILTER_REMAINING,
        FILTER_RUNTIME,
        FILTER_MAXIMUM,
        LEVEL_ONE_RUNTIME,
        BATH_FUNCTION,
        SUMMER_VENTILATION_ROLE,
        AUTOMATIC_SENSORS,
        EXTRACT_AIR_SENSOR_STATUS,
        INCOMING_AIR_SENSOR_STATUS,
        HUMIDITY_SENSOR_STATUS,
        CO2_SENSOR_STATUS,
        *ERROR_CODE_SPECS,
        *ERROR_HOURS_SPECS,
    ),
    settings_verified=True,
)
COMFOAIR_70 = UnitProfile(
    model="ComfoAir 70",
    live=(*FAN_SPECS, EXTRACT_AIR_TEMPERATURE, INCOMING_AIR_TEMPERATURE),
    slow=(FILTER_REMAINING, FILTER_RUNTIME, FILTER_MAXIMUM, *ERROR_CODE_SPECS),
    settings_verified=False,
)
PROFILES = {
    (SUPPORTED_PRODUCT_TYPE, PRODUCT_VARIANT_COMFOSPOT_50): COMFOSPOT_50,
    (SUPPORTED_PRODUCT_TYPE, PRODUCT_VARIANT_COMFOAIR_70): COMFOAIR_70,
}
LIVE_VALUE_IDS = frozenset(
    spec.value_id for profile in PROFILES.values() for spec in profile.live
)
VALUE_NAMES = {
    spec.value_id: spec.name for profile in PROFILES.values() for spec in profile.values
}


def profile_of(device: AttachedDevice) -> UnitProfile | None:
    """Return the verified profile of a unit, if there is one."""
    if device.product_variant is None:
        return None
    return PROFILES.get((device.product_type, device.product_variant))


def is_supported(device: AttachedDevice) -> bool:
    """Return whether writes are allowed for this exact product profile."""
    return profile_of(device) is not None


def settings_verified(device: AttachedDevice) -> bool:
    """Limit settings and sensor states to the physically checked profile."""
    profile = profile_of(device)
    return profile is not None and profile.settings_verified


def product_name(device: AttachedDevice) -> str:
    """Return the precise model name when known."""
    profile = profile_of(device)
    if profile is not None:
        return profile.model
    if device.product_type != SUPPORTED_PRODUCT_TYPE:
        return f"Unknown product type {device.product_type}"
    return f"Single-room ventilation unit (variant {device.product_variant})"


def _known_state(
    device: AttachedDevice, spec: PropertySpec, states: dict[int, str]
) -> str | None:
    """Return the name of a setting of the checked profile, if it is known."""
    if not settings_verified(device):
        return None
    value = spec.value(device)
    return states.get(int(value)) if value is not None else None


# --- functions of a unit ----------------------------------------------------


def supports_summer_ventilation(rooms: Iterable[Room]) -> bool:
    """Permit a global write only when every attached unit is validated."""
    devices = [device for room in rooms for device in room.devices]
    return bool(devices) and all(
        device.summer_ventilation_available is True and settings_verified(device)
        for device in devices
    )


def supports_boost(room: Room, device: AttachedDevice) -> bool:
    """Offer the boost for rooms like the ones it was checked on.

    The room must report its boost duration, and the unit must be a
    ComfoSpot 50, the profile on which the boost was checked against the app.
    """
    return settings_verified(device) and room.boost_duration is not None


def supports_filter_reset(device: AttachedDevice) -> bool:
    """Return whether the verified filter counter is reported and writable."""
    value = device.property_bytes(FILTER_RUNTIME.value_id)
    return (
        settings_verified(device)
        and value is not None
        and len(value) == FILTER_RUNTIME.length
    )


def supports_sensor_mode(room: Room, device: AttachedDevice) -> bool:
    """Offer sensor-controlled operation only for a unit with a sensor board.

    A room that already uses sensor operation proves the board even before the
    sensor states have been read. ComfoAir 70 shares the same sensor-mode
    level, but its board detection uses reported readings or existing room
    sensor mode only; its sensor states are not read.
    """
    return is_supported(device) and (
        has_sensor_board(device) or room_uses_sensor_mode(room)
    )


def room_uses_sensor_mode(room: Room) -> bool:
    """Return whether the room uses sensor operation now or in a situation."""
    return room.target_level == SENSOR_MODE_LEVEL or any(
        value.level == SENSOR_MODE_LEVEL for value in room.ventilation
    )


# --- sensors ----------------------------------------------------------------


def sensor_available(device: AttachedDevice, status_spec: PropertySpec) -> bool | None:
    """Interpret the observed 0/1 status values; leave other values unknown."""
    if not settings_verified(device):
        return None
    status = status_spec.value(device)
    if status == 0:
        return True
    if status == 1:
        return False
    return None


def temperature_value(
    device: AttachedDevice, temperature_spec: PropertySpec, status_spec: PropertySpec
) -> int | float | None:
    """Suppress a temperature when its sensor reports unavailable."""
    if sensor_available(device, status_spec) is False:
        return None
    return temperature_spec.value(device)


def extract_air_temperature(device: AttachedDevice) -> int | float | None:
    """Return the temperature of the air extracted from the room."""
    return temperature_value(device, EXTRACT_AIR_TEMPERATURE, EXTRACT_AIR_SENSOR_STATUS)


def incoming_air_temperature(device: AttachedDevice) -> int | float | None:
    """Return the temperature of the incoming outdoor air."""
    return temperature_value(
        device, INCOMING_AIR_TEMPERATURE, INCOMING_AIR_SENSOR_STATUS
    )


def board_reading(device: AttachedDevice, sensor_type: int) -> int | None:
    """Return a sensor-board reading from the unit's sensor list.

    Each unit reports a list of (sensor type, value) pairs in the room model:
    temperature in 0.1 °C, relative humidity in %, and CO2 in ppm. The types
    were matched against six ComfoSpot 50 units with sensor boards, one of
    them a VOC board. The VOC board reports its CO2 equivalent under the CO2
    type and an available CO2 sensor as well, so a CO2 and a VOC board cannot
    be told apart. A device owner confirmed the same reading format on a
    ComfoAir 70 with a VOC board against the official app.
    """
    return device.reading(sensor_type) if is_supported(device) else None


def humidity(device: AttachedDevice) -> int | None:
    """Return the relative humidity the sensor board reports."""
    return board_reading(device, SENSOR_TYPE_HUMIDITY)


def co2(device: AttachedDevice) -> int | None:
    """Return the CO2 concentration, or the CO2 equivalent of a VOC board."""
    return board_reading(device, SENSOR_TYPE_CO2)


def has_sensor_board(device: AttachedDevice) -> bool:
    """Return whether the unit reports a sensor of the optional sensor board.

    The base unit only has its two temperature sensors. Each sensor board
    (humidity, CO2, or VOC) adds the humidity sensor, and only these boards
    allow sensor-controlled operation. A humidity or CO2 reading in the unit's
    sensor list, or an available humidity or CO2 sensor status, counts.
    """
    return (
        sensor_available(device, HUMIDITY_SENSOR_STATUS) is True
        or sensor_available(device, CO2_SENSOR_STATUS) is True
        or humidity(device) is not None
        or co2(device) is not None
    )


# --- operation and settings -------------------------------------------------


def supply_only_operation(device: AttachedDevice) -> bool | None:
    """Interpret the exhaust fan's enable flag; leave other values unknown."""
    if not settings_verified(device):
        return None
    value = EXHAUST_FAN_ENABLED.value(device)
    if value == 0:
        return True
    if value == 1:
        return False
    return None


def running_level(device: AttachedDevice) -> int | None:
    """Return the level whose fan speeds are closest to the measured ones.

    A unit in sensor-controlled operation does not report its level. One of its
    fans may be slowed down or switched off, for example in supply-only
    operation, so the higher level counts.
    """
    if not settings_verified(device):
        return None
    levels = [
        1 + min(range(4), key=lambda index: abs(speeds[index] - speed))
        for spec, speeds in COMFOSPOT_50_SPEEDS
        if (speed := spec.value(device))
    ]
    return max(levels, default=None)


def summer_ventilation_role(device: AttachedDevice) -> str | None:
    """Return the unit's role in the summer ventilation, if reported."""
    return _known_state(device, SUMMER_VENTILATION_ROLE, SUMMER_VENTILATION_ROLES)


def level_one_runtime(device: AttachedDevice) -> int | None:
    """Return the runtime of level 1 per hour in minutes, if reported."""
    if not settings_verified(device):
        return None
    value = LEVEL_ONE_RUNTIME.value(device)
    return int(value) if value in LEVEL_ONE_RUNTIME_VALUES else None


def bath_function(device: AttachedDevice) -> str | None:
    """Return the bath function state as the app shows it, if known."""
    return _known_state(device, BATH_FUNCTION, BATH_FUNCTION_STATES)


def automatic_sensors(device: AttachedDevice) -> str | None:
    """Return which sensors the automatic operation uses, if known."""
    return _known_state(device, AUTOMATIC_SENSORS, AUTOMATIC_SENSOR_STATES)


# --- filter and faults ------------------------------------------------------


def filter_runtime(device: AttachedDevice) -> int | float | None:
    """Return the days since the filter timer was reset."""
    value = FILTER_RUNTIME.value(device)
    return value if value is not None else device.filter_runtime


def filter_maximum(device: AttachedDevice) -> int | float | None:
    """Return the filter maintenance interval in days."""
    value = FILTER_MAXIMUM.value(device)
    return value if value is not None else device.filter_maximum


def has_filter_warning(device: AttachedDevice) -> bool | None:
    """Return a reported or safely derived filter warning."""
    if device.filter_warning is not None:
        return device.filter_warning
    remaining = FILTER_REMAINING.value(device)
    if remaining is not None:
        return remaining <= 0
    runtime = FILTER_RUNTIME.value(device)
    maximum = FILTER_MAXIMUM.value(device)
    if runtime is not None and maximum is not None:
        return runtime >= maximum
    return None


def error_codes(device: AttachedDevice) -> list[int]:
    """Return the active fault codes the gateway reports, without duplicates.

    Only the device's error list counts; the unit's error log (class 37) is
    history, see ERROR_CODE_SPECS.
    """
    return [code for code in dict.fromkeys(device.errors) if code != 0]


def has_fault(device: AttachedDevice) -> bool:
    """Return whether the gateway reports an active fault of the unit."""
    return bool(error_codes(device))


def reports_error_log(device: AttachedDevice) -> bool:
    """Return whether any entry of the unit's error log was read."""
    return any(device.property_bytes(spec.value_id) for spec in ERROR_CODE_SPECS)


def error_log(device: AttachedDevice) -> list[dict[str, int | None]]:
    """Return the unit's logged errors with the operating hour, newest first.

    Codes are signed bytes as the app shows them; empty entries (code 0) are
    left out.
    """
    entries: list[dict[str, int | None]] = []
    for code_spec, hours_spec in zip(ERROR_CODE_SPECS, ERROR_HOURS_SPECS, strict=True):
        raw = device.property_bytes(code_spec.value_id)
        if not raw:
            continue
        code = int.from_bytes(raw[:1], "little", signed=True)
        if code == 0:
            continue
        hours_raw = device.property_bytes(hours_spec.value_id)
        entries.append(
            {
                "code": code,
                "operating_hours": (
                    int.from_bytes(hours_raw[:4], "little") if hours_raw else None
                ),
            }
        )
    return entries


# --- versions ---------------------------------------------------------------

type Version = tuple[int, int, int]


def unpack_version(value: int | None) -> Version | None:
    """Return major, minor and patch of a packed Zehnder version number."""
    if value is None:
        return None
    return (value >> 20) & 0x3FF, (value >> 10) & 0x3FF, value & 0x3FF


def format_version(value: int | None) -> str | None:
    """Format a packed Zehnder ComfoNet version value."""
    version = unpack_version(value)
    if value is None or version is None:
        return None
    prefix = {1: "D", 2: "P", 3: "R"}.get((value >> 30) & 0x03, "")
    return prefix + ".".join(str(part) for part in version)
