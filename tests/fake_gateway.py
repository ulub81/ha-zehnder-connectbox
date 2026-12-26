"""A simulated ConnectBox that speaks the application protocol in memory.

It keeps the state of a system with ventilation units, applies the writes of
the integration like the real gateway was seen to, and can misbehave: refuse
values, confirm requests whose values arrive late or never, block a connection
after a refusal, lose answers or go offline.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import ClassVar
from uuid import UUID

from custom_components.zehnder_connectbox.api.errors import (
    CertificateMismatchError,
    TransportError,
)
from custom_components.zehnder_connectbox.api.models import (
    DayPlan,
    ScheduledFunction,
    WeekPlan,
)
from custom_components.zehnder_connectbox.api.protobuf import (
    bytes_value,
    bytes_values,
    decode_fields,
    encode_bytes,
    encode_string,
    encode_uint,
    text_value,
    uint_value,
)
from custom_components.zehnder_connectbox.api.protocol import (
    CONFIRMATIONS,
    Frame,
    FrameBuffer,
    Operation,
    OperationType,
    _decode_day_plan,
    _decode_week_plan,
    encode_day_plan,
    encode_week_plan,
)

type ValueId = tuple[int, int, int]

GATEWAY_UUID = UUID(int=1)
APP_UUID = UUID(int=2)
CERTIFICATE = "a" * 64

AWAKE, ASLEEP, AWAY, ANTIFREEZE = range(4)
AUTOMATIC, MANUAL, FROST, OFF = 1, 2, 3, 4

COMFOSPOT_50_VALUES: dict[ValueId, bytes] = {
    (38, 0, 3): (1040).to_bytes(2, "little"),
    (38, 1, 3): (1060).to_bytes(2, "little"),
    (38, 0, 5): b"\x01",
    (25, 0, 1): (21300).to_bytes(2, "little", signed=True),
    (25, 1, 1): (4200).to_bytes(2, "little", signed=True),
    (38, 0, 16): (120).to_bytes(2, "little"),
    (38, 0, 15): (60).to_bytes(2, "little"),
    (38, 0, 17): (180).to_bytes(2, "little"),
    (38, 0, 9): bytes((45,)),
    (38, 0, 10): b"\x00",
    (38, 0, 11): b"\x01",
    (38, 0, 14): b"\x03",
    (25, 0, 4): b"\x00",
    (25, 1, 4): b"\x00",
    (26, 0, 1): b"\x00",
    (39, 0, 1): b"\x00",
    (37, 0, 1): bytes((133,)),
    (37, 1, 1): b"\x00",
    (37, 2, 1): b"\x00",
    (37, 0, 2): (512).to_bytes(4, "little"),
    (37, 1, 2): bytes(4),
    (37, 2, 2): bytes(4),
}
COMFOAIR_70_VALUES = {
    value_id: COMFOSPOT_50_VALUES[value_id]
    for value_id in (
        (38, 0, 3),
        (38, 1, 3),
        (25, 0, 1),
        (25, 1, 1),
        (38, 0, 16),
        (38, 0, 15),
        (38, 0, 17),
        (37, 0, 1),
        (37, 1, 1),
        (37, 2, 1),
    )
}


class Refused(Exception):
    """The gateway answers a request with a result other than 0."""

    def __init__(self, result: int) -> None:
        self.result = result


@dataclass
class FakeUnit:
    """A ventilation unit; its values reach the gateway only on request."""

    device_id: int
    variant: int = 1
    product_type: int = 30
    values: dict[ValueId, bytes] = field(
        default_factory=lambda: dict(COMFOSPOT_50_VALUES)
    )
    reported: dict[ValueId, bytes] = field(default_factory=dict)
    refused: dict[ValueId, int] = field(default_factory=dict)
    silent: bool = False
    """Whether every request is refused."""
    unheard: set[ValueId] = field(default_factory=set)
    """Values that never arrive, although their requests are confirmed."""
    delay: float = 0.0
    """Seconds until a requested value arrives."""
    on_the_way: dict[ValueId, float] = field(default_factory=dict)
    """Requested values and the time of their arrival."""
    readonly: set[ValueId] = field(default_factory=set)
    """Values the unit does not take over although the write is confirmed."""
    sensors: dict[int, int] = field(default_factory=lambda: {1: 213, 2: 45, 3: 640})
    errors: tuple[int, ...] = ()
    level_zero: bool | None = True
    summer_available: bool | None = True
    filter_warning: bool | None = False
    signal: int = 80

    def encode(self) -> bytes:
        """Build the unit's part of the room list."""
        parts = [
            encode_uint(1, self.device_id),
            encode_uint(5, self.product_type),
            encode_uint(7, self.signal),
        ]
        parts += [
            encode_bytes(8, encode_uint(1, kind) + encode_uint(2, value))
            for kind, value in self.sensors.items()
        ]
        parts += [encode_uint(10, code) for code in self.errors]
        for number, flag in (
            (19, self.summer_available),
            (20, self.level_zero),
            (30, False),
            (31, self.filter_warning),
        ):
            if flag is not None:
                parts.append(encode_uint(number, int(flag)))
        for (class_id, instance, number), value in self.reported.items():
            key = b"".join(
                (
                    encode_uint(1, self.product_type),
                    encode_uint(2, 1),
                    encode_uint(3, 1049600),
                    encode_uint(4, class_id),
                    encode_uint(5, instance),
                    encode_uint(6, number),
                )
            )
            parts.append(
                encode_bytes(101, encode_bytes(1, key) + encode_bytes(2, value))
            )
        parts += [
            encode_uint(102, 1),
            encode_uint(103, (3 << 30) | (1 << 20) | (1 << 10) | 8),
            encode_uint(110, self.variant),
        ]
        return b"".join(parts)


