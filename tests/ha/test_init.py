"""Set the integration up, unload it and bridge outages."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.zehnder_connectbox import async_remove_config_entry_device
from custom_components.zehnder_connectbox import coordinator as coordinator_module
from custom_components.zehnder_connectbox.api.models import DiscoveredGateway
from custom_components.zehnder_connectbox.api.profiles import EXTRACT_AIR_TEMPERATURE
from custom_components.zehnder_connectbox.api.protocol import OperationType as OP
from custom_components.zehnder_connectbox.const import DOMAIN

from ..conftest import HOST
from ..fake_gateway import (
    AUTOMATIC,
    GATEWAY_UUID,
    MANUAL,
    NETWORK,
    OFF,
    FakeGateway,
    FakeRoom,
    FakeUnit,
)
from .conftest import entity_id, settle


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    """Move the coordinator's clock."""

    class Clock:
        offset = 0.0

        def monotonic(self) -> float:
            return time.monotonic() + self.offset

        def time(self) -> float:
            return time.time() + self.offset

    moved = Clock()
    monkeypatch.setattr(coordinator_module, "time", moved)
    return moved


async def poll(hass, entry) -> None:
    """Run the regular update once."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_setup_and_unload(hass, gateway: FakeGateway, loaded, state) -> None:
    assert loaded.state is ConfigEntryState.LOADED
    assert state("fan.7_ventilation").state == "on"
    assert await hass.config_entries.async_unload(loaded.entry_id)
    await hass.async_block_till_done()
    assert loaded.state is ConfigEntryState.NOT_LOADED
    assert not gateway.connections


async def test_setup_does_not_wait_for_the_units(hass, gateway, entry) -> None:
    """Their values are requested by radio afterwards."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert len(gateway.radio) < 10
    await settle(hass)
    assert len(gateway.radio) == 44


async def test_setup_is_repeated_until_the_gateway_answers(
    hass, gateway, entry
) -> None:
    gateway.offline = True
    with patch.object(coordinator_module, "discover_gateways", return_value={}):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    gateway.offline = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
    async with asyncio.timeout(5):
        while entry.state is not ConfigEntryState.LOADED:
            await asyncio.sleep(0.01)
    await settle(hass)


async def test_a_refused_setup_leaves_no_connection(hass, gateway, entry) -> None:
    gateway.results[OP.RUN_STATE_REQUEST] = 2
    with patch.object(coordinator_module, "discover_gateways", return_value={}):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not gateway.connections


async def test_the_connection_ends_with_home_assistant(hass, gateway, loaded) -> None:
    assert gateway.connections
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not gateway.connections


async def test_entities_of_test_builds_are_removed(hass, gateway, entry) -> None:
    registry = er.async_get(hass)
    stale = [
        registry.async_get_or_create(
            platform, DOMAIN, f"{GATEWAY_UUID}_{suffix}", config_entry=entry
        ).entity_id
        for platform, suffix in (
            ("switch", "7_property_capture"),
            ("binary_sensor", "remote_access"),
        )
    ]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert not any(registry.async_get(entity) for entity in stale)


# --- outages ----------------------------------------------------------------


async def test_a_short_outage_is_bridged(
    hass, gateway, loaded, state, clock, caplog
) -> None:
    """The fire alarm only switches the ventilation off while it shows "on"."""
    gateway.offline = True
    gateway.drop_connections()
    await poll(hass, loaded)
    clock.offset = 50
    await poll(hass, loaded)
    assert state("switch.ventilation_power").state == "on"
    assert loaded.runtime_data.update_interval == timedelta(seconds=5)

    gateway.offline = False
    gateway.run_mode = OFF
    await poll(hass, loaded)
    assert state("switch.ventilation_power").state == "off"
    assert loaded.runtime_data.update_interval == timedelta(seconds=10)
    assert "Error fetching" not in caplog.text


