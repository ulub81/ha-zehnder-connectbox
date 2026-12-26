"""Messages of the application protocol.

The hexadecimal requests are those the ConnectBox accepted while the messages
were matched against the official app's message table.
"""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import pytest

from custom_components.zehnder_connectbox.api import protocol
from custom_components.zehnder_connectbox.api.errors import ProtocolError
from custom_components.zehnder_connectbox.api.models import (
    DayPlan,
    PropertyKey,
    ScheduledFunction,
    WeekPlan,
)
from custom_components.zehnder_connectbox.api.protobuf import (
    ProtobufDecodeError,
    bytes_value,
    bytes_values,
    decode_fields,
    encode_bytes,
    encode_fields,
    encode_string,
    encode_uint,
    uint_value,
)
from custom_components.zehnder_connectbox.api.protocol import (
    CONFIRMATIONS,
    Frame,
    FrameBuffer,
    Operation,
    OperationType,
    PropertySequenceCommand,
    UpgradeCommand,
)

from .fake_gateway import APP_UUID, GATEWAY_UUID, FakeGateway, FakeRoom, FakeUnit

ABSENCE_START = 1796408100  # 04.12.2026 19:15 CET
ABSENCE_END = 1796494500  # 05.12.2026 19:15 CET


def written_room(body: bytes):
    """Return the fields of the room in a write request."""
    room = bytes_value(decode_fields(body), 1)
    assert room is not None
    return decode_fields(room)


def decoded_room(**changes):
    """Return a room as it was read from the gateway."""
    unit = FakeUnit(7, filter_warning=True, reported={(38, 0, 9): b"\x3c"})
    gateway = FakeGateway([replace(FakeRoom(3, "Office", [unit]), **changes)])
    (room,) = protocol.decode_rooms(gateway._rooms(None, b""))
    return room


# --- frames -----------------------------------------------------------------


def test_frames_are_cut_out_of_the_stream() -> None:
    frames = [
        Frame(GATEWAY_UUID, APP_UUID, Operation(195, 0, None, number), b"x" * number)
        for number in range(1, 300, 60)
    ]
    stream = b"".join(frame.encode() for frame in frames)
    for size in (1, 7, 64, len(stream)):
        buffer = FrameBuffer()
        found = [
            frame
            for start in range(0, len(stream), size)
            for frame in buffer.feed(stream[start : start + size])
        ]
        assert found == frames


@pytest.mark.parametrize(
    "data",
    [
        (8192).to_bytes(4, "big"),
        (33).to_bytes(4, "big"),
        (40).to_bytes(4, "big") + bytes(32) + (2000).to_bytes(2, "big") + bytes(6),
        (40).to_bytes(4, "big") + bytes(32) + (20).to_bytes(2, "big") + bytes(6),
    ],
)
def test_broken_frames_are_reported(data: bytes) -> None:
    with pytest.raises(ProtocolError):
        list(FrameBuffer().feed(data))


def test_a_frame_must_fit() -> None:
    with pytest.raises(ProtocolError):
        Frame(GATEWAY_UUID, APP_UUID, Operation(1), bytes(8192)).encode()


def test_every_request_has_its_confirmation() -> None:
    assert CONFIRMATIONS[OperationType.ROOMS_REQUEST] is OperationType.ROOMS_CONFIRM
    requests = [item for item in OperationType if item.name.endswith("_REQUEST")]
    assert len(CONFIRMATIONS) == len(requests) == 35
    assert len(set(CONFIRMATIONS.values())) == len(requests)


@pytest.mark.parametrize(
    "message", [b"\x08", b"\x00\x01", b"\x0a\x05abc", b"\x0b", b"\x08" + b"\xff" * 11]
)
def test_broken_messages_are_reported(message: bytes) -> None:
    with pytest.raises(ProtobufDecodeError):
        decode_fields(message)


def test_unknown_fields_survive_a_round_trip() -> None:
    message = b"\x08\x96\x01\x12\x03abc\x1d\x01\x02\x03\x04\x21" + bytes(8)
    assert encode_fields(decode_fields(message)) == message


# --- system state -----------------------------------------------------------


def test_run_state_reports_the_schedules_and_the_absence() -> None:
    gateway = FakeGateway()
    state = protocol.decode_run_state(gateway._run_state(None, b""))
    assert (state.run_mode, state.temperature_mode, state.week_plan) == (1, 0, 1)
    assert state.day_plan is not None
    assert state.day_plan.name == "Weekday"
    assert state.day_plan.slots == ((0, 1), (480, 0), (1260, 1))
    assert state.absence_planned is False
    assert state.standby_start is None

    gateway.absence = (1, ABSENCE_START, ABSENCE_END)
    state = protocol.decode_run_state(gateway._run_state(None, b""))
    assert state.absence_planned is True
    assert state.standby is False
    assert (state.standby_start, state.standby_end) == (ABSENCE_START, ABSENCE_END)


