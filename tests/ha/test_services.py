"""Actions that edit the schedules."""

from __future__ import annotations

import pytest
from homeassistant.exceptions import ServiceValidationError
from voluptuous import Invalid

from custom_components.zehnder_connectbox.api.models import ScheduledFunction
from custom_components.zehnder_connectbox.api.protocol import OperationType as OP
from custom_components.zehnder_connectbox.const import DOMAIN

from ..fake_gateway import FakeGateway

NIGHT = {"start": "00:00", "situation": "asleep"}
MORNING = {"start": "07:00", "situation": "awake"}


async def call(hass, action: str, response: bool = False, **data):
    """Call an action of the integration."""
    return await hass.services.async_call(
        DOMAIN, action, data, blocking=True, return_response=response
    )


async def refused(hass, key: str, action: str, **data) -> None:
    """Expect that an action fails with a translated reason."""
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, action, **data)
    assert error.value.translation_key == key


async def test_a_new_day_plan(hass, gateway: FakeGateway, loaded, state) -> None:
    answer = await call(
        hass,
        "save_day_plan",
        response=True,
        name="Home office",
        slots=[MORNING, NIGHT],
        functions=[
            {
                "start": "06:30",
                "function": "boost",
                "duration_minutes": 20,
                "room": "office",
            },
            {
                "start": "22:00",
                "function": "summer_ventilation",
                "duration_minutes": 60,
            },
        ],
    )
    assert answer == {"plan_id": 3}
    plan = gateway.day_plans[3]
    assert (plan.name, plan.slots) == ("Home office", ((0, 1), (420, 0)))
    assert plan.functions == (
        ScheduledFunction(390, 2, 20, 11),
        ScheduledFunction(1320, 5, 60, 0),
    )
    listed = state("sensor.week_plan").attributes["day_plans"]
    assert listed[-1]["name"] == "Home office"


async def test_a_changed_day_plan_keeps_the_rest(hass, gateway, loaded) -> None:
    before = gateway.day_plans[2]
    await call(hass, "save_day_plan", plan="weekend", slots=[NIGHT, MORNING])
    after = gateway.day_plans[2]
    assert after.slots == ((0, 1), (420, 0))
    assert (after.name, after.functions) == (before.name, before.functions)
    await call(hass, "save_day_plan", plan=2, name="Sunday", functions=[])
    after = gateway.day_plans[2]
    assert (after.name, after.functions) == ("Sunday", ())


async def test_incomplete_and_invalid_day_plans(hass, gateway, loaded) -> None:
    save = "save_day_plan"
    await refused(hass, "day_plan_incomplete", save, name="New")
    await refused(hass, "day_plan_incomplete", save, slots=[NIGHT])
    await refused(hass, "invalid_day_plan_slots", save, name="New", slots=[MORNING])
    await refused(
        hass, "invalid_day_plan_slots", save, name="New", slots=[NIGHT, NIGHT]
    )
    await refused(hass, "plan_unknown", save, plan="Nothing", name="New")
    await refused(hass, "plan_unknown", save, plan="77", name="New")
    boost = {"start": "06:30", "function": "boost", "duration_minutes": 20}
    for room in ({}, {"room": "Garage"}, {"room": 99}):
        await refused(
            hass, "function_room_invalid", save, plan=1, functions=[boost | room]
        )
    gateway.locked = True
    await refused(hass, "plan_locked", save, plan=1, slots=[NIGHT])
    assert gateway.count(OP.SET_DAY_PLAN_REQUEST, OP.ADD_DAY_PLAN_REQUEST) == 0


async def test_week_plans(hass, gateway, loaded) -> None:
    answer = await call(
        hass, "save_week_plan", response=True, name="Holiday", days=["Weekend"]
    )
    assert answer == {"plan_id": 3}
    assert gateway.week_plans[3].days == (2,) * 7
    await call(
        hass, "save_week_plan", plan="Holiday", days=["Weekday", *["Weekend"] * 6]
    )
    assert gateway.week_plans[3].days == (1, 2, 2, 2, 2, 2, 2)
    assert gateway.week_plans[3].name == "Holiday"
    await call(hass, "remove_week_plan", plan="Holiday")
    assert 3 not in gateway.week_plans


async def test_invalid_week_plans(hass, gateway, loaded) -> None:
    save = "save_week_plan"
    await refused(hass, "week_plan_incomplete", save, name="New")
    await refused(hass, "invalid_week_plan_days", save, name="New", days=[1, 2])
    await refused(hass, "plan_unknown", save, name="New", days=["Nothing"])
    gateway.week_plans[2] = gateway.week_plans[1].__class__(2, "Winter", (2,) * 7)
    gateway.notify(OP.SCHEDULES_NOTIFICATION, gateway.schedules())
    await loaded.runtime_data.async_refresh()
    await refused(hass, "plan_ambiguous", save, plan="winter", days=[1])


async def test_plans_in_use_are_not_removed(hass, gateway, loaded) -> None:
    await refused(hass, "plan_active", "remove_week_plan", plan=1)
    await refused(hass, "plan_in_use", "remove_day_plan", plan="Weekday")
    await call(hass, "save_day_plan", name="Spare", slots=[NIGHT])
    await call(hass, "remove_day_plan", plan="Spare")
    assert set(gateway.day_plans) == {1, 2}


@pytest.mark.parametrize(
    "data",
    [
        {"name": "x" * 33, "slots": [NIGHT]},
        {"name": "New", "slots": [{"start": "00:00:30", "situation": "awake"}]},
        {"name": "New", "slots": [{"start": "00:00", "situation": "antifreeze"}]},
        {"name": "New", "slots": [{"start": "25:00", "situation": "awake"}]},
        {
            "plan": 1,
            "functions": [{"start": "07:00", "function": "x", "duration_minutes": 5}],
        },
    ],
)
async def test_data_is_checked(hass, gateway, loaded, data) -> None:
    with pytest.raises(Invalid):
        await call(hass, "save_day_plan", **data)


async def test_the_connectbox_must_be_loaded(hass, gateway, loaded) -> None:
    await refused(
        hass, "not_loaded", "remove_day_plan", plan=1, config_entry_id="other"
    )
    loaded.runtime_data.client._schedules = None
    loaded.runtime_data.async_set_updated_data(loaded.runtime_data.client.snapshot)
    await refused(hass, "schedules_unavailable", "remove_day_plan", plan=1)
    assert await hass.config_entries.async_unload(loaded.entry_id)
    await refused(hass, "not_loaded", "remove_day_plan", plan=1)
