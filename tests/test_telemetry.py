"""Which values are requested from the units by radio, and when."""

from __future__ import annotations

import logging
import random
from collections.abc import AsyncIterator

import pytest

from custom_components.zehnder_connectbox.api import telemetry as module
from custom_components.zehnder_connectbox.api.client import ConnectBoxClient
from custom_components.zehnder_connectbox.api.errors import TransportError
from custom_components.zehnder_connectbox.api.models import Unit
from custom_components.zehnder_connectbox.api.profiles import (
    COMFOAIR_70,
    COMFOSPOT_50,
    EXHAUST_FAN_SPEED,
    EXTRACT_AIR_TEMPERATURE,
    FILTER_REMAINING,
    SUPPLY_FAN_SPEED,
    extract_air_temperature,
)
from custom_components.zehnder_connectbox.api.protocol import OperationType

from .conftest import HOST
from .fake_gateway import (
    APP_UUID,
    CERTIFICATE,
    COMFOAIR_70_VALUES,
    GATEWAY_UUID,
    FakeGateway,
    FakeRoom,
    FakeUnit,
    values_per_unit,
)

ALL_VALUES = {spec.value_id for spec in COMFOSPOT_50.values}
LIVE_VALUES = {spec.value_id for spec in COMFOSPOT_50.live}
EXTRACT_AIR = EXTRACT_AIR_TEMPERATURE.value_id
MINUTE = 60.0
HOUR = 60 * MINUTE
LOOK_INTERVAL = 50.0


class System:
    """A client whose radio traffic runs on a clock of its own."""

    def __init__(self, gateway: FakeGateway, client: ConnectBoxClient) -> None:
        self.gateway = gateway
        self.client = client
        self.now = 1000.0
        client.telemetry._clock = lambda: self.now
        gateway.clock = lambda: self.now

    async def step(self) -> bool:
        """Read the state, request what is due and read the state again."""
        await self.client.update()
        accepted = await self.client.read_telemetry()
        await self.client.update()
        return accepted

    async def run(self, seconds: float) -> None:
        """Let time pass; whatever becomes due is requested right away."""
        end = self.now + seconds
        while self.now < end:
            wait = min(self.client.telemetry.next_due() or 0.0, end - self.now)
            waiting = any(
                value.waiting_since is not None
                for unit in self.client.telemetry.units.values()
                for value in unit.values.values()
            )
            if waiting and wait > LOOK_INTERVAL:
                # The state is read often, so the time a unit takes is known.
                self.now += LOOK_INTERVAL
                await self.client.update()
            else:
                self.now += wait
                await self.step()
        await self.client.update()

    def unit(self, device_id: int) -> Unit:
        """Return the shown state of a unit."""
        unit = self.client.snapshot.unit(device_id)
        assert unit is not None
        return unit

    def responding(self, device_id: int) -> bool | None:
        """Return whether a unit counts as answering."""
        key = self.unit(device_id).device.key
        return self.client.telemetry.units[key].responding


@pytest.fixture
async def system(gateway: FakeGateway, fast: None) -> AsyncIterator[System]:
    """Provide a system of two units that has not been read yet."""
    client = ConnectBoxClient(HOST, GATEWAY_UUID, APP_UUID, CERTIFICATE)
    yield System(gateway, client)
    await client.close()


# --- the usual schedule -----------------------------------------------------


async def test_everything_is_read_once_then_only_live_values(system: System) -> None:
    gateway = system.gateway
    await system.step()
    for device_id in (7, 8):
        assert sorted(gateway.asked(device_id)) == sorted(ALL_VALUES)
        assert system.responding(device_id) is True

    gateway.forget()
    await system.run(MINUTE)
    assert gateway.radio == []
    await system.run(MINUTE)
    assert sorted(gateway.asked(7)) == sorted(LIVE_VALUES)
    gateway.forget()
    await system.run(58 * MINUTE)
    assert set(gateway.asked(7)) == ALL_VALUES
    assert gateway.asked(7).count(FILTER_REMAINING.value_id) == 1


async def test_six_units_use_little_of_the_radio_time(
    gateway: FakeGateway, system: System
) -> None:
    gateway.rooms = [
        FakeRoom(number, f"Room {number}", [FakeUnit(number)]) for number in range(1, 7)
    ]
    await system.step()
    gateway.forget()
    await system.run(6 * HOUR)
    per_minute = len(gateway.radio) / (6 * 60)
    # Version 0.4.0 requested 44 and version 0.4.1 even 59 for four units.
    assert 16 < per_minute < 17.5
    assert len(set(values_per_unit(gateway).values())) == 1


