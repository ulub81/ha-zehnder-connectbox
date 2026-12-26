"""What was verified for each model of ventilation unit."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.zehnder_connectbox.api import profiles, protocol
from custom_components.zehnder_connectbox.api.models import AttachedDevice, Room
from custom_components.zehnder_connectbox.api.status import fan_status, situation_name

from .fake_gateway import FakeGateway, FakeRoom, FakeUnit


def read(unit: FakeUnit, **room) -> tuple[Room, AttachedDevice]:
    """Return a unit that reported all its values."""
    unit.reported = dict(unit.values)
    gateway = FakeGateway([FakeRoom(1, "Room", [unit], **room)])
    (found,) = protocol.decode_rooms(gateway._rooms(None, b""))
    return found, found.devices[0]


@pytest.mark.parametrize("variant", [1, 2])
def test_sensor_operation_needs_a_sensor_board(variant: int) -> None:
    for sensors, board in (
        ({1: 215}, False),
        ({2: 0}, True),
        ({3: 780}, True),
        ({1: 215, 2: 45, 3: 780}, True),
    ):
        unit = FakeUnit(7, variant=variant, values={}, sensors=sensors)
        room, device = read(unit)
        assert profiles.supports_sensor_mode(room, device) is board, sensors
    # A room that already uses it proves that there is a board.
    unit = FakeUnit(7, variant=variant, values={}, sensors={})
    assert profiles.supports_sensor_mode(*read(unit, target=5))
    assert profiles.supports_sensor_mode(*read(unit, levels={0: 2, 1: 5}))


def test_the_state_of_the_sensors_is_only_known_for_the_comfospot_50() -> None:
    for variant, known in ((1, True), (2, False)):
        unit = FakeUnit(7, variant=variant, values={(26, 0, 1): b"\0"}, sensors={})
        room, device = read(unit)
        assert profiles.supports_sensor_mode(room, device) is known
        available = profiles.sensor_available(device, profiles.HUMIDITY_SENSOR_STATUS)
        assert available is (True if known else None)


@pytest.mark.parametrize(("product_type", "variant"), [(30, 3), (30, 0), (99, 2)])
def test_unknown_models_are_left_alone(product_type: int, variant: int) -> None:
    unit = FakeUnit(7, variant=variant, product_type=product_type)
    room, device = read(unit, target=5)
    assert not profiles.is_supported(device)
    assert profiles.humidity(device) is None
    assert profiles.co2(device) is None
    assert not profiles.supports_sensor_mode(room, device)
    assert not profiles.supports_boost(room, device)
    assert not profiles.supports_filter_reset(device)
    assert not profiles.supports_summer_ventilation([room])
    assert "ComfoSpot" not in profiles.product_name(device)


def test_summer_ventilation_needs_every_unit() -> None:
    good, _device = read(FakeUnit(7))
    other, _device = read(FakeUnit(8, variant=2))
    without, _device = read(FakeUnit(9, summer_available=None))
    assert profiles.supports_summer_ventilation([good])
    assert not profiles.supports_summer_ventilation([good, other])
    assert not profiles.supports_summer_ventilation([good, without])
    assert not profiles.supports_summer_ventilation([])


def test_a_temperature_without_its_sensor_is_not_shown() -> None:
    unit = FakeUnit(7)
    assert profiles.extract_air_temperature(read(unit)[1]) == 21.3
    unit.values[(25, 0, 4)] = b"\x01"
    assert profiles.extract_air_temperature(read(unit)[1]) is None
    unit.values[(25, 1, 1)] = (-7250).to_bytes(2, "little", signed=True)
    assert profiles.incoming_air_temperature(read(unit)[1]) == -7.25


def test_settings_with_unknown_values_are_left_out() -> None:
    unit = FakeUnit(7)
    _room, device = read(unit)
    assert profiles.summer_ventilation_role(device) == "supply"
    assert profiles.level_one_runtime(device) == 45
    assert profiles.bath_function(device) == "locked"
    assert profiles.automatic_sensors(device) == "both"
    assert profiles.supply_only_operation(device) is False
    for value_id in ((38, 0, 5), (38, 0, 9), (38, 0, 10), (38, 0, 11), (38, 0, 14)):
        unit.values[value_id] = b"\x09"
    _room, device = read(unit)
    assert profiles.summer_ventilation_role(device) is None
    assert profiles.level_one_runtime(device) is None
    assert profiles.bath_function(device) is None
    assert profiles.automatic_sensors(device) is None
    assert profiles.supply_only_operation(device) is None


def test_a_filter_warning_can_be_derived() -> None:
    unit = FakeUnit(7, filter_warning=None)
    assert profiles.has_filter_warning(read(unit)[1]) is False
    unit.values[(38, 0, 16)] = b"\0\0"
    assert profiles.has_filter_warning(read(unit)[1]) is True
    del unit.values[(38, 0, 16)]
    unit.values[(38, 0, 15)] = (200).to_bytes(2, "little")
    assert profiles.has_filter_warning(read(unit)[1]) is True
    unit.values.clear()
    assert profiles.has_filter_warning(read(unit)[1]) is None


def test_the_error_log_has_signed_codes_and_no_empty_entries() -> None:
    unit = FakeUnit(7)
    unit.values[(37, 1, 1)] = b"\x05"
    del unit.values[(37, 1, 2)]
    _room, device = read(unit)
    assert profiles.error_log(device) == [
        {"code": -123, "operating_hours": 512},
        {"code": 5, "operating_hours": None},
    ]
    # Logged errors are history, not an active fault.
    assert not profiles.has_fault(device)


def test_versions() -> None:
    assert profiles.format_version((3 << 30) | (1 << 20) | (8 << 10) | 1) == "R1.8.1"
    assert profiles.format_version((1 << 20) | 5) == "1.0.5"
    assert profiles.format_version(None) is None
    assert profiles.unpack_version(None) is None


def test_no_status_without_a_known_level() -> None:
    room, device = read(FakeUnit(7), target=None, levels={})
    state = protocol.decode_run_state(FakeGateway()._run_state(None, b""))
    assert fan_status(state, room, device, 0) is None
    assert fan_status(replace(state, run_mode=4), room, device, 0) == "off"
    assert situation_name(99) is None