def test_run_state_without_optional_values() -> None:
    inner = encode_uint(1, 2) + encode_uint(2, 0)
    state = protocol.decode_run_state(encode_bytes(1, inner))
    assert state.week_plan is None
    assert state.day_plan is None
    assert state.absence_planned is None
    assert state.summer_ventilation_running(0) is None
    with pytest.raises(ProtocolError):
        protocol.decode_run_state(encode_bytes(1, encode_uint(1, 2)))


def test_version_and_serial_number() -> None:
    version = protocol.decode_version(encode_uint(1, 5) + encode_string(2, "110-01"))
    assert version.serial_number == "110-01"
    assert protocol.decode_version(encode_uint(1, 5)).serial_number is None


def test_run_state_updates() -> None:
    assert protocol.encode_run_state(1).hex() == "08011001"
    assert protocol.encode_run_state(2, 2).hex() == "08021002"
    assert protocol.encode_run_state(1, 1, summer_active=True).hex() == "080110011801"
    assert protocol.encode_run_state(1, 1, summer_active=False).hex() == "080110011800"


# --- schedules --------------------------------------------------------------


def test_schedules_with_functions() -> None:
    schedules = protocol.decode_schedules(FakeGateway().schedules())
    assert [plan.plan_id for plan in schedules.day_plans] == [1, 2]
    weekend = schedules.day_plan(2)
    assert weekend is not None
    assert weekend.functions == (ScheduledFunction(420, 2, 20, 11),)
    winter = schedules.week_plan(1)
    assert winter is not None
    assert (winter.name, winter.days) == ("Winter", (1, 1, 1, 1, 1, 2, 2))
    assert schedules.week_plan(9) is None


def test_schedule_requests() -> None:
    day = DayPlan(
        4,
        "HA Test",
        ((0, 1), (420, 0), (1380, 1)),
        (ScheduledFunction(420, 2, 15, 3),),
    )
    assert protocol.encode_day_plan(day).hex() == (
        "0a2d08041207484120546573741a04080010011a0508a40310001a0508e40a1001"
        "a2010b08a4031002180f20032800"
    )
    assert protocol.encode_week_plan(WeekPlan(0, "HA Test", (4,) * 7)).hex() == (
        "0a1908001207484120546573741804200428043004380440044804"
    )
    assert protocol.encode_active_week_plan(1).hex() == "0801"
    assert protocol.encode_plan_id(3).hex() == "0803"


@pytest.mark.parametrize(
    "plan",
    [
        WeekPlan(0, "Week", (1,) * 6),
        WeekPlan(0, "x" * 33, (1,) * 7),
        WeekPlan(0, None, (1,) * 7),
    ],
)
def test_invalid_week_plans(plan: WeekPlan) -> None:
    with pytest.raises(ValueError):
        protocol.encode_week_plan(plan)


def test_invalid_day_plan() -> None:
    with pytest.raises(ValueError):
        protocol.encode_day_plan(DayPlan(0, "Day", ((1440, 0),)))


def test_confirmations_return_the_assigned_ids() -> None:
    day = DayPlan(4, "HA Test", ((0, 1), (420, 0)))
    assert protocol.decode_day_plan_confirm(protocol.encode_day_plan(day)) == day
    week = WeekPlan(2, "HA Test", (4,) * 7)
    assert protocol.decode_week_plan_confirm(protocol.encode_week_plan(week)) == week
    with pytest.raises(ProtocolError):
        protocol.decode_day_plan_confirm(b"")


def test_absence_requests() -> None:
    assert (
        protocol.encode_standby_time_range(True, ABSENCE_START, ABSENCE_END).hex()
        == "080110a486ccd80618a4a9d1d806"
    )
    assert (
        protocol.encode_standby_time_range(False, ABSENCE_START, ABSENCE_END).hex()
        == "080010a486ccd80618a4a9d1d806"
    )


# --- rooms and units --------------------------------------------------------


def test_rooms_and_units() -> None:
    room = decoded_room(boost_until=4_000_000_000, temporary_until=5)
    assert (room.room_id, room.name, room.room_type) == (3, "Office", 8)
    assert (room.boost_until, room.boost_duration) == (4_000_000_000, 15)
    assert room.temporary_until == 5
    assert room.configured_level(0) == 2
    assert room.configured_level(4) is None
    (device,) = room.devices
    assert (device.device_id, device.product_type, device.product_variant) == (7, 30, 1)
    assert device.filter_warning is True
    assert device.reading(2) == 45
    assert device.property_bytes((38, 0, 9)) == b"\x3c"
    key = device.reported_key((38, 0, 9))
    assert key == PropertyKey(30, 1, 1049600, 38, 0, 9)