@dataclass
class FakeRoom:
    """A room with its units."""

    room_id: int
    name: str
    units: list[FakeUnit]
    room_type: int = 8
    levels: dict[int, int] = field(
        default_factory=lambda: {AWAKE: 2, ASLEEP: 1, AWAY: 1, ANTIFREEZE: 0}
    )
    target: int | None = 2
    boost_until: int = 0
    boost_duration: int | None = 15
    temporary_until: int = 0

    def encode(self) -> bytes:
        """Build the room as the gateway reports it."""
        parts = [
            encode_uint(1, self.room_id),
            encode_string(2, self.name),
            encode_uint(3, self.room_type),
        ]
        parts += [encode_bytes(8, unit.encode()) for unit in self.units]
        if self.boost_until > time.time():
            parts.append(encode_uint(18, self.boost_until))
        parts += [
            encode_bytes(19, encode_uint(1, mode) + encode_uint(2, level))
            for mode, level in self.levels.items()
        ]
        if self.target is not None:
            parts.append(encode_uint(21, self.target))
        if self.boost_duration is not None:
            parts.append(encode_uint(22, self.boost_duration))
        if self.temporary_until:
            parts.append(encode_uint(61, self.temporary_until))
        return b"".join(parts)


def example_rooms() -> list[FakeRoom]:
    """Return two rooms with a ComfoSpot 50 each."""
    return [
        FakeRoom(11, "Office", [FakeUnit(7)]),
        FakeRoom(12, "Bedroom", [FakeUnit(8)], room_type=6),
    ]