async def test_a_long_outage_is_shown(hass, gateway, loaded, state, clock) -> None:
    gateway.offline = True
    gateway.drop_connections()
    with patch.object(coordinator_module, "discover_gateways", return_value={}):
        await poll(hass, loaded)
        clock.offset = 61
        await poll(hass, loaded)
        assert state("switch.ventilation_power").state == "unavailable"
        clock.offset = 3600
        await poll(hass, loaded)
    assert loaded.runtime_data.update_interval == timedelta(seconds=60)
    gateway.offline = False
    await poll(hass, loaded)
    assert state("switch.ventilation_power").state == "on"


async def test_a_command_works_during_a_short_outage(
    hass, gateway, loaded, state
) -> None:
    gateway.refuse_connections = 4
    gateway.drop_connections()
    await poll(hass, loaded)
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": entity_id(hass, "switch.ventilation_power")},
        blocking=True,
    )
    assert gateway.run_mode == OFF
    assert state("switch.ventilation_power").state == "off"


async def test_the_fire_alarm_works_while_units_are_read(
    hass, gateway, loaded, state
) -> None:
    """A unit that refuses a value makes its connection useless."""
    gateway.blocking = True
    gateway.latency = 0.002
    for room in gateway.rooms:
        room.units[0].refused = dict.fromkeys(room.units[0].values, 2)
    client = loaded.runtime_data.client
    for turn in range(10):
        for unit in client.telemetry.units.values():
            unit.try_again(0.0)
            for value in unit.values.values():
                value.due = 0.0
        client._work.set()
        await asyncio.sleep(0.0015 * turn)
        gateway.run_mode = AUTOMATIC
        assert state("switch.ventilation_power").state == "on"
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": entity_id(hass, "switch.ventilation_power")},
            blocking=True,
        )
        assert gateway.run_mode == OFF
        gateway.run_mode = AUTOMATIC
        await poll(hass, loaded)
    gateway.latency = 0.0
    await settle(hass)


async def test_a_connection_that_refuses_everything_is_replaced(
    hass, gateway, loaded, state, clock
) -> None:
    for seconds in (0, 30, 90):
        clock.offset = seconds
        gateway.connections[0].blocked = True
        await poll(hass, loaded)
        assert state("switch.ventilation_power").state == "on"


async def test_a_gateway_with_a_new_address_is_found(
    hass, gateway, loaded, state, clock
) -> None:
    gateway.drop_connections()
    NETWORK["192.0.2.7"] = NETWORK.pop(HOST)
    found = {GATEWAY_UUID: DiscoveredGateway("192.0.2.7", GATEWAY_UUID)}
    with patch.object(
        coordinator_module, "discover_gateways", return_value=found
    ) as search:
        await poll(hass, loaded)
        assert not search.called
        clock.offset = 61
        await poll(hass, loaded)
        assert search.call_count == 1
    assert loaded.data["host"] == "192.0.2.7"
    await poll(hass, loaded)
    assert state("switch.ventilation_power").state == "on"


async def test_a_new_certificate_starts_a_new_pairing(
    hass, gateway, loaded, state
) -> None:
    gateway.certificate = "b" * 64
    gateway.drop_connections()
    await poll(hass, loaded)
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert state("switch.ventilation_power").state == "unavailable"


# --- changes of other clients -----------------------------------------------


async def test_a_change_in_the_app_shows_right_away(
    hass, gateway, loaded, state
) -> None:
    gateway.room(11).levels[0] = 4
    gateway.room(11).target = 4
    gateway.notify(OP.ROOM_VALUE_NOTIFICATION, b"\x08\x03")
    gateway.notify(OP.ACTION_LOG_NOTIFICATION, b"")
    async with asyncio.timeout(3):
        while state("fan.7_ventilation").attributes["percentage"] != 100:
            await asyncio.sleep(0.01)
            await hass.async_block_till_done(wait_background_tasks=False)