async def test_the_interval_can_be_changed(system: System) -> None:
    system.client.telemetry.live_interval = 10 * MINUTE
    await system.step()
    system.gateway.forget()
    await system.run(30 * MINUTE)
    assert system.gateway.asked(7).count(EXTRACT_AIR) == 3
    # The values stay fit for use until the third request in a row is missing.
    system.gateway.unit(7).silent = True
    await system.run(29 * MINUTE)
    assert extract_air_temperature(system.unit(7).device) == 21.3
    await system.run(5 * MINUTE)
    assert extract_air_temperature(system.unit(7).device) is None


async def test_a_comfoair_70_is_only_asked_for_verified_values(
    gateway: FakeGateway, system: System
) -> None:
    gateway.rooms[0].units = [FakeUnit(7, variant=2, values=dict(COMFOAIR_70_VALUES))]
    gateway.rooms[1].units = [FakeUnit(8, variant=9)]
    await system.step()
    assert set(gateway.asked(7)) == {spec.value_id for spec in COMFOAIR_70.values}
    assert gateway.asked(8) == []


async def test_new_and_removed_units(gateway: FakeGateway, system: System) -> None:
    await system.step()
    gateway.rooms.append(FakeRoom(13, "Kitchen", [FakeUnit(9)]))
    gateway.rooms[0].units.clear()
    gateway.forget()
    await system.step()
    assert set(gateway.asked(9)) == ALL_VALUES
    assert system.client.snapshot.unit(7) is None
    assert len(system.client.telemetry.units) == 2


async def test_fan_speeds_are_read_soon_after_a_change(system: System) -> None:
    await system.step()
    system.gateway.forget()
    system.gateway.room(11).target = 4
    system.gateway.unit(7).values[EXHAUST_FAN_SPEED.value_id] = b"\x00\x08"
    await system.client.update()
    await system.run(21)
    assert set(system.gateway.asked(7)) == {(38, 0, 3), (38, 1, 3), (38, 0, 5)}
    assert system.gateway.asked(8) == []
    assert EXHAUST_FAN_SPEED.value(system.unit(7).device) == 2048


async def test_the_error_log_is_read_after_a_new_fault(system: System) -> None:
    await system.step()
    system.gateway.forget()
    system.gateway.unit(8).errors = (42,)
    await system.client.update()
    await system.step()
    assert {class_id for class_id, _instance, _number in system.gateway.asked(8)} == {
        37
    }
    assert system.gateway.asked(7) == []


# --- values that are refused ------------------------------------------------


@pytest.mark.parametrize("blocking", [False, True])
async def test_a_refused_value_does_not_hide_the_others(
    system: System, blocking: bool
) -> None:
    gateway = system.gateway
    gateway.blocking = blocking
    unit = gateway.unit(7)
    unit.refused = {EXTRACT_AIR: 2, (39, 0, 1): 7}
    await system.step()
    assert set(unit.reported) == ALL_VALUES - unit.refused.keys()
    assert set(gateway.unit(8).reported) == ALL_VALUES

    shown = system.unit(7).device
    assert system.responding(7) is True
    assert SUPPLY_FAN_SPEED.value(shown) == 1060
    assert extract_air_temperature(shown) is None

    # Both are tried again, first soon and then less and less often. The unit
    # does not have the other one at all.
    gateway.forget()
    await system.run(24 * HOUR)
    assert system.unit(7).device.missing_values == (EXTRACT_AIR,)
    assert system.unit(7).device.complete is False
    assert system.unit(8).device.complete is True
    asked = gateway.asked(7)
    assert asked.count(EXTRACT_AIR) in range(5, 8)
    assert asked.count(SUPPLY_FAN_SPEED.value_id) == 24 * 30

    unit.refused.clear()
    await system.run(6 * HOUR)
    assert extract_air_temperature(system.unit(7).device) == 21.3
    assert system.unit(7).device.missing_values == ()
    assert system.unit(7).device.complete is True


async def test_a_value_the_unit_does_not_have_is_not_missing(system: System) -> None:
    system.gateway.unit(7).refused = {EXTRACT_AIR: 7}
    await system.step()
    assert system.unit(7).device.complete is True
    await system.run(HOUR)
    assert system.unit(7).device.missing_values == ()
    assert system.unit(7).device.complete is True


