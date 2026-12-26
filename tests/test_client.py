"""State and commands of the client against a simulated ConnectBox."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.zehnder_connectbox.api import reader as reader_module
from custom_components.zehnder_connectbox.api.client import ConnectBoxClient
from custom_components.zehnder_connectbox.api.errors import (
    CertificateMismatchError,
    CommandValidationError,
    GatewayResponseError,
    NoResponseError,
    PairingError,
    ProtocolError,
    TransportError,
)
from custom_components.zehnder_connectbox.api.firmware import FirmwarePackage
from custom_components.zehnder_connectbox.api.models import (
    DayPlan,
    RunMode,
    ScheduledFunction,
    WeekPlan,
)
from custom_components.zehnder_connectbox.api.pairing import (
    check_gateway_identity,
    pair,
)
from custom_components.zehnder_connectbox.api.profiles import (
    BATH_FUNCTION,
    FILTER_REMAINING,
    FILTER_RUNTIME,
    LEVEL_ONE_RUNTIME,
    SUMMER_VENTILATION_ROLE,
)
from custom_components.zehnder_connectbox.api.protocol import OperationType

from .conftest import HOST
from .fake_gateway import (
    APP_UUID,
    ASLEEP,
    AUTOMATIC,
    AWAKE,
    AWAY,
    CERTIFICATE,
    GATEWAY_UUID,
    MANUAL,
    OFF,
    FakeGateway,
    FakeRoom,
    FakeUnit,
)

OP = OperationType


async def refused(key: str, command: Awaitable[object]) -> None:
    """Expect that a command is refused for a reason that is told."""
    with pytest.raises(CommandValidationError) as error:
        await command
    assert error.value.translation_key == key


async def read(client: ConnectBoxClient) -> None:
    """Read everything once, as after the start."""
    await client.update()
    await client.read_gateway_data()
    await client.read_telemetry()
    await client.update()


def advance(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Let the reader believe that some time has passed."""
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + seconds)
    monkeypatch.setattr(reader_module, "time", clock)


# --- state ------------------------------------------------------------------