def test_known_rooms_are_not_decoded_again() -> None:
    gateway = FakeGateway()
    first = protocol.decode_rooms(gateway._rooms(None, b""))
    known = {room.raw: room for room in first}
    gateway.rooms[0].target = 4
    second = protocol.decode_rooms(gateway._rooms(None, b""), known)
    assert second[0].target_level == 4
    assert second[1] is first[1]


def test_an_unreadable_value_does_not_hide_the_unit() -> None:
    device = b"".join(
        (
            encode_uint(1, 7),
            encode_uint(5, 30),
            encode_bytes(8, encode_uint(1, 2)),  # reading without a value
            encode_bytes(101, encode_bytes(2, b"\x01")),  # value without identity
            encode_uint(110, 1),
        )
    )
    message = encode_bytes(1, encode_uint(1, 3) + encode_bytes(8, device))
    (room,) = protocol.decode_rooms(message)
    assert room.name == "Ventilation"
    assert room.devices[0].properties == {}
    assert room.devices[0].sensor_readings == ()


def test_level_update_keeps_the_other_situations() -> None:
    fields = written_room(protocol.encode_room_level(decoded_room(), 1, 5))
    levels = [decode_fields(value) for value in bytes_values(fields, 12)]
    assert [(uint_value(item, 1), uint_value(item, 2)) for item in levels] == [
        (0, 2),
        (1, 5),
        (2, 1),
        (3, 0),
    ]
    with pytest.raises(ValueError):
        protocol.encode_room_level(decoded_room(), 1, 6)


def test_boost_update_carries_only_room_and_end() -> None:
    assert protocol.encode_room_boost(3, 1795202400).hex() == "0a08080378e0ba82d806"
    fields = written_room(protocol.encode_room_boost(3, 0))
    assert [(field.number, field.value) for field in fields] == [(1, 3), (15, 0)]


def test_room_write_changes_only_the_given_field() -> None:
    room = decoded_room()
    fields = written_room(protocol.encode_room_number_update(room, {22: 45}))
    assert uint_value(fields, 22) == 45
    assert bytes_value(fields, 2) == b"Office"
    assert uint_value(fields, 21) == 2
    device = decode_fields(bytes_values(fields, 8)[0])
    assert uint_value(device, 1) == 7
    assert len(bytes_values(device, 101)) == 1
    # Reported by the gateway, but left out by the official app.
    assert not {30, 31, 41} & {field.number for field in device}


def test_room_write_adds_a_missing_field_in_order() -> None:
    room = decoded_room(boost_duration=None)
    fields = written_room(protocol.encode_room_number_update(room, {20: 1, 22: 30}))
    numbers = [field.number for field in fields if field.number > 19]
    assert numbers == [20, 21, 22]


@pytest.mark.parametrize(
    "values", [{}, {1: 4}, {8: 1}, {19: 1}, {22: -1}, {22: True}, {22: "30"}]
)
def test_invalid_room_writes(values) -> None:
    with pytest.raises(ValueError):
        protocol.encode_room_number_update(decoded_room(), values)


def test_room_name_and_type() -> None:
    room = decoded_room()
    fields = written_room(protocol.encode_room_settings(room, name="Büro"))
    assert bytes_value(fields, 2) == "Büro".encode()
    assert (uint_value(fields, 3), uint_value(fields, 22)) == (8, 15)
    fields = written_room(protocol.encode_room_settings(room, room_type=9))
    assert bytes_value(fields, 2) == b"Office"
    assert uint_value(fields, 3) == 9
    with pytest.raises(ValueError):
        protocol.encode_room_settings(room)
    with pytest.raises(ValueError):
        protocol.encode_room_settings(room, name="x" * 33)


def test_filter_reset_acknowledges_only_the_written_unit() -> None:
    units = [FakeUnit(7, filter_warning=True), FakeUnit(8, filter_warning=True)]
    gateway = FakeGateway([FakeRoom(3, "Office", units)])
    (room,) = protocol.decode_rooms(gateway._rooms(None, b""))
    fields = written_room(protocol.encode_filter_reset_room(room, 8))
    flags = [uint_value(decode_fields(value), 31) for value in bytes_values(fields, 8)]
    assert flags == [None, 0]
    with pytest.raises(ProtocolError):
        protocol.encode_filter_reset_room(room, 9)


