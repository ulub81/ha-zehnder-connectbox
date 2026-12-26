"""Actions to edit the daily and weekly schedules, as on the app's plan page."""

from __future__ import annotations

from datetime import time as dt_time
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .api.models import (
    DayPlan,
    GatewaySnapshot,
    ScheduledFunction,
    Schedules,
    TemperatureMode,
    WeekPlan,
)
from .api.profiles import supports_boost
from .api.protocol import PLAN_NAME_MAX_BYTES
from .const import DOMAIN
from .coordinator import ConnectBoxCoordinator

SERVICE_SAVE_DAY_PLAN = "save_day_plan"
SERVICE_REMOVE_DAY_PLAN = "remove_day_plan"
SERVICE_SAVE_WEEK_PLAN = "save_week_plan"
SERVICE_REMOVE_WEEK_PLAN = "remove_week_plan"

ATTR_CONFIG_ENTRY = "config_entry_id"
ATTR_PLAN = "plan"
ATTR_NAME = "name"
ATTR_SLOTS = "slots"
ATTR_FUNCTIONS = "functions"
ATTR_DAYS = "days"

# Situations a daily schedule switches to, as the app offers them.
SLOT_SITUATIONS = {
    "awake": int(TemperatureMode.AWAKE),
    "asleep": int(TemperatureMode.ASLEEP),
    "away": int(TemperatureMode.AWAY),
}
# Timed functions: the app's room boost added function 2 with the room's ID;
# its summer schedule holds function 5 with room 0 for summer ventilation.
FUNCTIONS = {"boost": 2, "summer_ventilation": 5}
DAYS_PER_WEEK = 7
MINUTES_PER_DAY = 24 * 60

PLAN_REFERENCE = vol.Any(vol.All(int, vol.Range(min=1)), cv.string)


def _plan_name(value: object) -> str:
    name = cv.string(value).strip()
    if not name or len(name.encode()) > PLAN_NAME_MAX_BYTES:
        raise vol.Invalid(f"the name must have 1 to {PLAN_NAME_MAX_BYTES} bytes")
    return name


def _whole_minute(value: object) -> dt_time:
    parsed = cv.time(value)
    if parsed.second or parsed.microsecond:
        raise vol.Invalid("times must be whole minutes")
    return parsed