async def test_the_state_needs_three_requests(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    snapshot = await client.update()
    assert [unit.room.name for unit in snapshot.units] == ["Office", "Bedroom"]
    assert snapshot.run_state.run_mode == AUTOMATIC
    assert snapshot.version.serial_number == "SERIAL-1"
    await client.update()
    assert [operation for operation, _body in gateway.received] == [
        OP.VERSION_REQUEST,
        *(OP.RUN_STATE_REQUEST, OP.ROOMS_REQUEST) * 2,
    ]


async def test_there_is_no_snapshot_before_the_first_read(
    client: ConnectBoxClient,
) -> None:
    with pytest.raises(TransportError):
        _ = client.snapshot


async def test_simultaneous_reads_are_shared(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.latency = 0.005
    gateway.forget()
    first = asyncio.create_task(client.update())
    await asyncio.sleep(0.002)
    # The read that is under way may miss a change made just now, so the
    # others share one more.
    await asyncio.gather(first, *(client.update() for _ in range(5)))
    assert gateway.count(OP.ROOMS_REQUEST) == 2


async def test_gateway_data_is_read_once_and_uses_unix_time(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    assert await client.read_gateway_data()
    snapshot = client.snapshot
    assert snapshot.site is not None
    assert (snapshot.site.name, snapshot.remote_access) == ("Home", True)
    assert snapshot.schedules is not None
    assert len(snapshot.schedules.week_plans) == 2
    assert snapshot.summer_ventilation_settings is not None
    assert snapshot.paired_apps is not None
    # The gateway reports its local time, one hour ahead in this example.
    assert snapshot.paired_apps[0].last_active == 1_795_206_000 - 3600
    assert snapshot.action_log is not None
    assert snapshot.action_log[1].timestamp == 1_795_205_940 - 3600
    assert snapshot.update_progress is not None
    assert snapshot.update_progress.up_to_date_device_ids == (7, 8)

    gateway.forget()
    assert not await client.read_gateway_data()
    assert gateway.received == []


async def test_refused_gateway_data_does_not_disturb_the_rest(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway.results[OP.SITE_INFO_REQUEST] = 7
    gateway.unanswered[OP.PAIRED_APPS_REQUEST] = 100
    await client.update()
    await client.read_gateway_data()
    assert client.snapshot.site is None
    assert client.snapshot.paired_apps is None
    assert client.snapshot.remote_access is True
    assert client.snapshot.schedules is not None
    assert client.refused_data == ["site", "users"]
    # Both are requested again later, but not all the time.
    gateway.forget()
    await client.read_gateway_data()
    client._request_data("site")
    await client.read_gateway_data()
    assert gateway.received == []
    gateway.results.clear()
    advance(monkeypatch, 6 * 60)
    await client.read_gateway_data()
    assert client.snapshot.site is not None
    assert client.refused_data == ["users"]


async def test_data_known_before_survives_one_refusal(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await read(client)
    gateway.results[OP.SCHEDULES_REQUEST] = 9
    schedules = client._data["schedules"]
    await client._read_data(schedules)
    assert client.snapshot.schedules is not None
    await client._read_data(schedules)
    assert client.snapshot.schedules is None


async def test_an_unknown_plan_is_looked_up(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await read(client)
    gateway.week_plans[5] = WeekPlan(5, "New", (1,) * 7)
    gateway.week_plan = 5
    advance(monkeypatch, 61)
    await client.update()
    await client.read_gateway_data()
    assert client.snapshot.schedules is not None
    assert client.snapshot.schedules.week_plan(5) is not None


async def test_everything_is_read_again_after_a_restart(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await read(client)
    gateway.results[OP.SITE_INFO_REQUEST] = 7
    await client._read_data(client._data["site"])
    gateway.results.clear()
    history = client.snapshot.action_log
    gateway.restart()
    gateway.system_version += 1
    gateway.forget()
    client._connected(5.0)
    assert not await client.read_gateway_data()
    client._connected(60.0)
    await read(client)
    assert client.refused_data == []
    assert client.snapshot.version.system_version == gateway.system_version
    # The gateway forgot its history, but it is still known here.
    assert client.snapshot.action_log == history


async def test_work_is_announced(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    async with asyncio.timeout(1):
        await client.wait_for_work(60)  # everything is due
    await read(client)
    started = time.monotonic()
    await client.wait_for_work(0.05)
    assert time.monotonic() - started >= 0.04
    waiting = asyncio.create_task(client.wait_for_work(60))
    await asyncio.sleep(0.01)
    gateway.notify(OP.SITE_INFO_NOTIFICATION)
    async with asyncio.timeout(1):
        await waiting


# --- notifications ----------------------------------------------------------


async def test_changes_of_other_clients_are_announced(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    changes: list[int] = []
    client._on_change = lambda: changes.append(1)
    await read(client)

    gateway.week_plans[3] = WeekPlan(3, "Spring", (1,) * 7)
    gateway.notify(OP.SCHEDULES_NOTIFICATION, gateway.schedules())
    assert client.snapshot.schedules is not None
    assert client.snapshot.schedules.week_plan(3) is not None
    assert len(changes) == 1

    gateway.site["name"] = "Cabin"
    gateway.notify(OP.SITE_INFO_NOTIFICATION)
    await client.read_gateway_data()
    assert client.snapshot.site is not None
    assert client.snapshot.site.name == "Cabin"
    assert len(changes) == 2

    entry = ("Phone", 1_795_209_600, "CHANGED_ROOM", ("Office",))
    gateway.notify(OP.ACTION_LOG_NOTIFICATION, gateway.log_entries([entry]))
    assert client.snapshot.action_log is not None
    assert client.snapshot.action_log[1].message == "CHANGED_ROOM"
    assert len(changes) == 3

    gateway.notify(OP.ROOM_VALUE_NOTIFICATION, b"\x08\x03")
    gateway.notify(OP.SCHEDULES_NOTIFICATION, b"\xff")
    assert len(changes) == 5


async def test_the_logged_radio_traffic_causes_no_requests(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    """The gateway logs it once a minute."""
    changes: list[int] = []
    client._on_change = lambda: changes.append(1)
    await read(client)
    gateway.forget()
    for minute in range(1, 6):
        entry = (
            "ComfoRF DUTY CYCLE",
            1_795_206_000 + 60 * minute,
            f"{20 + minute} 24h:30 MAX:61",
            (),
        )
        gateway.history.insert(0, entry)
        gateway.notify(OP.ACTION_LOG_NOTIFICATION, gateway.log_entries([entry]))
        await client.read_gateway_data()
    assert changes == []
    assert gateway.received == []
    log = client.snapshot.action_log
    assert log is not None
    assert [entry.message for entry in log] == ["25 24h:30 MAX:61", "CHANGED_DAYPLAN"]


async def test_the_history_waits_for_the_time_of_the_gateway(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is logged in local time, whose offset has to be known."""
    gateway.unanswered[OP.TIME_REQUEST] = 1
    await client.update()
    await client.read_gateway_data()
    gateway.notify(
        OP.ACTION_LOG_NOTIFICATION, gateway.log_entries([gateway.history[1]])
    )
    assert client.snapshot.action_log is None
    assert client.snapshot.paired_apps is None
    advance(monkeypatch, 6 * 60)
    await client.read_gateway_data()
    entry = next(item for item in client.snapshot.action_log or () if item.params)
    assert entry.timestamp == 1_795_205_940 - 3600
    # A gateway that does not tell its time still has a history.
    other = ConnectBoxClient(HOST, GATEWAY_UUID, APP_UUID, CERTIFICATE)
    gateway.results[OP.TIME_REQUEST] = 1
    await other.update()
    for minutes in (0, 6, 40):
        advance(monkeypatch, minutes * 60)
        await other.read_gateway_data()
    entry = next(item for item in other.snapshot.action_log or () if item.params)
    assert entry.timestamp == 1_795_205_940
    await other.close()


async def test_history_is_not_repeated_after_a_change_of_the_clock(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await read(client)
    before = client.snapshot.action_log
    gateway.clock_offset = 7200
    for name in ("time", "history"):
        client._data[name].due = 0.0
    await client.read_gateway_data()
    assert client.snapshot.action_log == before


# --- operating mode, situation and presence ---------------------------------


async def test_run_mode(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    await client.set_run_mode(RunMode.OFF)
    assert gateway.run_mode == OFF
    assert client.snapshot.run_state.run_mode == OFF
    gateway.ignored.add(OP.SET_RUN_STATE_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_run_mode(RunMode.MANUAL)


async def test_waking_up_happens_once(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    await client.wake(RunMode.MANUAL)
    assert gateway.count(OP.SET_RUN_STATE_REQUEST) == 0
    gateway.run_mode = OFF
    await client.update()
    await asyncio.gather(*(client.wake(RunMode.MANUAL) for _ in range(6)))
    assert gateway.run_mode == MANUAL
    assert gateway.count(OP.SET_RUN_STATE_REQUEST) == 1


async def test_situation(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.set_situation(AWAY)
    assert (gateway.run_mode, gateway.temperature_mode) == (MANUAL, AWAY)
    assert gateway.bodies(OP.SET_RUN_STATE_REQUEST) == [b"\x08\x02\x10\x02"]
    await refused("situation_not_selectable", client.set_situation(ASLEEP))
    gateway.ignored.add(OP.SET_RUN_STATE_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_situation(AWAKE)


async def test_presence_keeps_the_schedule_running(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.set_presence(False)
    assert (gateway.run_mode, gateway.temperature_mode) == (AUTOMATIC, AWAY)
    await client.set_presence(True)
    assert gateway.temperature_mode == AWAKE
    assert gateway.bodies(OP.SET_RUN_STATE_REQUEST) == [
        b"\x08\x01\x10\x02",
        b"\x08\x01\x10\x01",
    ]
    gateway.run_mode = MANUAL
    await refused("presence_needs_schedule", client.set_presence(True))


# --- levels -----------------------------------------------------------------


async def test_level_of_the_active_situation(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    await client.set_level(11, 4)
    assert gateway.room(11).levels == {AWAKE: 4, ASLEEP: 1, AWAY: 1, 3: 0}
    room = client.snapshot.rooms[0]
    assert room.current_level(AWAKE) == 4


async def test_a_unit_may_take_over_the_level_later(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.ignored.add(OP.SET_ROOM_VALUE_REQUEST)
    await client.set_level(11, 4)


async def test_level_of_another_situation(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.set_level(11, 0, ASLEEP)
    assert gateway.room(11).levels[ASLEEP] == 0
    assert gateway.room(11).target == 2
    await refused("situation_not_configured", client.set_level(11, 1, 4))
    gateway.ignored.add(OP.SET_ROOM_VALUE_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_level(11, 3, ASLEEP)


async def test_levels_that_are_not_offered(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await refused("invalid_level", client.set_level(11, 6))
    await refused("room_unavailable", client.set_level(99, 1))
    gateway.unit(7).level_zero = False
    await refused("level_zero_unsupported", client.set_level(11, 0))
    gateway.unit(7).sensors = {1: 210}
    await refused("sensor_board_unavailable", client.set_level(11, 5))
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 0
    # A room that uses sensor operation proves that there is a board.
    gateway.room(11).levels[AWAY] = 5
    await client.set_level(11, 5)
    assert gateway.room(11).levels[AWAKE] == 5


async def test_rooms_are_changed_side_by_side(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.rooms = [
        FakeRoom(number, f"Room {number}", [FakeUnit(number)]) for number in range(1, 7)
    ]
    await client.update()
    gateway.latency = 0.002
    gateway.forget()
    await asyncio.gather(
        *(client.set_level(number, 3) for number in range(1, 7)),
        client.set_level(1, 4, AWAY),
    )
    assert [room.levels[AWAKE] for room in gateway.rooms] == [3] * 6
    # The two changes of the first room did not get into each other's way.
    assert gateway.room(1).levels == {AWAKE: 3, ASLEEP: 1, AWAY: 4, 3: 0}
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 7
    # One command alone reads the rooms before and after its change.
    assert gateway.count(OP.ROOMS_REQUEST) <= 8


# --- boost ------------------------------------------------------------------


async def test_boost(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    gateway.room(11).boost_duration = 30
    before = int(time.time())
    await client.set_boost(11, True)
    assert before + 1800 <= gateway.room(11).boost_until <= time.time() + 1800
    assert client.snapshot.rooms[0].boost_active(time.time())
    # Nothing is written when the room is already in that state.
    await client.set_boost(11, True)
    await client.set_boost(12, False)
    assert gateway.count(OP.SET_ROOM_VALUE_REQUEST) == 1
    await client.set_boost(11, False)
    assert gateway.room(11).boost_until == 0
    assert gateway.count(OP.SET_ROOM_REQUEST) == 0


async def test_boost_is_not_always_offered(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.run_mode = OFF
    await refused("boost_mode_unavailable", client.set_boost(11, True))
    gateway.run_mode = AUTOMATIC
    gateway.room(11).boost_duration = 5
    await refused("boost_duration_unavailable", client.set_boost(11, True))
    gateway.room(11).boost_duration = None
    await refused("boost_unsupported", client.set_boost(11, True))
    gateway.unit(8).variant = 2
    await refused("boost_unsupported", client.set_boost(12, True))
    gateway.room(11).boost_duration = 15
    gateway.ignored.add(OP.SET_ROOM_VALUE_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_boost(11, True)


async def test_a_boost_that_would_last_too_long_is_stopped(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = FakeGateway._handlers[OP.SET_ROOM_VALUE_REQUEST]

    def late(self, connection, body):
        result = write(self, connection, body)
        if self.room(11).boost_until:
            self.room(11).boost_until += 3600
        return result

    monkeypatch.setitem(FakeGateway._handlers, OP.SET_ROOM_VALUE_REQUEST, late)
    with pytest.raises(ProtocolError, match="unexpected boost end"):
        await client.set_boost(11, True)
    assert gateway.room(11).boost_until == 0


async def test_boost_duration(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.set_boost_duration(11, 45)
    assert gateway.room(11).boost_duration == 45
    assert gateway.room(11).name == "Office"
    for minutes in (0, 10, 20, 135, True, 45.0):
        await refused(
            "invalid_boost_duration",
            client.set_boost_duration(11, minutes),  # type: ignore[arg-type]
        )
    await client.set_boost(11, True)
    await refused("boost_active", client.set_boost_duration(11, 30))
    await refused("room_unavailable", client.set_boost_duration(99, 30))
    gateway.ignored.add(OP.SET_ROOM_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_boost_duration(12, 30)


# --- summer ventilation -----------------------------------------------------


async def test_summer_ventilation(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.temperature_mode = AWAY
    await client.set_summer_ventilation(True)
    assert gateway.summer is True
    assert client.snapshot.run_state.summer_ventilation_running(time.time())
    await client.set_summer_ventilation(True)
    assert gateway.bodies(OP.SET_RUN_STATE_REQUEST) == [b"\x08\x01\x10\x02\x18\x01"]
    await client.set_summer_ventilation(False)
    assert gateway.summer is False
    await client.set_summer_ventilation(False)
    assert gateway.count(OP.SET_RUN_STATE_REQUEST) == 2


async def test_summer_ventilation_is_not_always_possible(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.summer_settings = (False, 8)
    await refused("summer_disabled", client.set_summer_ventilation(True))
    gateway.summer_settings = (True, 0)
    await refused("summer_duration_unavailable", client.set_summer_ventilation(True))
    gateway.summer_settings = None
    await refused("summer_disabled", client.set_summer_ventilation(True))
    gateway.summer_settings = (True, 8)
    gateway.run_mode = OFF
    await refused("summer_mode_unavailable", client.set_summer_ventilation(True))
    gateway.run_mode = AUTOMATIC
    gateway.temperature_mode = 3
    await refused("situation_unavailable", client.set_summer_ventilation(True))
    gateway.temperature_mode = AWAKE
    gateway.unit(8).summer_available = False
    await refused("summer_not_supported", client.set_summer_ventilation(True))
    assert gateway.count(OP.SET_RUN_STATE_REQUEST) == 0


async def test_summer_settings(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    await client.set_summer_configuration(duration_hours=5)
    assert gateway.summer_settings == (True, 5)
    await client.set_summer_configuration(enabled=False)
    assert gateway.summer_settings == (False, 5)
    await client.set_summer_configuration(enabled=False)
    assert gateway.count(OP.SET_SUMMER_VENTILATION_REQUEST) == 2
    settings = client.snapshot.summer_ventilation_settings
    assert settings is not None
    assert (settings.enabled, settings.duration_hours) == (False, 5)

    await refused("invalid_summer_configuration", client.set_summer_configuration())
    for hours in (0, 25, True):
        await refused(
            "invalid_summer_duration",
            client.set_summer_configuration(duration_hours=hours),
        )
    gateway.summer = True
    gateway.summer_end = int(time.time()) + 60
    await refused("summer_running", client.set_summer_configuration(enabled=True))
    gateway.summer_settings = None
    await refused(
        "summer_settings_unavailable", client.set_summer_configuration(enabled=True)
    )


# --- rooms and units --------------------------------------------------------


async def test_room_name_and_type(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.set_room_settings(11, name="Study")
    await client.set_room_settings(11, room_type=9)
    assert (gateway.room(11).name, gateway.room(11).room_type) == ("Study", 9)
    gateway.ignored.add(OP.SET_ROOM_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_room_settings(11, name="Den")


async def test_filter_reset(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    gateway.unit(7).filter_warning = True
    await refused("device_unavailable", client.reset_filter_timer(7))
    await client.update()
    await refused("filter_runtime_unavailable", client.reset_filter_timer(7))
    await read(client)
    gateway.forget()
    await client.reset_filter_timer(7)
    assert gateway.unit(7).values[FILTER_RUNTIME.value_id] == b"\0\0"
    assert gateway.unit(7).filter_warning is False
    assert gateway.asked(8) == []
    unit = client.snapshot.unit(7)
    assert unit is not None
    assert FILTER_RUNTIME.value(unit.device) == 0

    gateway.unit(8).readonly.add(FILTER_RUNTIME.value_id)
    with pytest.raises(ProtocolError):
        await client.reset_filter_timer(8)
    gateway.unit(8).variant = 2
    await client.update()
    await refused("filter_reset_unsupported", client.reset_filter_timer(8))


async def test_summer_role(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await read(client)
    await client.set_summer_ventilation_role(7, 2)
    assert gateway.unit(7).values[SUMMER_VENTILATION_ROLE.value_id] == b"\x02"
    # The key is sent back as the gateway reported it.
    assert gateway.bodies(OP.SET_DEVICE_PROPERTIES_REQUEST)[0].hex() == (
        "080210071a130a0e081e100118808840202628003 00b120102".replace(" ", "")
    )
    await refused("invalid_summer_role", client.set_summer_ventilation_role(7, 3))
    await refused("device_unavailable", client.set_summer_ventilation_role(99, 1))
    gateway.unit(8).readonly.add(SUMMER_VENTILATION_ROLE.value_id)
    with pytest.raises(ProtocolError):
        await client.set_summer_ventilation_role(8, 0)
    gateway.summer = True
    await refused(
        "summer_role_interval_active", client.set_summer_ventilation_role(7, 0)
    )


async def test_level_one_runtime(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    await refused("level_one_runtime_unavailable", client.set_level_one_runtime(7, 30))
    await read(client)
    await client.set_level_one_runtime(7, 30)
    assert gateway.unit(7).values[LEVEL_ONE_RUNTIME.value_id] == b"\x1e"
    for minutes in (0, 20, True, 75):
        await refused(
            "invalid_level_one_runtime", client.set_level_one_runtime(7, minutes)
        )


@pytest.mark.parametrize("blocking", [False, True])
async def test_only_the_written_value_has_to_be_read_back(
    gateway: FakeGateway, client: ConnectBoxClient, blocking: bool
) -> None:
    """Some units refuse single values; their settings can be changed as well."""
    unit = gateway.unit(7)
    unit.refused[BATH_FUNCTION.value_id] = 2
    gateway.blocking = blocking
    await read(client)
    gateway.forget()
    await client.set_summer_ventilation_role(7, 2)
    assert unit.values[SUMMER_VENTILATION_ROLE.value_id] == b"\x02"
    assert BATH_FUNCTION.value_id not in gateway.asked(7)
    # Not known to be refused yet.
    unit.refused[FILTER_REMAINING.value_id] = 2
    await client.reset_filter_timer(7)
    assert unit.values[FILTER_RUNTIME.value_id] == b"\0\0"
    assert gateway.asked(7)[-1] == FILTER_REMAINING.value_id
    await client.set_level_one_runtime(7, 60)


async def test_a_refused_read_back_fails_the_command(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    """The change was made, so this is not told as a refused command."""
    await read(client)
    gateway.blocking = True
    gateway.unit(7).silent = True
    with pytest.raises(NoResponseError):
        await client.set_level_one_runtime(7, 30)
    assert gateway.unit(7).values[LEVEL_ONE_RUNTIME.value_id] == b"\x1e"
    gateway.unit(7).silent = False
    await client.set_level_one_runtime(7, 60)


# --- schedules and absence --------------------------------------------------


async def test_active_week_plan(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await read(client)
    await client.set_active_week_plan(2)
    assert client.snapshot.run_state.week_plan == 2
    await refused("week_plan_unknown", client.set_active_week_plan(7))


async def test_absence(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    start = int(time.time()) + 3600
    await refused("absence_period_missing", client.set_absence(True))
    await refused("absence_period_invalid", client.set_absence(True, start, start))
    await refused("absence_period_past", client.set_absence(True, 1000, 2000))
    await client.set_absence(True, start, start + 86400)
    assert gateway.absence == (1, start, start + 86400)
    await client.set_absence(True, end=start + 7200)
    assert gateway.absence == (1, start, start + 7200)
    # The reported period is sent back with mode 0.
    await client.set_absence(False)
    assert gateway.absence == (0, start, start + 7200)


async def test_day_plan_is_changed_under_its_lock(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.forget()
    boost = ScheduledFunction(420, 2, 20, 11)
    plan = DayPlan(1, "Weekday", ((480, 0), (0, 1), (1290, 1)), (boost,))
    assert await client.save_day_plan(plan) == 1
    assert gateway.day_plans[1].slots == ((0, 1), (480, 0), (1290, 1))
    assert gateway.day_plans[1].functions == (boost,)
    assert [operation for operation, _body in gateway.received[:4]] == [
        OP.LOCK_DAY_PLAN_REQUEST,
        OP.SET_DAY_PLAN_REQUEST,
        OP.RELEASE_DAY_PLAN_REQUEST,
        OP.SCHEDULES_REQUEST,
    ]


async def test_new_day_plan(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    assert await client.save_day_plan(DayPlan(0, "Short", ((0, 1), (420, 0)))) == 3
    assert gateway.count(OP.LOCK_DAY_PLAN_REQUEST) == 0
    # Functions are only accepted with a change.
    boost = ScheduledFunction(390, 2, 15, 11)
    assert await client.save_day_plan(DayPlan(0, "Boost", ((0, 1),), (boost,))) == 4
    assert gateway.day_plans[4].functions == (boost,)
    assert gateway.count(OP.LOCK_DAY_PLAN_REQUEST) == 1
    assert client.snapshot.schedules is not None
    assert client.snapshot.schedules.day_plan(4) is not None


async def test_day_plan_that_is_not_stored(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.ignored.add(OP.SET_DAY_PLAN_REQUEST)
    with pytest.raises(ProtocolError):
        await client.save_day_plan(DayPlan(1, "Weekday", ((0, 0),)))
    assert gateway.count(OP.RELEASE_DAY_PLAN_REQUEST) == 1
    gateway.locked = True
    await refused("plan_locked", client.save_day_plan(DayPlan(1, "Weekday", ((0, 0),))))
    gateway.locked = False
    await refused("plan_unknown", client.save_day_plan(DayPlan(9, "Lost", ((0, 0),))))


async def test_a_lock_that_is_not_released_ends_the_connection(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.results[OP.RELEASE_DAY_PLAN_REQUEST] = 2
    await client.save_day_plan(DayPlan(1, "Weekday", ((0, 0),)))
    assert gateway.connects == 2


async def test_week_plans(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    assert await client.save_week_plan(WeekPlan(0, "Test", (2,) * 7)) == 3
    assert await client.save_week_plan(WeekPlan(3, "Test 2", (1,) + (2,) * 6)) == 3
    assert gateway.week_plans[3].days[0] == 1
    await client.remove_plan(3, week=True)
    assert 3 not in gateway.week_plans
    assert client.snapshot.schedules is not None
    assert client.snapshot.schedules.week_plan(3) is None
    # Still used by a weekly schedule.
    with pytest.raises(GatewayResponseError):
        await client.remove_plan(1, week=False)
    assert gateway.count(OP.RELEASE_DAY_PLAN_REQUEST) == 1


# --- settings of the ConnectBox ---------------------------------------------


async def test_site_is_changed_under_its_lock(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.forget()
    await client.set_site_info(name="Cabin")
    assert gateway.site == {"name": "Cabin", "language": 2}
    assert [operation for operation, _body in gateway.received] == [
        OP.LOCK_SITE_REQUEST,
        OP.SITE_INFO_REQUEST,
        OP.SET_SITE_INFO_REQUEST,
        OP.RELEASE_SITE_REQUEST,
        OP.SITE_INFO_REQUEST,
    ]
    await client.set_site_info(language=1)
    assert gateway.site == {"name": "Cabin", "language": 1}
    gateway.locked = True
    await refused("site_locked", client.set_site_info(name="Boat"))
    gateway.locked = False
    gateway.ignored.add(OP.SET_SITE_INFO_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_site_info(name="Boat")


async def test_remote_access(gateway: FakeGateway, client: ConnectBoxClient) -> None:
    await client.update()
    await client.set_remote_access(False)
    assert gateway.remote_access is False
    assert client.snapshot.remote_access is False
    gateway.ignored.add(OP.SET_REMOTE_ACCESS_REQUEST)
    with pytest.raises(ProtocolError):
        await client.set_remote_access(True)


# --- firmware ---------------------------------------------------------------


def package() -> FirmwarePackage:
    """Return a package whose contents were checked before."""
    return FirmwarePackage(Path("Gateway-9.9.9.fw"), (9, 9, 9), bytes(range(256)) * 4)


async def test_firmware_is_sent_in_blocks(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    progress: list[tuple[int, int]] = []
    await client.upload_firmware(
        package(), lambda done, total: progress.append((done, total))
    )
    assert gateway.firmware_installed == package().data
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert gateway.count(OP.UPGRADE_REQUEST) == 5
    # The gateway restarts, so the connection is given up.
    assert not gateway.connections


async def test_nothing_disturbs_an_upload(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.latency = 0.002
    gateway.forget()
    upload = asyncio.create_task(client.upload_firmware(package(), lambda *_: None))
    await asyncio.sleep(0.003)
    await client.update()
    await upload
    assert {operation for operation, _body in gateway.received[:5]} == {
        OP.UPGRADE_REQUEST
    }


async def test_a_failed_upload_is_aborted(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = FakeGateway._handlers[OP.UPGRADE_REQUEST]

    def damaged(self, connection, body):
        if len(self.firmware) >= 512 and body[:2] == b"\x08\x01":
            self.results[OP.UPGRADE_REQUEST] = 2
        return write(self, connection, body)

    monkeypatch.setitem(FakeGateway._handlers, OP.UPGRADE_REQUEST, damaged)
    with pytest.raises(GatewayResponseError):
        await client.upload_firmware(package(), lambda *_: None)
    assert gateway.bodies(OP.UPGRADE_REQUEST)[-1] == b"\x08\x03"
    assert gateway.firmware_installed is None


async def test_the_upload_of_another_app_is_not_disturbed(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.locked = True
    await refused(
        "firmware_update_locked", client.upload_firmware(package(), lambda *_: None)
    )
    assert gateway.count(OP.UPGRADE_REQUEST) == 1


async def test_a_running_update_is_watched_closely(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.updating = (7, 8)
    await read(client)
    assert client._data["update"].interval == reader_module.UPDATE_RUNNING_INTERVAL
    progress = client.snapshot.update_progress
    assert progress is not None
    assert (progress.updating_device_id, progress.queued_device_ids) == (7, (8,))


# --- faults of the connection -----------------------------------------------


async def test_a_command_waits_for_a_gateway_that_refuses_connections(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.drop_connections()
    gateway.refuse_connections = 3
    await client.set_run_mode(RunMode.OFF)
    assert gateway.run_mode == OFF


async def test_a_lost_answer_is_requested_again(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.unanswered[OP.SET_RUN_STATE_REQUEST] = 1
    gateway.unanswered[OP.RUN_STATE_REQUEST] = 1
    await client.set_run_mode(RunMode.OFF)
    assert gateway.run_mode == OFF


async def test_a_command_without_a_gateway_fails(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.offline = True
    gateway.drop_connections()
    with pytest.raises(TransportError):
        await client.set_run_mode(RunMode.OFF)


async def test_a_unit_that_refuses_does_not_get_in_the_way_of_commands(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    """A refused value blocks its connection, which must not hit a command."""
    await client.update()
    gateway.blocking = True
    gateway.latency = 0.001
    for unit in (gateway.unit(7), gateway.unit(8)):
        unit.refused = dict.fromkeys(unit.values, 2)
    reads = asyncio.create_task(client.read_telemetry())
    modes = [RunMode.OFF, RunMode.AUTOMATIC] * 10
    for mode in modes:
        await client.set_run_mode(mode)
        assert gateway.run_mode == mode
    assert not await reads
    assert client.telemetry.statistics.refusals == 6


async def test_a_connection_that_refuses_everything_is_replaced(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    await client.update()
    gateway.connections[0].blocked = True
    await client.update()
    gateway.connections[0].blocked = True
    await client.set_run_mode(RunMode.OFF)
    assert gateway.run_mode == OFF
    assert gateway.connects == 3


async def test_a_change_that_cannot_be_read_back(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.update()
    write = FakeGateway._handlers[OP.SET_RUN_STATE_REQUEST]

    def last(self, connection, body):
        self.refuse_connections = 1000
        self.results = dict.fromkeys((OP.RUN_STATE_REQUEST, OP.ROOMS_REQUEST), 0)
        asyncio.get_running_loop().call_later(0.001, self.drop_connections)
        return write(self, connection, body)

    monkeypatch.setitem(FakeGateway._handlers, OP.SET_RUN_STATE_REQUEST, last)
    gateway.latency = 0.005
    with pytest.raises(NoResponseError):
        await client.set_run_mode(RunMode.OFF)


async def test_a_written_value_that_cannot_be_read_back(
    gateway: FakeGateway, client: ConnectBoxClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unit may have taken it over, so this is not told as unreachable."""
    await read(client)
    write = FakeGateway._handlers[OP.SET_DEVICE_PROPERTIES_REQUEST]

    def last(self, connection, body):
        self.refuse_connections = 1000
        asyncio.get_running_loop().call_later(0.001, self.drop_connections)
        return write(self, connection, body)

    monkeypatch.setitem(FakeGateway._handlers, OP.SET_DEVICE_PROPERTIES_REQUEST, last)
    gateway.latency = 0.005
    with pytest.raises(NoResponseError):
        await client.set_level_one_runtime(7, 30)
    assert gateway.unit(7).values[LEVEL_ONE_RUNTIME.value_id] == b"\x1e"


async def test_a_changed_certificate_is_reported_as_such(
    gateway: FakeGateway, client: ConnectBoxClient
) -> None:
    gateway.certificate = "b" * 64
    with pytest.raises(CertificateMismatchError):
        await client.update()
    with pytest.raises(CertificateMismatchError):
        await client.set_run_mode(RunMode.OFF)


# --- pairing ----------------------------------------------------------------


async def test_pairing(gateway: FakeGateway, fast: None) -> None:
    pairing = await pair(HOST, GATEWAY_UUID, timeout=1, nickname="Test")
    assert pairing.app_id == 3
    assert pairing.certificate_sha256 == gateway.certificate
    assert gateway.apps[-1][1] == "Test"
    assert not gateway.connections


async def test_pairing_needs_the_button(gateway: FakeGateway, fast: None) -> None:
    gateway.button_pressed = False
    with pytest.raises(PairingError):
        await pair(HOST, GATEWAY_UUID, timeout=0.05)
    gateway.offline = True
    with pytest.raises(PairingError):
        await pair(HOST, GATEWAY_UUID, timeout=0.05)


async def test_identity_check(gateway: FakeGateway, fast: None) -> None:
    gateway.unpaired = True
    await check_gateway_identity(HOST, GATEWAY_UUID)
    assert gateway.count(OP.VERSION_REQUEST) == 1
    gateway.offline = True
    with pytest.raises(TransportError):
        await check_gateway_identity(HOST, GATEWAY_UUID)