def test_property_requests() -> None:
    key = PropertyKey(30, 255, 0, 38, 0, 3)
    assert (
        protocol.encode_property_request(PropertySequenceCommand.START, 7, key).hex()
        == "080010071a0d081e10ff011800202628003003"
    )
    assert (
        protocol.encode_property_update(7, key, b"\x01").hex()
        == "080210071a120a0d081e10ff011800202628003003120101"
    )
    with pytest.raises(ValueError):
        protocol.encode_property_update(7, key, b"")


# --- settings of the ConnectBox ---------------------------------------------


def test_site_update_keeps_everything_but_the_change() -> None:
    site = protocol.decode_site_info(FakeGateway()._site(None, b""))
    assert (site.name, site.language, site.timezone_name) == (
        "Home",
        2,
        "Europe/Berlin",
    )
    fields = decode_fields(protocol.encode_site_info(site, name="Zuhause"))
    assert [field.number for field in fields] == [1, 2, 3, 4, 5]
    assert bytes_value(fields, 1) == b"Zuhause"
    fields = decode_fields(protocol.encode_site_info(site, language=1))
    assert (bytes_value(fields, 1), uint_value(fields, 2)) == (b"Home", 1)
    for name in ("", "x" * 33):
        with pytest.raises(ValueError):
            protocol.encode_site_info(site, name=name)


def test_remote_access_uses_the_apps_enumeration() -> None:
    assert protocol.encode_remote_access(True).hex() == "0800"
    assert protocol.encode_remote_access(False).hex() == "0801"
    assert protocol.decode_remote_access(b"\x08\x00") is True
    assert protocol.decode_remote_access(b"\x08\x01") is False
    assert protocol.decode_remote_access(b"") is None


def test_update_progress_lists_one_by_one_or_packed() -> None:
    one_by_one = encode_uint(4, 7) + encode_uint(4, 9) + encode_uint(5, 11)
    packed = encode_bytes(4, bytes((7, 9))) + encode_bytes(5, bytes((11,)))
    for message in (one_by_one, packed):
        progress = protocol.decode_update_progress(message)
        assert progress.up_to_date_device_ids == (7, 9)
        assert progress.queued_device_ids == (11,)
        assert progress.running
    assert not protocol.decode_update_progress(encode_uint(4, 7)).running


def test_history() -> None:
    log = protocol.decode_action_log(FakeGateway().log_entries())
    assert [entry.message for entry in log] == [
        "38 24h:35 MAX:61",
        "CHANGED_DAYPLAN",
    ]
    assert log[1].params == ("Weekday",)


def test_local_time_is_rounded_to_quarters_of_an_hour() -> None:
    message = encode_uint(1, 1795202417) + encode_uint(2, 1795206000)
    assert protocol.decode_local_time_offset(message) == 3600
    assert protocol.decode_local_time_offset(encode_uint(1, 1)) is None


def test_summer_settings() -> None:
    message = protocol.encode_summer_ventilation_settings(True, 8)
    assert message.hex() == "0a0408011008"
    settings = protocol.decode_summer_ventilation_settings(message)
    assert (settings.enabled, settings.duration_hours) == (True, 8)
    for hours in (0, 25, True, 2.5):
        with pytest.raises(ValueError):
            protocol.encode_summer_ventilation_settings(True, hours)


def test_firmware_requests() -> None:
    assert protocol.encode_upgrade(UpgradeCommand.START, b"ab").hex() == "080012026162"
    assert protocol.encode_upgrade(UpgradeCommand.CONTINUE, b"c").hex() == "0801120163"
    assert protocol.encode_upgrade(UpgradeCommand.FINISH).hex() == "0802"
    assert protocol.encode_upgrade(UpgradeCommand.ABORT).hex() == "0803"
    for command, chunk in (
        (UpgradeCommand.START, b""),
        (UpgradeCommand.FINISH, b"a"),
        (UpgradeCommand.CONTINUE, bytes(257)),
    ):
        with pytest.raises(ValueError):
            protocol.encode_upgrade(command, chunk)


def test_pairing() -> None:
    body = protocol.encode_pairing(APP_UUID, UUID(int=3), "Home Assistant")
    app = decode_fields(bytes_value(decode_fields(body), 1) or b"")
    assert bytes_value(app, 1) == APP_UUID.bytes
    assert bytes_value(app, 2) == b"Home Assistant"
    answer = encode_bytes(1, encode_uint(1, 4)) + encode_bytes(2, UUID(int=9).bytes)
    assert protocol.decode_pairing(answer) == (4, UUID(int=9))
    with pytest.raises(ProtocolError):
        protocol.decode_pairing(encode_bytes(1, encode_uint(1, 4)) + b"\x12\x01a")