async def test_a_weak_radio_link_does_not_hide_the_values_for_long(
    system: System,
) -> None:
    """Every third request fails, now this value and now that one."""
    gateway = system.gateway
    unit = gateway.unit(7)
    chance = random.Random(4)
    fetch = gateway._property
    shown = 0

    def unreliable(connection, body):
        unit.silent = chance.random() < 1 / 3
        return fetch(connection, body)

    handlers = {**gateway._handlers}
    handlers[OperationType.DEVICE_PROPERTIES_REQUEST] = lambda _self, *args: unreliable(
        *args
    )
    gateway._handlers = handlers  # type: ignore[misc]
    await system.run(HOUR)
    gateway.forget()
    for _ in range(12 * 60):
        await system.run(MINUTE)
        shown += extract_air_temperature(system.unit(7).device) is not None
    assert shown > 0.85 * 12 * 60
    assert len(gateway.asked(7)) < 1.5 * len(gateway.asked(8))


async def test_a_silent_unit_is_also_asked_for_what_it_refused(
    system: System,
) -> None:
    """It may answer again, but not the values it answered last."""
    gateway = system.gateway
    unit = gateway.unit(7)
    good = (38, 0, 16)
    unit.reported = {good: b"\x10\x00"}
    unit.refused = dict.fromkeys(ALL_VALUES - {good}, 2)
    await system.run(24 * HOUR)
    assert system.responding(7) is True
    unit.refused = {good: 2}
    await system.run(12 * HOUR)
    assert system.responding(7) is True
    assert extract_air_temperature(system.unit(7).device) == 21.3


@pytest.mark.parametrize("reported_before", [False, True])
@pytest.mark.parametrize("blocking", [False, True])
async def test_a_unit_that_answers_only_a_few_values(
    system: System,
    caplog: pytest.LogCaptureFixture,
    blocking: bool,
    reported_before: bool,
) -> None:
    gateway = system.gateway
    gateway.blocking = blocking
    answered = {(38, 0, 10), (38, 0, 16)}
    unit = gateway.unit(7)
    unit.refused = dict.fromkeys(ALL_VALUES - answered, 2)
    if reported_before:
        # These are requested first, so the unit answers in the first round.
        unit.reported = dict.fromkeys(answered, b"\x01\x00")
    await system.step()
    assert set(gateway.unit(8).reported) == ALL_VALUES
    assert system.responding(7) is (True if reported_before else None)
    await system.run(20 * MINUTE)
    assert unit.reported == {item: unit.values[item] for item in answered}
    assert system.responding(7) is True
    gateway.forget()
    await system.run(24 * HOUR)
    assert system.responding(7) is True
    assert set(system.unit(7).device.missing_values) == ALL_VALUES - answered
    assert len(gateway.asked(7)) < 20 * 7 + 2 * 24 * 2
    assert gateway.asked(8).count(EXTRACT_AIR) == 24 * 30
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


async def test_only_a_few_refusals_are_risked_at_a_time(system: System) -> None:
    """Every one of them costs a new connection."""
    gateway = system.gateway
    gateway.blocking = True
    unit = gateway.unit(7)
    unit.refused = {value_id: 2 for value_id in unit.values if value_id[0] != 38}
    connects = gateway.connects
    await system.step()
    # Whatever the unit answers is not held up by the others.
    assert set(unit.reported) >= LIVE_VALUES - unit.refused.keys()
    for _ in range(12):
        assert gateway.connects - connects <= 4
        connects = gateway.connects
        await system.run(MINUTE)
    assert set(unit.reported) == ALL_VALUES - unit.refused.keys()


async def test_requests_that_end_with_the_connection(system: System) -> None:
    """A value that is never answered costs time only once in a while."""
    gateway = system.gateway
    await system.step()
    gateway.forget()
    unit = gateway.unit(7)

    def swallow(connection, operation, body, answer=gateway.answer):
        result = answer(connection, operation, body)
        if gateway.radio and gateway.radio[-1] == (7, EXTRACT_AIR):
            return None if operation == 346 else result
        return result

    gateway.answer = swallow  # type: ignore[method-assign]
    await system.run(20 * MINUTE)
    assert gateway.asked(7).count(EXTRACT_AIR) in (3, 4, 5)
    assert gateway.asked(7).count(SUPPLY_FAN_SPEED.value_id) == 10
    assert gateway.asked(8).count(EXTRACT_AIR) == 10
    assert unit.reported