SLOT_SCHEMA = vol.Schema(
    {
        vol.Required("start"): _whole_minute,
        vol.Required("situation"): vol.In(SLOT_SITUATIONS),
    }
)
FUNCTION_SCHEMA = vol.Schema(
    {
        vol.Required("start"): _whole_minute,
        vol.Required("function"): vol.In(FUNCTIONS),
        vol.Required("duration_minutes"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MINUTES_PER_DAY)
        ),
        vol.Optional("room"): vol.Any(vol.All(int, vol.Range(min=1)), cv.string),
    }
)
SAVE_DAY_PLAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Optional(ATTR_PLAN): PLAN_REFERENCE,
        vol.Optional(ATTR_NAME): _plan_name,
        vol.Optional(ATTR_SLOTS): vol.All(cv.ensure_list, [SLOT_SCHEMA]),
        vol.Optional(ATTR_FUNCTIONS): vol.All(cv.ensure_list, [FUNCTION_SCHEMA]),
    }
)
SAVE_WEEK_PLAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Optional(ATTR_PLAN): PLAN_REFERENCE,
        vol.Optional(ATTR_NAME): _plan_name,
        vol.Optional(ATTR_DAYS): vol.All(
            cv.ensure_list,
            vol.Length(min=1, max=DAYS_PER_WEEK),
            [PLAN_REFERENCE],
        ),
    }
)
REMOVE_PLAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY): cv.string,
        vol.Required(ATTR_PLAN): PLAN_REFERENCE,
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions once for all ConnectBoxes."""
    for name, handler, schema, response in (
        (
            SERVICE_SAVE_DAY_PLAN,
            _save_day_plan,
            SAVE_DAY_PLAN_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_SAVE_WEEK_PLAN,
            _save_week_plan,
            SAVE_WEEK_PLAN_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            SERVICE_REMOVE_DAY_PLAN,
            _remove_day_plan,
            REMOVE_PLAN_SCHEMA,
            SupportsResponse.NONE,
        ),
        (
            SERVICE_REMOVE_WEEK_PLAN,
            _remove_week_plan,
            REMOVE_PLAN_SCHEMA,
            SupportsResponse.NONE,
        ),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=response
        )


# --- actions ----------------------------------------------------------------


async def _save_day_plan(call: ServiceCall) -> ServiceResponse:
    """Add or change a daily schedule; parts that are left out are kept."""
    coordinator = _coordinator(call)
    schedules = _schedules(coordinator)
    existing: DayPlan | None = None
    if ATTR_PLAN in call.data:
        plan_id = _resolve(call.data[ATTR_PLAN], schedules.day_plans)
        existing = schedules.day_plan(plan_id)
    elif not {ATTR_NAME, ATTR_SLOTS} <= call.data.keys():
        raise _refusal("day_plan_incomplete")
    slots = (
        tuple(
            (_minute(item["start"]), SLOT_SITUATIONS[item["situation"]])
            for item in call.data[ATTR_SLOTS]
        )
        if ATTR_SLOTS in call.data
        else existing.slots
        if existing is not None
        else ()
    )
    _check_slots(slots)
    functions = (
        _functions(coordinator.data, call.data[ATTR_FUNCTIONS])
        if ATTR_FUNCTIONS in call.data
        else existing.functions
        if existing is not None
        else ()
    )
    plan = DayPlan(
        existing.plan_id if existing is not None else 0,
        call.data.get(ATTR_NAME, existing.name if existing is not None else None),
        slots,
        functions,
    )
    return {
        "plan_id": await coordinator.async_execute(
            coordinator.client.save_day_plan(plan)
        )
    }


async def _save_week_plan(call: ServiceCall) -> ServiceResponse:
    """Add or change a weekly schedule; parts that are left out are kept."""
    coordinator = _coordinator(call)
    schedules = _schedules(coordinator)
    existing: WeekPlan | None = None
    if ATTR_PLAN in call.data:
        plan_id = _resolve(call.data[ATTR_PLAN], schedules.week_plans)
        existing = schedules.week_plan(plan_id)
    elif not {ATTR_NAME, ATTR_DAYS} <= call.data.keys():
        raise _refusal("week_plan_incomplete")
    days = existing.days if existing is not None else ()
    if ATTR_DAYS in call.data:
        days = tuple(
            _resolve(reference, schedules.day_plans)
            for reference in call.data[ATTR_DAYS]
        )
        if len(days) == 1:
            days *= DAYS_PER_WEEK
        elif len(days) != DAYS_PER_WEEK:
            raise _refusal("invalid_week_plan_days")
    if any(schedules.day_plan(plan_id) is None for plan_id in days):
        raise _refusal("plan_unknown")
    plan = WeekPlan(
        existing.plan_id if existing is not None else 0,
        call.data.get(ATTR_NAME, existing.name if existing is not None else None),
        days,
    )
    return {
        "plan_id": await coordinator.async_execute(
            coordinator.client.save_week_plan(plan)
        )
    }


async def _remove_day_plan(call: ServiceCall) -> None:
    """Remove a daily schedule that no weekly schedule uses."""
    coordinator = _coordinator(call)
    schedules = _schedules(coordinator)
    plan_id = _resolve(call.data[ATTR_PLAN], schedules.day_plans)
    if any(plan_id in plan.days for plan in schedules.week_plans):
        raise _refusal("plan_in_use")
    await coordinator.async_execute(coordinator.client.remove_plan(plan_id, week=False))


async def _remove_week_plan(call: ServiceCall) -> None:
    """Remove a weekly schedule that is not the active one."""
    coordinator = _coordinator(call)
    plan_id = _resolve(call.data[ATTR_PLAN], _schedules(coordinator).week_plans)
    if coordinator.data.run_state.week_plan == plan_id:
        raise _refusal("plan_active")
    await coordinator.async_execute(coordinator.client.remove_plan(plan_id, week=True))


# --- helpers ----------------------------------------------------------------


def _refusal(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _coordinator(call: ServiceCall) -> ConnectBoxCoordinator:
    """Return the selected ConnectBox, or the only one that is loaded."""
    entries = [
        entry
        for entry in call.hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and call.data.get(ATTR_CONFIG_ENTRY, entry.entry_id) == entry.entry_id
    ]
    if len(entries) != 1:
        raise _refusal("config_entry_required" if entries else "not_loaded")
    coordinator: ConnectBoxCoordinator = entries[0].runtime_data
    return coordinator


def _schedules(coordinator: ConnectBoxCoordinator) -> Schedules:
    schedules = coordinator.data.schedules
    if schedules is None:
        raise _refusal("schedules_unavailable")
    return schedules


def _number(reference: int | str) -> int | str:
    """Return an ID as a number, also when it was entered as text."""
    text = str(reference).strip()
    return int(text) if text.isdigit() else text


def _resolve(reference: int | str, plans: tuple[DayPlan | WeekPlan, ...]) -> int:
    """Find a schedule by ID or by its name as shown in the app."""
    reference = _number(reference)
    found = [
        plan.plan_id
        for plan in plans
        if (
            plan.plan_id == reference
            if isinstance(reference, int)
            else (plan.name or "").casefold() == reference.casefold()
        )
    ]
    if len(found) > 1:
        raise _refusal("plan_ambiguous")
    if not found:
        raise _refusal("plan_unknown")
    return found[0]


def _minute(value: dt_time) -> int:
    return value.hour * 60 + value.minute


def _check_slots(slots: tuple[tuple[int, int], ...]) -> None:
    """Require switching times within the day, one of them at midnight.

    Every daily schedule of the app starts at 00:00.
    """
    starts = [minute for minute, _situation in slots]
    if (
        0 not in starts
        or len(set(starts)) != len(starts)
        or not all(0 <= minute < MINUTES_PER_DAY for minute in starts)
    ):
        raise _refusal("invalid_day_plan_slots")


def _functions(
    snapshot: GatewaySnapshot, items: list[dict[str, Any]]
) -> tuple[ScheduledFunction, ...]:
    return tuple(
        ScheduledFunction(
            start_minute=_minute(item["start"]),
            function=FUNCTIONS[item["function"]],
            duration_minutes=item["duration_minutes"],
            room_id=(
                _boost_room(snapshot, item.get("room"))
                if item["function"] == "boost"
                else 0
            ),
        )
        for item in items
    )


def _boost_room(snapshot: GatewaySnapshot, reference: int | str | None) -> int:
    """Return a room whose unit offers the boost, by ID or name."""
    if reference is not None:
        wanted = _number(reference)
        for room in snapshot.rooms:
            if (
                room.room_id == wanted
                if isinstance(wanted, int)
                else room.name.casefold() == wanted.casefold()
            ) and any(supports_boost(room, device) for device in room.devices):
                return room.room_id
    raise _refusal("function_room_invalid")