async def test_other_data_does_not_hold_up_an_announced_change(
    hass, gateway, loaded, state
) -> None:
    """Data that is read in the background is published before the state."""
    loaded.runtime_data.update_interval = None  # only the announcement counts
    gateway.site["name"] = "House"
    gateway.room(11).target = 4
    gateway.notify(OP.ROOM_VALUE_NOTIFICATION, b"\x08\x03")
    gateway.notify(OP.SITE_INFO_NOTIFICATION)
    async with asyncio.timeout(3):
        while state("text.site_name").state != "House":
            await asyncio.sleep(0.001)
        assert state("fan.7_ventilation").attributes["percentage"] == 50
        while state("fan.7_ventilation").attributes["percentage"] != 100:
            await asyncio.sleep(0.01)


async def test_without_polling_an_update_reads_everything(
    hass, gateway, entry, state
) -> None:
    """As with polling switched off in the system options of the entry."""
    assert await async_setup_component(hass, "homeassistant", {})
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert state("sensor.7_extract_air_temperature").state == "21.3"
    gateway.unit(7).values[EXTRACT_AIR_TEMPERATURE.value_id] = b"\x20\x4e"
    telemetry = entry.runtime_data.client.telemetry
    for key in telemetry.units:
        telemetry.expedite(key, (EXTRACT_AIR_TEMPERATURE,))
    # The last request is refused, and the gateway needs a moment to take the
    # next connection.
    gateway.unit(8).refused = {EXTRACT_AIR_TEMPERATURE.value_id: 2}
    carry_out = gateway.answer

    def answer(connection, operation, body):
        try:
            return carry_out(connection, operation, body)
        except Exception:
            gateway.refuse_connections = 1
            raise

    gateway.answer = answer
    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {"entity_id": entity_id(hass, "sensor.7_extract_air_temperature")},
        blocking=True,
    )
    assert state("sensor.7_extract_air_temperature").state == "20.0"


async def test_the_end_of_a_boost_shows_on_time(
    hass, gateway, loaded, state, freezer
) -> None:
    loaded.runtime_data.update_interval = None  # only the end itself counts
    gateway.room(11).boost_until = int(time.time()) + 600
    await poll(hass, loaded)
    assert state("switch.7_boost").state == "on"
    assert state("sensor.7_fan_status").state == "boost"
    freezer.tick(602)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state("switch.7_boost").state == "off"
    assert state("sensor.7_fan_status").state == "level_2"


# --- remembered values ------------------------------------------------------


async def restart(hass, entry) -> None:
    """Unload and set the entry up again, as after a restart."""
    coordinator = entry.runtime_data
    await coordinator._store.async_save(
        {
            "run_mode": coordinator._active_mode,
            "levels": coordinator._levels,
            "absence": coordinator._absence,
        }
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)


async def switch(hass, key: str, action: str) -> None:
    """Turn a switch on or off."""
    await hass.services.async_call(
        "switch", action, {"entity_id": entity_id(hass, key)}, blocking=True
    )


async def test_the_last_mode_is_restored(hass, gateway, loaded) -> None:
    await switch(hass, "switch.ventilation_power", "turn_off")
    await restart(hass, loaded)
    await switch(hass, "switch.ventilation_power", "turn_on")
    assert gateway.run_mode == AUTOMATIC

    gateway.run_mode = MANUAL
    await poll(hass, loaded)
    await switch(hass, "switch.ventilation_power", "turn_off")
    await restart(hass, loaded)
    await switch(hass, "switch.ventilation_power", "turn_on")
    assert gateway.run_mode == MANUAL


@pytest.mark.parametrize(("week_plan", "expected"), [(1, AUTOMATIC), (0, MANUAL)])
async def test_the_mode_after_a_first_start_in_standby(
    hass, gateway, entry, week_plan: int, expected: int
) -> None:
    gateway.run_mode = OFF
    gateway.week_plan = week_plan
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    await switch(hass, "switch.ventilation_power", "turn_on")
    assert gateway.run_mode == expected