# --- values that arrive late or never ---------------------------------------


async def test_values_that_arrive_late(system: System) -> None:
    """With a weak radio link, a value takes longer than the next request."""
    gateway = system.gateway
    gateway.unit(7).delay = 2.5 * MINUTE
    await system.step()
    assert system.responding(7) is None
    assert system.unit(7).device.complete is None
    assert system.unit(8).device.complete is True
    assert SUPPLY_FAN_SPEED.value(system.unit(7).device) is None
    await system.run(3 * MINUTE)
    assert system.unit(7).device.complete is True

    gateway.forget()
    for minute in range(3 * 60):
        gateway.unit(7).values[SUPPLY_FAN_SPEED.value_id] = (1000 + minute).to_bytes(
            2, "little"
        )
        await system.run(MINUTE)
        shown = SUPPLY_FAN_SPEED.value(system.unit(7).device)
        assert shown is not None
        assert minute < 7 or shown >= 1000 + minute - 7
        assert system.unit(7).device.complete is True
    # They are not requested more often than those of the other unit.
    assert len(gateway.asked(7)) == len(gateway.asked(8))


async def test_a_confirmed_request_is_no_answer(
    system: System, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = system.gateway
    unit = gateway.unit(7)
    unit.reported = {FILTER_REMAINING.value_id: b"\x10\x00"}
    unit.unheard = ALL_VALUES
    await system.step()
    # The gateway drops the old value as soon as it is asked for a new one.
    assert FILTER_REMAINING.value(system.unit(7).device) is None
    assert system.responding(7) is None
    await system.run(11 * MINUTE)
    assert system.responding(7) is False
    assert system.unit(7).device.complete is False
    assert set(system.unit(7).device.missing_values) == ALL_VALUES
    gateway.forget()
    await system.run(24 * HOUR)
    assert len(gateway.asked(7)) < 24 * 4 * 3 * 1.2 + 10
    assert set(gateway.asked(7)) == ALL_VALUES
    assert gateway.asked(8).count(EXTRACT_AIR) == 24 * 30
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "nothing arrives" in warnings[0].getMessage()

    unit.unheard = set()
    await system.run(16 * MINUTE)
    assert system.unit(7).device.complete is True
    assert set(unit.reported) == ALL_VALUES


async def test_a_unit_that_falls_silent_often_is_named_once(
    system: System, caplog: pytest.LogCaptureFixture
) -> None:
    """Only one of its values arrives, and only now and then."""
    gateway = system.gateway
    unit = gateway.unit(7)
    unit.refused = dict.fromkeys(ALL_VALUES - {EXTRACT_AIR}, 2)
    changes = 0
    for hour in range(24):
        unit.unheard = {EXTRACT_AIR} if hour % 2 else set()
        before = system.responding(7) if system.client.telemetry.units else None
        await system.run(HOUR)
        changes += system.responding(7) is not before
        if hour:
            assert system.unit(7).device.complete is False
    assert changes > 10
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    assert len(warnings) == 1


@pytest.mark.parametrize("known", [False, True])
async def test_a_single_value_that_does_not_arrive(system: System, known: bool) -> None:
    gateway = system.gateway
    unit = gateway.unit(7)
    if known:
        await system.step()
        assert system.unit(7).device.complete is True
    unit.unheard = {EXTRACT_AIR}
    await system.run(16 * MINUTE)
    assert system.responding(7) is True
    assert system.unit(7).device.missing_values == (EXTRACT_AIR,)
    assert extract_air_temperature(system.unit(7).device) is None
    gateway.forget()
    await system.run(24 * HOUR)
    # Often if the unit sent it before, for its radio link may only be weak. A
    # value that is requested alone takes two requests.
    assert gateway.asked(7).count(EXTRACT_AIR) in (
        range(250, 580) if known else range(4, 12)
    )
    assert gateway.asked(7).count(SUPPLY_FAN_SPEED.value_id) in range(720, 740)
    unit.unheard = set()
    await system.run(7 * HOUR)
    assert system.unit(7).device.complete is True
    gateway.forget()
    await system.run(HOUR)
    assert gateway.asked(7).count(EXTRACT_AIR) == 30


async def test_an_outage_does_not_count_as_silence(system: System) -> None:
    gateway = system.gateway
    unit = gateway.unit(7)
    await system.step()
    unit.unheard = ALL_VALUES
    system.now += 2 * MINUTE
    await system.step()
    system.now += 30 * MINUTE
    await system.client.update()
    assert system.unit(7).device.missing_values == ()
    assert system.responding(7) is True
    await system.run(11 * MINUTE)
    assert system.responding(7) is False


# --- units that do not answer -----------------------------------------------


@pytest.mark.parametrize("blocking", [False, True])
@pytest.mark.parametrize("silent", [7, 8])
async def test_a_silent_unit_does_not_hold_up_the_others(
    system: System, caplog: pytest.LogCaptureFixture, silent: int, blocking: bool
) -> None:
    gateway = system.gateway
    gateway.blocking = blocking
    other = 15 - silent
    gateway.unit(silent).silent = True
    await system.step()
    assert set(gateway.unit(other).reported) == ALL_VALUES
    # One failure can also be a lost connection.
    assert system.responding(silent) is None

    gateway.forget()
    await system.run(24 * HOUR)
    assert system.responding(silent) is False
    assert system.responding(other) is True
    assert gateway.asked(other).count(EXTRACT_AIR) == 24 * 30
    # Asked every quarter of an hour for a few values, others each time.
    assert len(gateway.asked(silent)) < 24 * 4 * 3 * 1.2 + 10
    assert set(gateway.asked(silent)) == ALL_VALUES
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "does not answer" in warnings[0].getMessage()


async def test_a_unit_that_answers_again_is_read_completely(system: System) -> None:
    gateway = system.gateway
    unit = gateway.unit(7)
    unit.silent = True
    await system.step()
    await system.run(HOUR)
    assert unit.reported == {}
    unit.silent = False
    gateway.forget()
    await system.run(15 * MINUTE)
    assert set(unit.reported) == ALL_VALUES
    assert system.responding(7) is True
    assert extract_air_temperature(system.unit(7).device) == 21.3


async def test_all_units_silent(system: System) -> None:
    for device_id in (7, 8):
        system.gateway.unit(device_id).silent = True
    assert not await system.step()
    await system.run(HOUR)
    assert system.responding(7) is False
    system.gateway.unit(8).silent = False
    await system.run(15 * MINUTE)
    assert system.responding(8) is True


async def test_a_restart_of_the_gateway_cuts_the_pauses_short(system: System) -> None:
    gateway = system.gateway
    gateway.unit(7).silent = True
    gateway.unit(8).refused = {EXTRACT_AIR: 2}
    await system.step()
    await system.run(24 * HOUR)
    gateway.unit(7).silent = False
    gateway.unit(8).refused.clear()
    gateway.restart()
    system.client._connected(50.0)
    # What the gateway forgot is still shown and requested when it is due.
    await system.client.update()
    assert FILTER_REMAINING.value(system.unit(8).device) == 120
    gateway.forget()
    await system.step()
    assert set(gateway.unit(7).reported) == ALL_VALUES
    assert EXTRACT_AIR in gateway.unit(8).reported
    assert len(gateway.asked(8)) < len(ALL_VALUES)


async def test_a_restart_does_not_wake_a_unit_that_sends_nothing(
    system: System,
) -> None:
    gateway = system.gateway
    gateway.unit(7).unheard = ALL_VALUES
    await system.step()
    await system.run(HOUR)
    assert system.responding(7) is False
    gateway.restart()
    system.client._connected(50.0)
    await system.run(15 * MINUTE)
    gateway.forget()
    await system.run(12 * HOUR)
    assert system.responding(7) is False
    assert len(gateway.asked(7)) < 12 * 4 * 3 * 1.2 + 10
    assert gateway.asked(8).count(EXTRACT_AIR) == 12 * 30


async def test_frequent_interruptions_cost_little_radio_time(system: System) -> None:
    gateway = system.gateway
    gateway.unit(7).refused = {EXTRACT_AIR: 2, (39, 0, 1): 7}
    await system.step()
    await system.run(24 * HOUR)
    gateway.forget()
    for _ in range(12):
        await system.run(5 * MINUTE)
        system.client._connected(45.0)
    # As without any, apart from the refused values.
    assert gateway.asked(8).count(EXTRACT_AIR) == 30
    assert len(gateway.asked(8)) <= 30 * len(LIVE_VALUES) + 2 * len(ALL_VALUES)
    assert gateway.asked(7).count(EXTRACT_AIR) <= 2 * 3


async def test_an_unreachable_gateway_changes_nothing(system: System) -> None:
    await system.step()
    system.gateway.offline = True
    system.gateway.drop_connections()
    system.now += 2 * MINUTE
    with pytest.raises(TransportError):
        await system.client.read_telemetry()
    assert system.client.telemetry.next_due() == 0
    system.gateway.offline = False
    system.gateway.forget()
    await system.step()
    assert sorted(system.gateway.asked(7)) == sorted(LIVE_VALUES)


async def test_a_gateway_that_goes_away_after_a_refusal(system: System) -> None:
    """The refused value must not come first again every time."""
    gateway = system.gateway
    unit = gateway.unit(7)
    first = COMFOSPOT_50.values[0].value_id
    unit.refused = {first: 2}
    carry_out = gateway.answer

    def answer(connection, operation, body):
        try:
            return carry_out(connection, operation, body)
        except Exception:
            gateway.offline = True
            raise

    gateway.answer = answer  # type: ignore[method-assign]
    interruptions = 0
    for _ in range(12 * 6):
        try:
            await system.step()
        except TransportError:
            interruptions += 1
            gateway.offline = False
        system.now += 10
    assert set(unit.reported) == ALL_VALUES - {first}
    assert set(gateway.unit(8).reported) == ALL_VALUES
    assert interruptions < 6


# --- what is shown ----------------------------------------------------------


async def test_old_values_are_not_shown_as_current(system: System) -> None:
    """The gateway keeps reporting what a unit answered long ago."""
    gateway = system.gateway
    unit = gateway.unit(7)
    unit.reported = {EXTRACT_AIR: b"\xfc\x03", FILTER_REMAINING.value_id: b"\x10\x00"}
    unit.silent = True
    await system.client.update()
    shown = system.unit(7).device
    assert extract_air_temperature(shown) is None
    # A setting or a counter in days is still worth showing.
    assert FILTER_REMAINING.value(shown) == 16

    # A value that changes was requested by someone else, so it is current.
    unit.reported[EXTRACT_AIR] = b"\x50\x46"
    await system.client.update()
    assert extract_air_temperature(system.unit(7).device) == 18.0
    system.now += 16 * MINUTE
    await system.client.update()
    assert extract_air_temperature(system.unit(7).device) is None


async def test_an_interruption_does_not_make_old_values_current(
    system: System,
) -> None:
    gateway = system.gateway
    await system.step()
    # The request is accepted, but its value is not seen any more.
    system.now += 2 * MINUTE
    gateway.unit(7).values[EXTRACT_AIR] = b"\x50\x46"
    assert await system.client.read_telemetry()
    gateway.offline = True
    gateway.drop_connections()
    with pytest.raises(TransportError):
        await system.client.update()
    system.now += 3 * HOUR
    gateway.offline = False
    gateway.unit(7).silent = True
    await system.client.update()
    assert extract_air_temperature(system.unit(7).device) is None
    # Nor does a change that may have happened long ago.
    gateway.unit(7).reported[EXTRACT_AIR] = b"\x20\x4e"
    system.now += 2 * MINUTE
    await system.client.update()
    assert extract_air_temperature(system.unit(7).device) is None


async def test_the_last_value_bridges_a_gap_in_the_report(system: System) -> None:
    await system.step()
    unit = system.gateway.unit(7)
    unit.reported[EXTRACT_AIR] = b""
    del unit.reported[FILTER_REMAINING.value_id]
    system.now += MINUTE
    await system.client.update()
    shown = system.unit(7).device
    assert extract_air_temperature(shown) == 21.3
    assert FILTER_REMAINING.value(shown) == 120
    system.now += module.SLOW_MAXIMUM_AGE
    await system.client.update()
    assert FILTER_REMAINING.value(system.unit(7).device) is None


async def test_statistics(system: System) -> None:
    await system.step()
    statistics = system.client.telemetry.statistics
    assert statistics.requests == 2 * len(ALL_VALUES)
    assert statistics.last_hour(system.now) == 2 * len(ALL_VALUES)
    assert statistics.last_hour(system.now + 2 * HOUR) == 0
    assert statistics.refusals == statistics.lost == 0