class FakeGateway:
    """The ConnectBox: its state, its answers and its faults."""

    def __init__(self, rooms: Iterable[FakeRoom] | None = None) -> None:
        self.rooms = list(rooms) if rooms is not None else example_rooms()
        self.certificate = CERTIFICATE
        # What it received, in order, and the current connections.
        self.received: list[tuple[OperationType, bytes]] = []
        self.connections: list[FakeTransport] = []
        self.connects = 0
        self.radio: list[tuple[int, ValueId]] = []
        # Faults.
        self.offline = False
        self.refuse_connections = 0
        self.unanswered: Counter[OperationType] = Counter()
        self.results: dict[OperationType, int] = {}
        self.blocking = False
        self.locked = False
        self.ignored: set[OperationType] = set()
        self.clock: Callable[[], float] = time.monotonic
        self.latency = 0.0
        self.connect_latency = 0.0
        self.unpaired = False
        self.button_pressed = True
        # State.
        self.system_version = (3 << 30) | (1 << 20) | (8 << 10) | 1
        self.run_mode = AUTOMATIC
        self.temperature_mode = AWAKE
        self.situation_source = 1
        self.absence: tuple[int, int, int] = (0, 0, 0)
        self.standby = 0
        self.summer = False
        self.summer_end = 0
        self.summer_settings: tuple[bool, int] | None = (True, 8)
        self.week_plan = 1
        self.day_plans = {
            1: DayPlan(1, "Weekday", ((0, ASLEEP), (480, AWAKE), (1260, ASLEEP))),
            2: DayPlan(
                2, "Weekend", ((0, ASLEEP),), (ScheduledFunction(420, 2, 20, 11),)
            ),
        }
        self.week_plans = {
            1: WeekPlan(1, "Winter", (1, 1, 1, 1, 1, 2, 2)),
            2: WeekPlan(2, "Summer", (2,) * 7),
        }
        self.history: list[tuple[str, int, str, tuple[str, ...]]] = [
            ("ComfoRF DUTY CYCLE", 1_795_206_000, "38 24h:35 MAX:61", ()),
            ("Home Assistant", 1_795_205_940, "CHANGED_DAYPLAN", ("Weekday",)),
        ]
        self.clock_offset = 3600
        self.remote_access = True
        self.site = {"name": "Home", "language": 2}
        self.apps = [(1, "Home Assistant", 1_795_206_000), (2, "Phone", 1_795_200_000)]
        self.updating: tuple[int, ...] = ()
        self.firmware = bytearray()
        self.firmware_installed: bytes | None = None

    # --- access for the tests -----------------------------------------------

    def room(self, room_id: int) -> FakeRoom:
        """Return a room."""
        return next(room for room in self.rooms if room.room_id == room_id)

    def unit(self, device_id: int) -> FakeUnit:
        """Return a unit."""
        return next(
            unit
            for room in self.rooms
            for unit in room.units
            if unit.device_id == device_id
        )

    def count(self, *operations: OperationType) -> int:
        """Return how often some requests were received."""
        return sum(operation in operations for operation, _body in self.received)

    def bodies(self, operation: OperationType) -> list[bytes]:
        """Return the bodies of one kind of request."""
        return [body for item, body in self.received if item == operation]

    def forget(self) -> None:
        """Forget what was received so far."""
        self.received.clear()
        self.radio.clear()

    def asked(self, device_id: int) -> list[ValueId]:
        """Return the values requested from a unit by radio."""
        return [value_id for item, value_id in self.radio if item == device_id]

    def drop_connections(self) -> None:
        """End all connections, as a restart does."""
        for connection in list(self.connections):
            connection.lose()

    def restart(self) -> None:
        """Forget the values of the units and the history."""
        self.drop_connections()
        self.history.clear()
        for room in self.rooms:
            for unit in room.units:
                unit.reported.clear()
                unit.on_the_way.clear()

    def notify(self, operation: OperationType, body: bytes = b"") -> None:
        """Send a notification to every connected client."""
        for connection in list(self.connections):
            connection.send(Operation(type=operation), body)

    # --- requests -----------------------------------------------------------

    def answer(
        self, connection: FakeTransport, operation: OperationType, body: bytes
    ) -> bytes | None:
        """Carry out a request; None leaves it without an answer."""
        self.received.append((operation, body))
        if connection.blocked:
            raise Refused(2)
        if self.unpaired and operation is not OperationType.PAIR_REQUEST:
            raise Refused(5)
        if operation in self.results:
            raise Refused(self.results[operation])
        if operation in self.ignored:
            result: bytes | None = b""
        else:
            result = self._handlers[operation](self, connection, body)
        if self.unanswered[operation] > 0:
            self.unanswered[operation] -= 1
            return None
        return result

    def _version(self, _connection: FakeTransport, _body: bytes) -> bytes:
        return (
            encode_uint(1, self.system_version)
            + encode_string(2, "SERIAL-1")
            + (encode_uint(6, (3 << 30) | (1 << 20) | (5 << 10) | 22))
        )

    def _run_state(self, _connection: FakeTransport, _body: bytes) -> bytes:
        plan = self._today()
        planned, start, end = self.absence
        fields = [
            encode_uint(1, self.run_mode),
            encode_uint(2, self.temperature_mode),
            encode_uint(3, self.situation_source),
        ]
        if plan is not None:
            message = bytes_value(
                decode_fields(encode_day_plan(replace(plan, functions=()))), 1
            )
            fields += [encode_bytes(4, message or b""), encode_uint(5, plan.plan_id)]
        fields += [
            encode_uint(6, self.week_plan),
            encode_uint(7, self.standby),
            encode_uint(8, planned),
        ]
        if start:
            fields.append(encode_uint(9, start))
        if end:
            fields.append(encode_uint(10, end))
        fields.append(encode_uint(12, int(self.summer)))
        if self.summer_end:
            fields.append(encode_uint(13, self.summer_end))
        return encode_bytes(1, b"".join(fields))

    def _today(self) -> DayPlan | None:
        plan = self.week_plans.get(self.week_plan)
        return self.day_plans.get(plan.days[0]) if plan is not None else None

    def _rooms(self, _connection: FakeTransport, _body: bytes) -> bytes:
        for room in self.rooms:
            for unit in room.units:
                self._deliver(unit)
        return b"".join(encode_bytes(1, room.encode()) for room in self.rooms)

    def _set_run_state(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        self.run_mode = uint_value(fields, 1) or self.run_mode
        if self.run_mode in (AUTOMATIC, MANUAL):
            away = uint_value(fields, 2) == 2
            self.situation_source = 2 if away else 1
            self.temperature_mode = AWAY if away else AWAKE
        summer = uint_value(fields, 3)
        if summer is not None:
            self.summer = bool(summer)
            hours = self.summer_settings[1] if self.summer_settings else 0
            self.summer_end = int(time.time()) + hours * 3600 if summer else 0
        self._apply_levels()
        return b""

    def _apply_levels(self) -> None:
        for room in self.rooms:
            room.target = room.levels.get(self.temperature_mode, room.target)

    def _set_room_value(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(bytes_value(decode_fields(body), 1) or b"")
        room = self.room(uint_value(fields, 1) or 0)
        for entry in bytes_values(fields, 12):
            value = decode_fields(entry)
            room.levels[uint_value(value, 1) or 0] = uint_value(value, 2) or 0
        boost = uint_value(fields, 15)
        if boost is not None:
            room.boost_until = boost
        room.target = room.levels.get(self.temperature_mode, room.target)
        return b""

    def _set_room(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(bytes_value(decode_fields(body), 1) or b"")
        room = self.room(uint_value(fields, 1) or 0)
        room.name = text_value(fields, 2) or room.name
        room.room_type = uint_value(fields, 3) or room.room_type
        room.boost_duration = uint_value(fields, 22) or room.boost_duration
        for device in bytes_values(fields, 8):
            values = decode_fields(device)
            if uint_value(values, 31) == 0:
                self.unit(uint_value(values, 1) or 0).filter_warning = False
        return b""

    def _property(self, connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        unit = self.unit(uint_value(fields, 2) or 0)
        key = decode_fields(bytes_value(fields, 3) or b"")
        value_id = (
            uint_value(key, 4) or 0,
            uint_value(key, 5) or 0,
            uint_value(key, 6) or 0,
        )
        self.radio.append((unit.device_id, value_id))
        result = 2 if unit.silent else unit.refused.get(value_id)
        if result is None and value_id not in unit.values:
            result = 7
        if result is not None:
            connection.blocked = self.blocking
            raise Refused(result)
        # The request is confirmed before the unit has answered. Until then, the
        # gateway does not report the value any more.
        unit.reported.pop(value_id, None)
        if value_id not in unit.unheard:
            unit.on_the_way.setdefault(value_id, self.clock() + unit.delay)
            self._deliver(unit)
        return b""

    def _deliver(self, unit: FakeUnit) -> None:
        """Take over the values that arrived from a unit."""
        for value_id, arrival in list(unit.on_the_way.items()):
            if arrival <= self.clock():
                del unit.on_the_way[value_id]
                unit.reported[value_id] = unit.values[value_id]

    def _set_property(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        unit = self.unit(uint_value(fields, 2) or 0)
        written = decode_fields(bytes_value(fields, 3) or b"")
        key = decode_fields(bytes_value(written, 1) or b"")
        value_id = (
            uint_value(key, 4) or 0,
            uint_value(key, 5) or 0,
            uint_value(key, 6) or 0,
        )
        if value_id not in unit.readonly:
            unit.values[value_id] = bytes_value(written, 2) or b""
        return b""

    def _summer_settings(self, _connection: FakeTransport, _body: bytes) -> bytes:
        if self.summer_settings is None:
            raise Refused(7)
        enabled, hours = self.summer_settings
        return encode_bytes(1, encode_uint(1, int(enabled)) + encode_uint(2, hours))

    def _set_summer(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(bytes_value(decode_fields(body), 1) or b"")
        self.summer_settings = (bool(uint_value(fields, 1)), uint_value(fields, 2) or 0)
        return b""

    def schedules(self) -> bytes:
        """Build the list of all schedules."""
        return b"".join(
            [
                encode_bytes(
                    1, bytes_value(decode_fields(encode_day_plan(plan)), 1) or b""
                )
                for plan in self.day_plans.values()
            ]
            + [
                encode_bytes(
                    2, bytes_value(decode_fields(encode_week_plan(plan)), 1) or b""
                )
                for plan in self.week_plans.values()
            ]
        )

    def _lock(self, _connection: FakeTransport, body: bytes) -> bytes:
        if self.locked:
            raise Refused(9)
        plan_id = uint_value(decode_fields(body), 1)
        if plan_id is not None and not (
            plan_id in self.day_plans or plan_id in self.week_plans
        ):
            raise Refused(7)
        return b""

    def _add_day_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        plan = _decode_day_plan(bytes_value(decode_fields(body), 1))
        assert plan is not None
        plan = replace(plan, plan_id=max(self.day_plans, default=0) + 1, functions=())
        self.day_plans[plan.plan_id] = plan
        return encode_day_plan(plan)

    def _set_day_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        plan = _decode_day_plan(bytes_value(decode_fields(body), 1))
        assert plan is not None
        self.day_plans[plan.plan_id] = plan
        return encode_day_plan(replace(plan, functions=()))

    def _remove_day_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        plan_id = uint_value(decode_fields(body), 1) or 0
        if any(plan_id in plan.days for plan in self.week_plans.values()):
            raise Refused(12)
        del self.day_plans[plan_id]
        return b""

    def _add_week_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        plan = _decode_week_plan(bytes_value(decode_fields(body), 1))
        assert plan is not None
        plan = replace(plan, plan_id=max(self.week_plans, default=0) + 1)
        self.week_plans[plan.plan_id] = plan
        return encode_week_plan(plan)

    def _set_week_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        plan = _decode_week_plan(bytes_value(decode_fields(body), 1))
        assert plan is not None
        self.week_plans[plan.plan_id] = plan
        return encode_week_plan(plan)

    def _remove_week_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        del self.week_plans[uint_value(decode_fields(body), 1) or 0]
        return b""

    def _activate_week_plan(self, _connection: FakeTransport, body: bytes) -> bytes:
        self.week_plan = uint_value(decode_fields(body), 1) or 0
        return b""

    def _set_absence(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        self.absence = (
            uint_value(fields, 1) or 0,
            uint_value(fields, 2) or 0,
            uint_value(fields, 3) or 0,
        )
        return b""

    def log_entries(
        self, entries: Iterable[tuple[str, int, str, tuple[str, ...]]] | None = None
    ) -> bytes:
        """Build the history, or some entries of it for a notification."""
        return b"".join(
            encode_bytes(
                1,
                encode_string(1, nickname)
                + encode_uint(2, stamp)
                + encode_string(3, message)
                + b"".join(encode_string(4, item) for item in params),
            )
            for nickname, stamp, message, params in (
                self.history if entries is None else entries
            )
        )

    def _time(self, _connection: FakeTransport, _body: bytes) -> bytes:
        now = int(time.time())
        return encode_uint(1, now) + encode_uint(2, now + self.clock_offset)

    def _remote_access(self, _connection: FakeTransport, _body: bytes) -> bytes:
        return encode_uint(1, 0 if self.remote_access else 1)

    def _set_remote_access(self, _connection: FakeTransport, body: bytes) -> bytes:
        self.remote_access = uint_value(decode_fields(body), 1) == 0
        return b""

    def _site(self, _connection: FakeTransport, _body: bytes) -> bytes:
        return b"".join(
            (
                encode_string(1, str(self.site["name"])),
                encode_uint(2, int(self.site["language"])),
                encode_uint(3, 2),
                encode_uint(4, 27),
                encode_string(5, "Europe/Berlin"),
                encode_uint(6, 1),
                encode_uint(7, 0),
            )
        )

    def _set_site(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        assert uint_value(fields, 6) is None  # only reported by the gateway
        self.site = {
            "name": text_value(fields, 1) or "",
            "language": uint_value(fields, 2) or 0,
        }
        return b""

    def _users(self, _connection: FakeTransport, _body: bytes) -> bytes:
        return b"".join(
            encode_bytes(
                1,
                encode_uint(1, app_id)
                + encode_string(2, nickname)
                + encode_uint(3, last_active),
            )
            for app_id, nickname, last_active in self.apps
        )

    def _update_progress(self, _connection: FakeTransport, _body: bytes) -> bytes:
        done = [
            unit.device_id
            for room in self.rooms
            for unit in room.units
            if unit.device_id not in self.updating
        ]
        parts = [encode_uint(4, device_id) for device_id in done]
        if self.updating:
            parts += [
                encode_uint(1, 12),
                encode_uint(2, self.updating[0]),
                encode_uint(3, 40),
            ]
            parts += [encode_uint(5, item) for item in self.updating[1:]]
        return b"".join(parts)

    def _upgrade(self, _connection: FakeTransport, body: bytes) -> bytes:
        fields = decode_fields(body)
        command = uint_value(fields, 1)
        if command == 0:
            if self.locked:
                raise Refused(9)
            self.firmware.clear()
        if command in (0, 1):
            self.firmware += bytes_value(fields, 2) or b""
        elif command == 2:
            self.firmware_installed = bytes(self.firmware)
        else:
            self.firmware.clear()
        return b""

    def _pair(self, _connection: FakeTransport, body: bytes) -> bytes | None:
        if not self.button_pressed:
            return None
        fields = decode_fields(body)
        app = decode_fields(bytes_value(fields, 1) or b"")
        self.apps.append((len(self.apps) + 1, text_value(app, 2) or "", 0))
        self.unpaired = False
        return encode_bytes(1, encode_uint(1, len(self.apps))) + encode_bytes(
            2, bytes_value(fields, 2) or b""
        )

    @staticmethod
    def _confirm(_self: FakeGateway, _connection: FakeTransport, _body: bytes) -> bytes:
        return b""

    _handlers: ClassVar[
        dict[OperationType, Callable[[FakeGateway, FakeTransport, bytes], bytes | None]]
    ] = {
        OperationType.VERSION_REQUEST: _version,
        OperationType.RUN_STATE_REQUEST: _run_state,
        OperationType.ROOMS_REQUEST: _rooms,
        OperationType.SET_RUN_STATE_REQUEST: _set_run_state,
        OperationType.SET_ROOM_VALUE_REQUEST: _set_room_value,
        OperationType.SET_ROOM_REQUEST: _set_room,
        OperationType.DEVICE_PROPERTIES_REQUEST: _property,
        OperationType.SET_DEVICE_PROPERTIES_REQUEST: _set_property,
        OperationType.SUMMER_VENTILATION_REQUEST: _summer_settings,
        OperationType.SET_SUMMER_VENTILATION_REQUEST: _set_summer,
        OperationType.SCHEDULES_REQUEST: lambda self, _c, _b: self.schedules(),
        OperationType.LOCK_DAY_PLAN_REQUEST: _lock,
        OperationType.LOCK_WEEK_PLAN_REQUEST: _lock,
        OperationType.LOCK_SITE_REQUEST: _lock,
        OperationType.RELEASE_DAY_PLAN_REQUEST: lambda _s, _c, _b: b"",
        OperationType.RELEASE_WEEK_PLAN_REQUEST: lambda _s, _c, _b: b"",
        OperationType.RELEASE_SITE_REQUEST: lambda _s, _c, _b: b"",
        OperationType.ADD_DAY_PLAN_REQUEST: _add_day_plan,
        OperationType.SET_DAY_PLAN_REQUEST: _set_day_plan,
        OperationType.REMOVE_DAY_PLAN_REQUEST: _remove_day_plan,
        OperationType.ADD_WEEK_PLAN_REQUEST: _add_week_plan,
        OperationType.SET_WEEK_PLAN_REQUEST: _set_week_plan,
        OperationType.REMOVE_WEEK_PLAN_REQUEST: _remove_week_plan,
        OperationType.SET_ACTIVE_WEEK_PLAN_REQUEST: _activate_week_plan,
        OperationType.SET_STANDBY_TIME_RANGE_REQUEST: _set_absence,
        OperationType.ACTION_LOG_REQUEST: lambda self, _c, _b: self.log_entries(),
        OperationType.TIME_REQUEST: _time,
        OperationType.REMOTE_ACCESS_REQUEST: _remote_access,
        OperationType.SET_REMOTE_ACCESS_REQUEST: _set_remote_access,
        OperationType.SITE_INFO_REQUEST: _site,
        OperationType.SET_SITE_INFO_REQUEST: _set_site,
        OperationType.PAIRED_APPS_REQUEST: _users,
        OperationType.UPDATE_PROGRESS_REQUEST: _update_progress,
        OperationType.UPGRADE_REQUEST: _upgrade,
        OperationType.PAIR_REQUEST: _pair,
    }


NETWORK: dict[str, FakeGateway] = {}
"""The simulated gateways by host name."""


class FakeTransport:
    """Takes the place of the TLS connection."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        expected_fingerprint: str | None,
        on_data: Callable[[bytes], None],
        on_closed: Callable[[Exception | None], None],
    ) -> None:
        self.gateway = NETWORK.get(host)
        self.blocked = False
        self._expected = expected_fingerprint
        self._on_data = on_data
        self._on_closed = on_closed
        self._buffer = FrameBuffer()
        self._queue: asyncio.Queue[Frame] = asyncio.Queue()
        self._server: asyncio.Task[None] | None = None
        self._client: tuple[UUID, UUID] | None = None

    async def connect(self) -> str:
        """Reach the gateway, unless it is offline or refuses."""
        gateway = self.gateway
        await asyncio.sleep(gateway.connect_latency if gateway is not None else 0)
        if gateway is None or gateway.offline:
            raise TransportError("the gateway is offline")
        gateway.connects += 1
        if gateway.refuse_connections > 0:
            gateway.refuse_connections -= 1
            raise TransportError("the gateway refused the connection")
        if self._expected is not None and self._expected != gateway.certificate:
            raise CertificateMismatchError("gateway certificate changed")
        gateway.connections.append(self)
        self._server = asyncio.create_task(self._serve(gateway))
        return gateway.certificate

    def write(self, data: bytes) -> None:
        """Take over a request."""
        for frame in self._buffer.feed(data):
            self._queue.put_nowait(frame)

    async def _serve(self, gateway: FakeGateway) -> None:
        """Answer one request after the other, like the gateway does."""
        while True:
            frame = await self._queue.get()
            await asyncio.sleep(gateway.latency)
            if gateway.offline:
                self.lose()
                return
            assert frame.destination == GATEWAY_UUID
            self._client = (frame.destination, frame.source)
            operation = OperationType(frame.operation.type)
            confirmation = CONFIRMATIONS[operation]
            reference = frame.operation.reference
            try:
                body = gateway.answer(self, operation, frame.body)
            except Refused as refusal:
                self.send(Operation(confirmation, refusal.result, None, reference))
                continue
            if self not in gateway.connections:
                return
            if body is not None:
                self.send(Operation(confirmation, 0, None, reference), body)

    def send(self, operation: Operation, body: bytes = b"") -> None:
        """Send a frame to the client."""
        source, destination = self._client or (GATEWAY_UUID, APP_UUID)
        data = Frame(source, destination, operation, body).encode()
        # Split it up, because the stream does not keep the frames together.
        for part in (data[:3], data[3:50], data[50:]):
            if part:
                self._on_data(part)

    def lose(self) -> None:
        """End the connection from the side of the gateway."""
        if self._end():
            self._on_closed(None)

    async def close(self) -> None:
        """End the connection from the side of the client."""
        if self._end():
            self._on_closed(None)

    def _end(self) -> bool:
        if self.gateway is None or self not in self.gateway.connections:
            return False
        self.gateway.connections.remove(self)
        if self._server is not None and self._server is not asyncio.current_task():
            self._server.cancel()
        return True


def values_per_unit(gateway: FakeGateway) -> dict[int, int]:
    """Count the radio requests per unit."""
    counts: dict[int, int] = defaultdict(int)
    for device_id, _value_id in gateway.radio:
        counts[device_id] += 1
    return dict(counts)
