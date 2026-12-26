"""Combined operating status of a ventilation unit and of the ConnectBox.

Kept free of Home Assistant imports so the logic can be tested on its own.
"""

from __future__ import annotations

import re

from .const import SENSOR_MODE_LEVEL
from .models import (
    AttachedDevice,
    GatewaySnapshot,
    Room,
    RunMode,
    RunState,
    TemperatureMode,
)
from .profiles import summer_ventilation_role
from .reader import is_duty_cycle

STATUS_OFF = "off"
STATUS_STANDBY = "standby"
STATUS_AUTO = "auto"
STATUS_BOOST = "boost"
STATUS_SUMMER = "summer_ventilation"

FAN_STATUS_OPTIONS = [
    STATUS_OFF,
    STATUS_STANDBY,
    "level_1",
    "level_2",
    "level_3",
    "level_4",
    STATUS_AUTO,
    STATUS_BOOST,
    STATUS_SUMMER,
]

SITUATIONS = {
    TemperatureMode.AWAKE: "awake",
    TemperatureMode.ASLEEP: "asleep",
    TemperatureMode.AWAY: "away",
    TemperatureMode.ANTIFREEZE: "antifreeze",
    TemperatureMode.OVERRIDE: "override",
}


# The gateway logs three numbers, such as "53 24h:53 MAX:55".
DUTY_CYCLE_PATTERN = re.compile(r"^\s*(\d+)\s+24h:\s*(\d+)\s+MAX:\s*(\d+)\s*$")


def fan_status(
    run_state: RunState, room: Room, device: AttachedDevice, now: float
) -> str | None:
    """Return what the unit is doing right now, most specific first.

    Global standby wins over everything, then a running boost, then a running
    summer ventilation the unit takes part in. Otherwise the room's level is
    shown: 0 as standby, 1 to 4 as level, 5 as sensor-controlled operation.
    """
    if run_state.run_mode == RunMode.OFF:
        return STATUS_OFF
    if room.boost_active(now):
        return STATUS_BOOST
    if (
        run_state.summer_ventilation_running(now)
        and summer_ventilation_role(device) is not None
    ):
        return STATUS_SUMMER
    level = room.current_level(run_state.temperature_mode)
    if level == 0:
        return STATUS_STANDBY
    if level == SENSOR_MODE_LEVEL:
        return STATUS_AUTO
    if level in (1, 2, 3, 4):
        return f"level_{level}"
    return None


def situation(run_state: RunState) -> str | None:
    """Return the active situation as a translation key."""
    return situation_name(run_state.temperature_mode)


def situation_name(temperature_mode: int) -> str | None:
    """Return a situation's translation key."""
    try:
        return SITUATIONS[TemperatureMode(temperature_mode)]
    except ValueError:
        return None


def duty_cycle(snapshot: GatewaySnapshot) -> tuple[int, int, int] | None:
    """Return the current, the 24-hour and the highest radio duty cycle."""
    for entry in snapshot.action_log or ():
        if is_duty_cycle(entry) and (
            match := DUTY_CYCLE_PATTERN.match(entry.message or "")
        ):
            current, day, maximum = match.groups()
            return int(current), int(day), int(maximum)
    return None
