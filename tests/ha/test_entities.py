"""States of the entities and what their actions change."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.zehnder_connectbox.api.profiles import VALUE_NAMES
from custom_components.zehnder_connectbox.api.protocol import OperationType as OP
from custom_components.zehnder_connectbox.const import DOMAIN

from ..fake_gateway import (
    ANTIFREEZE,
    ASLEEP,
    AUTOMATIC,
    AWAKE,
    AWAY,
    COMFOAIR_70_VALUES,
    GATEWAY_UUID,
    MANUAL,
    OFF,
    FakeGateway,
    FakeRoom,
    FakeUnit,
)
from .conftest import entity_id, settle

FOLDER = Path(__file__).parents[2] / "custom_components" / DOMAIN


async def act(hass, key: str, action: str, **data) -> None:
    """Call an action of an entity's platform."""
    await hass.services.async_call(
        key.partition(".")[0],
        action,
        {"entity_id": entity_id(hass, key), **data},
        blocking=True,
    )


async def refresh(hass, entry) -> None:
    """Read the state again."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def refused(error: type[Exception], key: str, call) -> None:
    """Expect that an action fails with a translated reason."""
    with pytest.raises(error) as raised:
        await call
    assert isinstance(raised.value, HomeAssistantError)
    assert raised.value.translation_key == key


# --- all entities -----------------------------------------------------------

GATEWAY_ENTITIES = {
    "binary_sensor": {"absence_active"},
    "datetime": {"absence_start", "absence_end"},
    "number": {"summer_ventilation_duration"},
    "select": {"operating_mode", "situation", "active_week_plan", "system_language"},
    "sensor": {
        "day_plan",
        "week_plan",
        "history",
        "radio_duty_cycle",
        "users",
        "country",
        "network_connection",
        "system_version",
        "firmware_update",
    },
    "switch": {
        "ventilation_power",
        "presence",
        "summer_ventilation",
        "summer_ventilation_enabled",
        "absence_planner",
        "remote_access_switch",
    },
    "text": {"site_name"},
    "update": {"firmware"},
}
COMFOAIR_70_ENTITIES = {
    "binary_sensor": {"responding", "filter_warning", "fault"},
    "fan": {"ventilation"},
    "select": {
        "situation_level_awake",
        "situation_level_asleep",
        "situation_level_away",
        "situation_level_antifreeze",
        "room_type",
    },
    "sensor": {
        "fan_status",
        "extract_air_temperature",
        "incoming_air_temperature",
        "humidity",
        "co2",
        "temporary_until",
        "boost_until",
        "exhaust_fan_speed",
        "supply_fan_speed",
        "filter_runtime",
        "filter_remaining",
        "filter_maximum",
        "error_log",
        "signal_strength",
    },
    "text": {"room_name"},
}
COMFOSPOT_50_ENTITIES = {
    **COMFOAIR_70_ENTITIES,
    "binary_sensor": COMFOAIR_70_ENTITIES["binary_sensor"]
    | {
        "supply_only",
        "extract_air_sensor_available",
        "incoming_air_sensor_available",
        "humidity_sensor_available",
        "co2_sensor_available",
    },
    "button": {"reset_filter_timer"},
    "number": {"boost_duration", "level_one_runtime"},
    "select": COMFOAIR_70_ENTITIES["select"] | {"summer_ventilation_role"},
    "sensor": COMFOAIR_70_ENTITIES["sensor"]
    | {"summer_ventilation_role", "bath_function", "automatic_sensors"},
    "switch": {"boost"},
}


async def test_unique_ids_never_change(hass, gateway: FakeGateway, entry) -> None:
    """They keep the names, histories and settings of the entities."""
    gateway.rooms.append(FakeRoom(13, "Unknown", [FakeUnit(9, variant=9)]))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    # Summer ventilation needs units that were all verified.
    expected = {
        (platform, f"{GATEWAY_UUID}_{key}")
        for platform, keys in GATEWAY_ENTITIES.items()
        for key in keys
        if "summer" not in key
    } | {
        (platform, f"{GATEWAY_UUID}_{device_id}_{key}")
        for device_id in (7, 8)
        for platform, keys in COMFOSPOT_50_ENTITIES.items()
        for key in keys
    }
    registry = er.async_get(hass)

    def found() -> set[tuple[str, str]]:
        return {
            (item.domain, item.unique_id)
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

    assert found() == expected
    gateway.rooms.pop()
    await refresh(hass, entry)
    await settle(hass)
    assert found() == expected | {
        (platform, f"{GATEWAY_UUID}_{key}")
        for platform, keys in GATEWAY_ENTITIES.items()
        for key in keys
        if "summer" in key
    }


async def test_a_comfoair_70_has_no_unverified_functions(hass, gateway, entry) -> None:
    gateway.rooms = [
        FakeRoom(1, "Cellar", [FakeUnit(7, variant=2, values=dict(COMFOAIR_70_VALUES))])
    ]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    keys: dict[str, set[str]] = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if item.unique_id.startswith(f"{GATEWAY_UUID}_7_"):
            keys.setdefault(item.domain, set()).add(
                item.unique_id.removeprefix(f"{GATEWAY_UUID}_7_")
            )
    assert keys == COMFOAIR_70_ENTITIES


async def test_every_entity_has_a_name_in_both_languages(hass, gateway, loaded) -> None:
    folder = FOLDER / "translations"
    texts = [json.loads((folder / f"{name}.json").read_text()) for name in ("en", "de")]

    def keys(value, prefix: str = "") -> set[str]:
        if not isinstance(value, dict):
            return {prefix}
        return {key for name in value for key in keys(value[name], f"{prefix}/{name}")}

    assert keys(texts[0]) == keys(texts[1])
    for item in er.async_entries_for_config_entry(er.async_get(hass), loaded.entry_id):
        assert item.translation_key in texts[0]["entity"][item.domain], item.unique_id


async def test_every_entity_has_an_icon(hass, all_enabled, gateway, loaded) -> None:
    """Without one, Home Assistant shows the same eye for many of them."""
    icons = json.loads((FOLDER / "icons.json").read_text())["entity"]
    for item in er.async_entries_for_config_entry(er.async_get(hass), loaded.entry_id):
        assert (
            item.original_device_class or item.translation_key in icons[item.domain]
        ), item.unique_id


async def test_missing_values_can_be_translated() -> None:
    for language in ("en", "de"):
        texts = json.loads((FOLDER / "translations" / f"{language}.json").read_text())
        indicator = texts["entity"]["binary_sensor"]["readings_complete"]
        states = indicator["state_attributes"]["missing_values"]["state"]
        assert states.keys() == set(VALUE_NAMES.values())


async def test_what_the_device_pages_show_first(hass, gateway, loaded) -> None:
    """Technical values, settings and duplicates do not hide the important ones."""
    found: dict[str | None, set[str]] = {}
    for item in er.async_entries_for_config_entry(er.async_get(hass), loaded.entry_id):
        key = item.unique_id.removeprefix(f"{GATEWAY_UUID}_").removeprefix("7_")
        kind = "disabled" if item.disabled_by else item.entity_category
        if not key.startswith("8_"):
            found.setdefault(kind, set()).add(key)
    assert found[None] == {
        "absence_active",
        "active_week_plan",
        "day_plan",
        "operating_mode",
        "presence",
        "situation",
        "summer_ventilation",
        "ventilation_power",
        "boost",
        "boost_until",
        "co2",
        "extract_air_temperature",
        "fan_status",
        "filter_remaining",
        "humidity",
        "incoming_air_temperature",
        "supply_only",
        "temporary_until",
        "ventilation",
    }
    assert found["disabled"] == {
        "country",
        "network_connection",
        "system_version",
        "co2_sensor_available",
        "extract_air_sensor_available",
        "humidity_sensor_available",
        "incoming_air_sensor_available",
        "summer_ventilation_role",
    }


# --- measurements -----------------------------------------------------------


async def test_measurements(hass, all_enabled, gateway, loaded, state) -> None:
    for key, value in {
        "extract_air_temperature": "21.3",
        "incoming_air_temperature": "4.2",
        "humidity": "45",
        "co2": "640",
        "exhaust_fan_speed": "1040",
        "supply_fan_speed": "1060",
        "filter_runtime": "60",
        "filter_remaining": "120",
        "filter_maximum": "180",
        "bath_function": "locked",
        "automatic_sensors": "both",
        "error_log": "1",
        "signal_strength": "80",
        "temporary_until": "unknown",
        "boost_until": "unknown",
        "fan_status": "level_2",
    }.items():
        assert state(f"sensor.7_{key}").state == value, key
    assert state("sensor.7_error_log").attributes["entries"] == [
        {"code": -123, "operating_hours": 512}
    ]
    for key, value in {
        "responding": "on",
        "supply_only": "off",
        "filter_warning": "off",
        "fault": "off",
        "extract_air_sensor_available": "on",
        "co2_sensor_available": "on",
    }.items():
        assert state(f"binary_sensor.7_{key}").state == value, key


async def test_the_status_combines_what_a_unit_does(
    hass, gateway, loaded, state
) -> None:
    attributes = state("sensor.7_fan_status").attributes
    assert {
        name: attributes[name]
        for name in ("level", "situation", "supply_fan_speed", "exhaust_fan_speed")
    } == {
        "level": 2,
        "situation": "awake",
        "supply_fan_speed": 1060,
        "exhaust_fan_speed": 1040,
    }
    assert attributes["supply_only"] is False
    assert (attributes["fault"], attributes["error_codes"]) == (False, [])

    gateway.unit(7).errors = (12, 0, 12, 5)
    gateway.room(11).target = 0
    await refresh(hass, loaded)
    assert state("sensor.7_fan_status").state == "standby"
    assert state("sensor.7_fan_status").attributes["error_codes"] == [12, 5]
    assert state("binary_sensor.7_fault").state == "on"
    assert state("binary_sensor.7_fault").attributes["error_codes"] == [12, 5]

    for change, expected in (
        ({"target": 5}, "auto"),
        ({"target": 4}, "level_4"),
        ({"target": 9}, "unavailable"),
    ):
        gateway.room(11).target = change["target"]
        await refresh(hass, loaded)
        assert state("sensor.7_fan_status").state == expected
    gateway.summer, gateway.summer_end = True, int(time.time()) + 600
    await refresh(hass, loaded)
    assert state("sensor.7_fan_status").state == "summer_ventilation"
    gateway.room(11).boost_until = int(time.time()) + 600
    await refresh(hass, loaded)
    assert state("sensor.7_fan_status").state == "boost"
    gateway.run_mode = OFF
    await refresh(hass, loaded)
    assert state("sensor.7_fan_status").state == "off"


async def test_a_unit_that_does_not_answer(hass, gateway, entry, state) -> None:
    """Its last values from long ago are not shown as current ones."""
    unit = gateway.unit(7)
    unit.reported = {
        (38, 0, 3): b"\x01\x02",
        (25, 0, 1): b"\xfc\x03",
        (38, 0, 16): b"\x5a\x00",
    }
    unit.silent = True
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert state("sensor.7_exhaust_fan_speed").state == "unavailable"
    assert state("sensor.7_incoming_air_temperature").state == "unavailable"
    assert state("sensor.7_filter_remaining").state == "90"
    # What the unit reports on its own still works, and so do commands.
    assert state("sensor.7_co2").state == "640"
    await act(hass, "fan.7_ventilation", "set_percentage", percentage=100)
    assert gateway.room(11).levels[AWAKE] == 4
    assert state("binary_sensor.7_responding").state == "unavailable"

    client = entry.runtime_data.client
    client.telemetry.units[client.snapshot.unit(7).device.key].retry_at = 0
    await client.read_telemetry()
    await refresh(hass, entry)
    assert state("binary_sensor.7_responding").state == "off"


async def test_missing_values_are_named(hass, gateway, entry, state) -> None:
    gateway.unit(7).refused = {(25, 0, 1): 2, (39, 0, 1): 2}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    client = entry.runtime_data.client
    for value in client.telemetry.units[
        client.snapshot.unit(7).device.key
    ].values.values():
        value.due = 0
    await client.read_telemetry()
    await refresh(hass, entry)
    found = state("binary_sensor.7_responding")
    assert found.state == "off"
    assert found.attributes["missing_values"] == [
        "extract_air_temperature",
        "co2_sensor",
    ]


# --- fan --------------------------------------------------------------------


async def test_fan_state(hass, gateway, loaded, state) -> None:
    fan = state("fan.7_ventilation")
    assert (fan.state, fan.attributes["percentage"]) == ("on", 50)
    assert fan.attributes["preset_mode"] == "level_2"
    assert fan.attributes["percentage_step"] == 25
    assert fan.attributes["preset_modes"] == [
        "level_1",
        "level_2",
        "level_3",
        "level_4",
        "auto",
    ]
    gateway.unit(7).sensors = {}
    gateway.unit(7).values |= {(26, 0, 1): b"\x01", (39, 0, 1): b"\x01"}
    gateway.unit(7).reported |= {(26, 0, 1): b"\x01", (39, 0, 1): b"\x01"}
    await refresh(hass, loaded)
    assert "auto" not in state("fan.7_ventilation").attributes["preset_modes"]
    gateway.room(11).target = 5
    # The level follows from the measured speeds of both fans.
    for exhaust, supply, percentage in (
        (1040, 860, 25),
        (1640, 1360, 50),
        (0, 1750, 75),
        (2830, 2150, 100),
        (0, 0, None),
    ):
        gateway.unit(7).reported |= {
            (38, 0, 3): exhaust.to_bytes(2, "little"),
            (38, 1, 3): supply.to_bytes(2, "little"),
        }
        await refresh(hass, loaded)
        fan = state("fan.7_ventilation")
        assert (fan.state, fan.attributes["preset_mode"]) == ("on", "auto")
        assert fan.attributes["percentage"] == percentage
    gateway.run_mode = OFF
    await refresh(hass, loaded)
    assert state("fan.7_ventilation").state == "off"


async def test_fan_levels(hass, gateway, loaded) -> None:
    room = gateway.room(11)
    for percentage, level in ((1, 1), (25, 1), (40, 2), (75, 3), (100, 4)):
        await act(hass, "fan.7_ventilation", "set_percentage", percentage=percentage)
        assert room.levels[AWAKE] == level
    await act(hass, "fan.7_ventilation", "set_preset_mode", preset_mode="auto")
    assert room.levels[AWAKE] == 5
    await act(hass, "fan.7_ventilation", "set_preset_mode", preset_mode="level_3")
    assert room.levels[AWAKE] == 3
    await act(hass, "fan.7_ventilation", "set_percentage", percentage=0)
    assert room.levels[AWAKE] == 0
    assert room.levels[ASLEEP] == 1


async def test_turning_a_fan_on_restores_its_level(hass, gateway, loaded) -> None:
    room = gateway.room(11)
    await act(hass, "fan.7_ventilation", "set_percentage", percentage=75)
    gateway.forget()
    await act(hass, "fan.7_ventilation", "turn_on")
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 0
    await act(hass, "fan.7_ventilation", "turn_off")
    assert room.levels[AWAKE] == 0
    await act(hass, "fan.7_ventilation", "turn_on")
    assert room.levels[AWAKE] == 3
    await act(hass, "fan.7_ventilation", "turn_on", percentage=100)
    assert room.levels[AWAKE] == 4
    await act(hass, "fan.7_ventilation", "turn_on", preset_mode="level_1")
    assert room.levels[AWAKE] == 1


async def test_a_fan_without_a_known_level_starts_with_the_lowest(
    hass, gateway, entry
) -> None:
    gateway.room(11).levels[AWAKE] = 0
    gateway.room(11).target = 0
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    await act(hass, "fan.7_ventilation", "turn_on")
    assert gateway.room(11).levels[AWAKE] == 1


async def test_a_fan_wakes_the_system(hass, gateway, loaded) -> None:
    gateway.run_mode = OFF
    await refresh(hass, loaded)
    gateway.forget()
    # Off already: the level of the room must not be lost.
    await act(hass, "fan.7_ventilation", "turn_off")
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 0
    await act(hass, "fan.7_ventilation", "turn_on")
    assert gateway.run_mode == AUTOMATIC
    assert gateway.room(11).levels[AWAKE] == 2
    gateway.run_mode = OFF
    await refresh(hass, loaded)
    await act(hass, "fan.7_ventilation", "set_percentage", percentage=100)
    assert gateway.run_mode == AUTOMATIC
    assert gateway.room(11).levels[AWAKE] == 4


async def test_waking_the_system_keeps_the_level_of_the_next_situation(
    hass, gateway, loaded
) -> None:
    """Off at night and in standby; the schedule moved on in the meantime."""
    room = gateway.room(11)
    room.levels[ASLEEP] = 0
    gateway.temperature_mode = ASLEEP
    gateway.run_mode = OFF
    for item in gateway.rooms:
        item.target = 0  # as the units report it in standby
    await refresh(hass, loaded)
    await act(hass, "fan.7_ventilation", "turn_on")
    assert gateway.run_mode == AUTOMATIC
    assert gateway.temperature_mode == AWAKE
    assert room.levels == {AWAKE: 2, ASLEEP: 0, AWAY: 1, ANTIFREEZE: 0}


async def test_a_unit_switched_off_at_its_panel_is_turned_on(
    hass, gateway, loaded
) -> None:
    room = gateway.room(11)
    room.target = 0
    await refresh(hass, loaded)
    gateway.forget()
    await act(hass, "fan.7_ventilation", "turn_on")
    assert (room.target, room.levels[AWAKE]) == (2, 2)
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 1


async def test_a_unit_without_its_own_standby_uses_that_of_the_system(
    hass, gateway, loaded
) -> None:
    gateway.unit(7).level_zero = False
    await refresh(hass, loaded)
    await act(hass, "fan.7_ventilation", "turn_off")
    assert gateway.run_mode == OFF
    assert gateway.room(11).levels[AWAKE] == 2


# --- selects ----------------------------------------------------------------


async def test_operating_mode_and_situation(hass, gateway, loaded, state) -> None:
    assert state("select.operating_mode").state == "automatic"
    assert state("select.operating_mode").attributes["options"] == [
        "automatic",
        "manual",
        "antifreeze",
        "off",
    ]
    await act(hass, "select.operating_mode", "select_option", option="off")
    assert gateway.run_mode == OFF
    await act(hass, "select.situation", "select_option", option="away")
    assert (gateway.run_mode, gateway.temperature_mode) == (MANUAL, AWAY)
    assert state("select.situation").state == "away"
    gateway.forget()
    await act(hass, "select.situation", "select_option", option="away")
    assert gateway.count(OP.SET_RUN_STATE_REQUEST) == 0

    gateway.run_mode, gateway.temperature_mode = 3, ANTIFREEZE
    await refresh(hass, loaded)
    assert state("select.operating_mode").state == "antifreeze"
    assert state("select.situation").attributes["options"] == [
        "awake",
        "away",
        "antifreeze",
    ]
    await refused(
        ServiceValidationError,
        "situation_not_selectable",
        act(hass, "select.situation", "select_option", option="antifreeze"),
    )


async def test_level_of_a_situation(hass, gateway, loaded, state) -> None:
    key = "select.7_situation_level_asleep"
    assert state(key).state == "level_1"
    assert state(key).attributes["options"] == [
        "standby",
        "level_1",
        "level_2",
        "level_3",
        "level_4",
        "auto",
    ]
    await act(hass, key, "select_option", option="auto")
    assert gateway.room(11).levels[ASLEEP] == 5
    gateway.unit(7).level_zero = False
    await refresh(hass, loaded)
    assert "standby" not in state(key).attributes["options"]
    # A level that is set stays visible, although it cannot be selected.
    antifreeze = state("select.7_situation_level_antifreeze")
    assert antifreeze.state == "standby"
    assert antifreeze.attributes["options"][-1] == "standby"


async def test_weekly_schedules(hass, gateway, loaded, state) -> None:
    key = "select.active_week_plan"
    assert state(key).state == "Winter"
    await act(hass, key, "select_option", option="Summer")
    assert gateway.week_plan == 2
    assert state("sensor.week_plan").state == "Summer"
    assert state("sensor.day_plan").state == "Weekend"
    gateway.week_plans[2] = gateway.week_plans[1].__class__(2, "Winter", (2,) * 7)
    gateway.notify(OP.SCHEDULES_NOTIFICATION, gateway.schedules())
    await refresh(hass, loaded)
    assert state(key).attributes["options"] == ["Winter (1)", "Winter (2)"]


async def test_settings_of_a_room(hass, gateway, loaded, state) -> None:
    assert state("select.7_room_type").state == "office"
    await act(hass, "select.7_room_type", "select_option", option="kitchen")
    assert gateway.room(11).room_type == 3
    await act(hass, "text.7_room_name", "set_value", value="  Study ")
    assert gateway.room(11).name == "Study"
    await refused(
        ServiceValidationError,
        "invalid_name",
        act(hass, "text.7_room_name", "set_value", value="ä" * 17),
    )
    await act(
        hass, "select.7_summer_ventilation_role", "select_option", option="exhaust"
    )
    assert gateway.unit(7).values[(38, 0, 11)] == b"\x02"
    await act(hass, "number.7_boost_duration", "set_value", value=45)
    assert gateway.room(11).boost_duration == 45
    await act(hass, "number.7_level_one_runtime", "set_value", value=15)
    assert gateway.unit(7).values[(38, 0, 9)] == b"\x0f"
    gateway.forget()
    await act(hass, "number.7_level_one_runtime", "set_value", value=15)
    assert gateway.received == []


# --- switches and numbers of the system -------------------------------------


async def test_presence(hass, gateway, loaded, state) -> None:
    assert state("switch.presence").state == "on"
    assert state("switch.presence").attributes["source"] == "schedule"
    await act(hass, "switch.presence", "turn_off")
    assert (gateway.run_mode, gateway.temperature_mode) == (AUTOMATIC, AWAY)
    assert state("switch.presence").attributes["source"] == "user"
    await act(hass, "switch.presence", "turn_on")
    assert gateway.temperature_mode == AWAKE
    gateway.run_mode = MANUAL
    await refresh(hass, loaded)
    assert state("switch.presence").state == "unavailable"


async def test_summer_ventilation(hass, gateway, loaded, state) -> None:
    assert state("switch.summer_ventilation").state == "off"
    assert state("switch.summer_ventilation").attributes["duration_hours"] == 8
    await act(hass, "switch.summer_ventilation", "turn_on")
    assert gateway.summer is True
    assert state("switch.summer_ventilation").attributes["ends_at"] is not None
    # The settings can be changed when no interval is running.
    assert state("number.summer_ventilation_duration").state == "unavailable"
    assert state("switch.summer_ventilation_enabled").state == "unavailable"
    await act(hass, "switch.summer_ventilation", "turn_off")
    await act(hass, "number.summer_ventilation_duration", "set_value", value=3)
    await act(hass, "switch.summer_ventilation_enabled", "turn_off")
    assert gateway.summer_settings == (False, 3)
    assert state("switch.summer_ventilation").state == "unavailable"
    await act(hass, "switch.summer_ventilation_enabled", "turn_on")
    assert state("switch.summer_ventilation").state == "off"


async def test_absence_planner(hass, gateway, loaded, state) -> None:
    assert state("switch.absence_planner").state == "off"
    assert state("datetime.absence_start").state == "unknown"
    start = int(time.time()) // 60 * 60 + 86400
    for key, moment in (("absence_start", start), ("absence_end", start + 7200)):
        await act(
            hass,
            f"datetime.{key}",
            "set_value",
            datetime=datetime.fromtimestamp(moment + 7, UTC).isoformat(),
        )
    # The period is written together with the planner, as in the app.
    assert gateway.absence == (0, 0, 0)
    assert state("switch.absence_planner").attributes["starts_at"] is not None
    await act(hass, "switch.absence_planner", "turn_on")
    assert gateway.absence == (1, start, start + 7200)
    await act(
        hass,
        "datetime.absence_end",
        "set_value",
        datetime=datetime.fromtimestamp(start + 3600, UTC).isoformat(),
    )
    assert gateway.absence == (1, start, start + 3600)
    await act(hass, "switch.absence_planner", "turn_off")
    assert gateway.absence[0] == 0
    # The period is offered again.
    assert state("datetime.absence_start").state != "unknown"
    await act(hass, "switch.absence_planner", "turn_on")
    assert gateway.absence == (1, start, start + 3600)
    gateway.standby = 1
    await refresh(hass, loaded)
    assert state("binary_sensor.absence_active").state == "on"


async def test_absence_planner_without_a_period(hass, gateway, loaded) -> None:
    await act(hass, "switch.absence_planner", "turn_on")
    planned, start, end = gateway.absence
    assert planned == 1
    assert end - start == 86400
    assert abs(start - time.time()) < 120


async def test_boost(hass, gateway, loaded, state) -> None:
    await act(hass, "switch.7_boost", "turn_on")
    assert gateway.room(11).boost_until > time.time()
    boost = state("switch.7_boost")
    assert (boost.state, boost.attributes["duration_minutes"]) == ("on", 15)
    assert boost.attributes["ends_at"] is not None
    assert state("sensor.7_boost_until").state != "unknown"
    await act(hass, "switch.7_boost", "turn_off")
    assert state("switch.7_boost").state == "off"
    gateway.run_mode = OFF
    await refresh(hass, loaded)
    await refused(
        ServiceValidationError,
        "boost_mode_unavailable",
        act(hass, "switch.7_boost", "turn_on"),
    )


async def test_filter_reset(hass, gateway, loaded, state) -> None:
    gateway.unit(7).filter_warning = True
    await refresh(hass, loaded)
    assert state("binary_sensor.7_filter_warning").state == "on"
    await act(hass, "button.7_reset_filter_timer", "press")
    assert state("sensor.7_filter_runtime").state == "0"
    assert state("binary_sensor.7_filter_warning").state == "off"


# --- the ConnectBox ---------------------------------------------------------


async def test_settings_of_the_connectbox(
    hass, all_enabled, gateway, loaded, state
) -> None:
    assert state("sensor.country").state == "germany"
    assert state("sensor.country").attributes["time_zone"] == "Europe/Berlin"
    assert state("sensor.network_connection").state == "lan"
    assert state("sensor.system_version").state == "R1.8.1"
    await act(hass, "text.site_name", "set_value", value="Cabin")
    assert gateway.site["name"] == "Cabin"
    await act(hass, "select.system_language", "select_option", option="english")
    assert gateway.site["language"] == 1
    await act(hass, "switch.remote_access_switch", "turn_off")
    assert gateway.remote_access is False


async def test_history_and_radio_traffic(hass, gateway, loaded, state) -> None:
    history = state("sensor.history")
    assert history.state == "CHANGED_DAYPLAN: Weekday"
    assert history.attributes["by"] == "Home Assistant"
    assert len(history.attributes["entries"]) == 1
    radio = state("sensor.radio_duty_cycle")
    assert radio.state == "38"
    assert radio.attributes["last_24_hours"] == 35
    assert radio.attributes["maximum"] == 61
    # A time in the attributes would write a state every minute.
    assert "time" not in radio.attributes


async def test_an_empty_history_is_no_fault(hass, gateway, entry, state) -> None:
    gateway.history.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert state("sensor.history").state == "unknown"
    assert state("sensor.radio_duty_cycle").state == "unavailable"


async def test_users(hass, gateway, loaded, state) -> None:
    users = state("sensor.users")
    assert users.state == "2"
    own, phone = users.attributes["users"]
    assert own == {"name": "Home Assistant", "last_active": None}
    assert phone["last_active"] == "2026-11-20T17:40:00+00:00"


async def test_plans_in_the_attributes(hass, gateway, loaded, state) -> None:
    day = state("sensor.day_plan")
    assert day.attributes["slots"][1] == {"start": "08:00", "situation": "awake"}
    assert day.attributes["functions"] == []
    week = state("sensor.week_plan")
    assert week.attributes["days"][5] == "Weekend"
    assert week.attributes["day_plans"][1]["functions"] == [
        {
            "start": "07:00",
            "function": "boost",
            "duration_minutes": 20,
            "room": "Office",
        }
    ]


async def test_running_update_of_the_units(hass, gateway, loaded, state) -> None:
    assert state("sensor.firmware_update").state == "up_to_date"
    gateway.updating = (7, 8)
    loaded.runtime_data.client._request_data("update")
    await settle(hass)
    update = state("sensor.firmware_update")
    assert update.state == "updating"
    assert update.attributes["updating"] == "Office"
    assert update.attributes["queued"] == ["Bedroom"]
    assert state("update.firmware").attributes["in_progress"] is True
    assert state("update.firmware").attributes["update_percentage"] == 40


# --- failures ---------------------------------------------------------------


async def test_failures_are_told_apart(hass, gateway, loaded, state) -> None:
    turn_off = ("switch.ventilation_power", "turn_off")
    gateway.results[OP.SET_RUN_STATE_REQUEST] = 2
    await refused(ServiceValidationError, "command_rejected", act(hass, *turn_off))
    gateway.results.clear()
    gateway.ignored.add(OP.SET_RUN_STATE_REQUEST)
    await refused(HomeAssistantError, "command_failed", act(hass, *turn_off))
    gateway.ignored.clear()
    gateway.offline = True
    gateway.drop_connections()
    await refused(HomeAssistantError, "cannot_connect", act(hass, *turn_off))
    gateway.offline = False
    gateway.certificate = "b" * 64
    await refused(HomeAssistantError, "certificate_changed", act(hass, *turn_off))
    await hass.async_block_till_done()
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN)