async def test_remembered_values_are_removed_with_the_entry(
    hass, gateway, loaded, hass_storage
) -> None:
    await restart(hass, loaded)
    key = f"{DOMAIN}.{loaded.entry_id}"
    assert hass_storage[key]["data"]["run_mode"] == AUTOMATIC
    assert await hass.config_entries.async_remove(loaded.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


# --- devices ----------------------------------------------------------------


def device(hass, entry, suffix: str = "") -> dr.DeviceEntry:
    """Return the ConnectBox, or a unit by the end of its identifier."""
    wanted = (DOMAIN, f"{GATEWAY_UUID}{suffix}")
    return next(
        item
        for item in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if wanted in item.identifiers
    )


@pytest.mark.parametrize(
    ("before", "after"), [("Home", "ConnectBox Home"), ("Cellar", "Cellar")]
)
async def test_an_entry_of_an_earlier_version_gets_a_better_title(
    hass, gateway, entry, before: str, after: str
) -> None:
    """Unless the user chose another one."""
    hass.config_entries.async_update_entry(entry, title=before)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (entry.title, entry.minor_version) == (after, 2)
    assert device(hass, entry).name == after

    # Afterwards, the user may choose any title.
    hass.config_entries.async_update_entry(entry, title="Home")
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.title == "Home"


async def test_devices(hass, gateway, loaded) -> None:
    gateway_device = device(hass, loaded)
    assert gateway_device.name == "ConnectBox Home"
    assert gateway_device.serial_number == "SERIAL-1"
    unit = device(hass, loaded, ":7")
    assert (unit.name, unit.model) == ("Office ComfoSpot 50", "ComfoSpot 50")
    assert unit.via_device_id == gateway_device.id


async def test_a_room_name_with_blanks(hass, gateway, entry) -> None:
    gateway.room(11).name = "Office "
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert device(hass, entry, ":7").name == "Office ComfoSpot 50"


async def test_a_new_unit_appears_and_a_removed_one_can_be_deleted(
    hass, gateway, loaded, state
) -> None:
    gateway.rooms.append(FakeRoom(13, "Kitchen", [FakeUnit(9)]))
    gateway.rooms[0].units.clear()
    await poll(hass, loaded)
    await settle(hass)
    assert state("sensor.9_extract_air_temperature").state == "21.3"
    assert state("fan.7_ventilation").state == "unavailable"
    for suffix, removable in (("", False), (":7", True), (":9", False)):
        found = device(hass, loaded, suffix)
        assert await async_remove_config_entry_device(hass, loaded, found) is removable


async def test_a_deleted_unit_comes_back(hass, gateway, loaded, state) -> None:
    """It was removed and linked again in the app."""
    room = gateway.rooms.pop(0)
    await poll(hass, loaded)
    found = device(hass, loaded, ":7")
    assert await async_remove_config_entry_device(hass, loaded, found)
    dr.async_get(hass).async_remove_device(found.id)
    await hass.async_block_till_done()
    assert hass.states.get("fan.office_office_comfospot_50_ventilation") is None
    gateway.rooms.insert(0, room)
    await poll(hass, loaded)
    await settle(hass)
    assert state("fan.7_ventilation").state == "on"
    assert state("sensor.7_extract_air_temperature").state == "21.3"


async def test_nothing_is_deleted_without_knowing_the_units(
    hass, gateway, entry
) -> None:
    gateway.offline = True
    with patch.object(coordinator_module, "discover_gateways", return_value={}):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    unit = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{GATEWAY_UUID}:7")}
    )
    assert not await async_remove_config_entry_device(hass, entry, unit)


async def test_a_renamed_room_renames_its_device(hass, gateway, loaded) -> None:
    gateway.room(11).name = "Study"
    await poll(hass, loaded)
    assert device(hass, loaded, ":7").name == "Study ComfoSpot 50"
