"""Check that a unit that does not answer leaves the other units readable."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from test_app_parity import property_record
from test_schedules_absence import run_state_message

from custom_components.zehnder_connectbox import client as client_mod
from custom_components.zehnder_connectbox.client import ConnectBoxClient
from custom_components.zehnder_connectbox.profiles import (
    ERROR_HOURS_SPECS,
    EXHAUST_FAN_ENABLED,
    EXHAUST_FAN_SPEED,
    FILTER_RUNTIME,
)
from custom_components.zehnder_connectbox.protobuf import (
    bytes_value,
    decode_fields,
    encode_bytes,
    encode_string,
    encode_uint,
    uint_value,
)
from custom_components.zehnder_connectbox.protocol import (
    OperationType,
    ProtocolError,
)
from custom_components.zehnder_connectbox.session import GatewayResponseError
from custom_components.zehnder_connectbox.transport import TransportError

UNITS = (1, 2, 3, 4, 5, 6)


class FakeGateway:
    """Six units behind one gateway that reports the values they answered.

    A property request for a silent unit raises that unit's error. The client
    then has to close the connection, and the gateway refuses a new one until
    the next poll, as a ConnectBox did.
    """

    def __init__(self):
        self.poll = 0
        self.refuses = False
        # Error per unit, or per (unit, property) for a single sequence.
        self.silent = {}
        self.asked = []
        self.values = {unit: {} for unit in UNITS}

    def start_poll(self):
        self.poll += 1
        self.refuses = False
        self.asked = []

    def units_asked(self):
        """Return the units in the order they were first asked in this poll."""
        return list(dict.fromkeys(unit for unit, _identity in self.asked))

    # The client's transport and session in one.
    def transport(self, *_args, **_kwargs):
        def connect():
            if self.refuses:
                raise TransportError("connection refused")

        def close():
            self.refuses = True

        return SimpleNamespace(connect=connect, close=close)

    def session(self, *_args, **_kwargs):
        return SimpleNamespace(request=self.request)

    def request(self, request, _confirm, body=b"", **_kwargs):
        answer = b""
        if request is OperationType.ROOMS_REQUEST:
            answer = self.rooms_message()
        elif request is OperationType.RUN_STATE_REQUEST:
            answer = run_state_message()
        elif request is OperationType.DEVICE_PROPERTIES_REQUEST:
            fields = decode_fields(body)
            unit = uint_value(fields, 2)
            identity = self.identity(bytes_value(fields, 3))
            self.asked.append((unit, identity))
            error = self.silent.get(unit) or self.silent.get((unit, identity))
            if error is not None:
                raise error
            if identity != FILTER_RUNTIME.key or identity not in self.values[unit]:
                self.values[unit][identity] = self.poll.to_bytes(2, "little")
        elif request is OperationType.SET_DEVICE_PROPERTIES_REQUEST:
            fields = decode_fields(body)
            record = decode_fields(bytes_value(fields, 3))
            identity = self.identity(bytes_value(record, 1))
            self.values[uint_value(fields, 2)][identity] = bytes_value(record, 2)
        return SimpleNamespace(body=answer)

    @staticmethod
    def identity(key):
        fields = decode_fields(key)
        return tuple(uint_value(fields, number) for number in (4, 5, 6))

    def rooms_message(self):
        return b"".join(
            encode_bytes(
                1,
                encode_uint(1, unit)
                + encode_string(2, f"Raum {unit}")
                + encode_bytes(
                    8,
                    encode_uint(1, unit)
                    + encode_uint(5, 30)
                    + encode_uint(110, 1)
                    + b"".join(
                        property_record(identity, value)
                        for identity, value in values.items()
                    ),
                ),
            )
            for unit, values in self.values.items()
        )


class SilentUnitTests(unittest.TestCase):
    def setUp(self):
        self.gateway = FakeGateway()
        self.now = 1000.0
        for target, name, value in (
            (client_mod, "ConnectBoxTransport", self.gateway.transport),
            (client_mod, "ConnectBoxSession", self.gateway.session),
            (client_mod.time, "monotonic", lambda: self.now),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = ConnectBoxClient(
            "test.invalid", UUID(int=1), UUID(int=2), "a" * 64
        )

    def refresh(self, *, minutes=1, filters=False):
        """Refresh the properties like the coordinator, some minutes later."""
        self.now += minutes * 60
        self.gateway.start_poll()
        return self.client.read_snapshot(
            refresh_properties=True, refresh_filter_properties=filters
        )

    def fresh_units(self, snapshot, spec=EXHAUST_FAN_SPEED):
        """Return the units shown with a value answered in this poll."""
        return [
            device.device_id
            for room in snapshot.rooms
            for device in room.devices
            if spec.value(device) == self.gateway.poll
        ]

    def test_all_units_are_read_in_order(self):
        snapshot = self.refresh(filters=True)
        self.assertEqual(self.gateway.units_asked(), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 4, 5, 6])

    def test_units_behind_a_silent_unit_are_read_with_the_next_refresh(self):
        for error in (
            GatewayResponseError(2, None),
            ProtocolError("timed out or disconnected awaiting response"),
            TransportError("connection lost"),
        ):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.gateway.silent = {4: error}
                self.refresh(filters=True)
                for _ in range(3):
                    snapshot = self.refresh()
                    self.assertEqual(self.gateway.units_asked()[:5], [1, 2, 3, 5, 6])
                    self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 5, 6])
                    self.assertEqual(
                        self.fresh_units(snapshot, EXHAUST_FAN_ENABLED),
                        [1, 2, 3, 5, 6],
                    )

    def test_a_silent_unit_is_asked_last_and_less_often(self):
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        attempts = []
        for minute in range(120):
            self.refresh(filters=minute % 15 == 0)
            if 4 in self.gateway.units_asked():
                attempts.append(minute)
                self.assertEqual(self.gateway.units_asked()[-1], 4)
        self.assertEqual(attempts, [0, 1, 3, 8, 23, 38, 53, 68, 83, 98, 113])

    def test_a_unit_that_answers_again_returns_to_the_normal_refresh(self):
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        for _ in range(2):
            self.refresh()
        self.gateway.silent = {}
        self.assertNotIn(4, self.fresh_units(self.refresh()))

        # Its pause ends; it is read with every refresh again, first last and
        # after as many answers as it had failures in its usual place.
        snapshot = self.refresh(minutes=5)
        self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 4, 5, 6])
        self.assertEqual(self.gateway.units_asked(), [1, 2, 3, 5, 6, 4])
        for _ in range(3):
            self.assertIn(4, self.fresh_units(self.refresh()))
        self.assertEqual(self.gateway.units_asked(), [1, 2, 3, 4, 5, 6])

    def lose_gateway(self, seconds):
        """Let the connection fail like the coordinator's polls for a while."""
        self.client.close()
        for waited in (10, seconds - 10):
            with self.assertRaises(TransportError):
                self.client.read_snapshot(refresh_properties=False)
            self.now += waited

    def test_a_silent_unit_is_asked_again_after_a_gateway_restart(self):
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        for _ in range(9):
            self.refresh()
        self.assertEqual(self.gateway.units_asked()[-1], 4)

        # A gateway that only refuses a connection or two was not restarted.
        for seconds in (12, 34):
            self.lose_gateway(seconds)
            self.refresh(minutes=0)
            self.assertNotIn(4, self.gateway.units_asked())

        # After a restart the unit is asked as often as after its first failure.
        self.lose_gateway(70)
        attempts = []
        for minute in range(40):
            self.refresh(minutes=minute > 0)
            if 4 in self.gateway.units_asked():
                attempts.append(minute)
                self.assertEqual(self.gateway.units_asked()[-1], 4)
        self.assertEqual(attempts, [0, 2, 7, 22, 37])

    def test_a_complete_refresh_that_was_cut_short_is_made_up_for(self):
        # The coordinator asks for a complete refresh only every 15 minutes.
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        self.refresh(filters=True)
        snapshot = self.refresh()
        self.assertEqual(
            self.fresh_units(snapshot, ERROR_HOURS_SPECS[0]), [1, 2, 3, 5, 6]
        )
        self.assertIn((6, FILTER_RUNTIME.key), self.gateway.asked)
        self.refresh()
        self.assertNotIn((6, FILTER_RUNTIME.key), self.gateway.asked)

    def test_a_returning_unit_is_asked_for_all_its_values(self):
        self.refresh(filters=True)
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        self.refresh()
        self.gateway.silent = {}
        self.refresh()
        self.assertIn((4, FILTER_RUNTIME.key), self.gateway.asked)
        self.assertIn((4, ERROR_HOURS_SPECS[0].key), self.gateway.asked)
        self.assertNotIn((3, FILTER_RUNTIME.key), self.gateway.asked)

    def test_one_lost_connection_does_not_slow_a_unit_down(self):
        self.refresh(filters=True)
        self.gateway.silent = {1: TransportError("connection lost")}
        self.refresh()
        self.gateway.silent = {}
        self.assertEqual(self.fresh_units(self.refresh()), [1, 2, 3, 4, 5, 6])
        self.refresh()
        self.assertEqual(self.gateway.units_asked(), [1, 2, 3, 4, 5, 6])

    def test_several_silent_units_do_not_hide_the_others(self):
        self.gateway.silent = {
            4: GatewayResponseError(2, None),
            6: GatewayResponseError(2, None),
        }
        self.refresh(filters=True)
        self.refresh()
        attempts = {4: 0, 6: 0}
        for _ in range(60):
            snapshot = self.refresh()
            self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 5])
            for unit in attempts:
                attempts[unit] += unit in self.gateway.units_asked()
        self.assertEqual(attempts, {4: 6, 6: 6})

    def test_a_failed_extra_sequence_only_affects_that_unit(self):
        for error in (GatewayResponseError(2, None), ProtocolError("timed out")):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.gateway.silent = {(2, EXHAUST_FAN_ENABLED.key): error}
                self.refresh(filters=True)
                for _ in range(10):
                    snapshot = self.refresh()
                    self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 4, 5, 6])
                    self.assertEqual(
                        self.fresh_units(snapshot, EXHAUST_FAN_ENABLED),
                        [1, 3, 4, 5, 6],
                    )

                # It is asked for again without reloading the integration.
                self.gateway.silent = {}
                self.refresh(minutes=15)
                self.assertIn(2, self.fresh_units(self.refresh(), EXHAUST_FAN_ENABLED))

    def test_all_units_return_after_a_general_failure(self):
        self.refresh(filters=True)
        self.gateway.silent = {unit: ProtocolError("timed out") for unit in UNITS}
        for _ in range(60):
            self.refresh()
        self.gateway.silent = {}
        for _ in range(15):
            snapshot = self.refresh()
        self.assertEqual(self.fresh_units(snapshot), [1, 2, 3, 4, 5, 6])

    def test_filter_reset_only_needs_the_written_unit(self):
        self.refresh(filters=True)
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        key = next(
            value.key
            for room in self.client._read_rooms()
            for device in room.devices
            if device.device_id == 5
            for value in device.properties
            if value.key.value_identity == FILTER_RUNTIME.key
        )
        self.gateway.start_poll()
        snapshot = self.client.reset_filter_timer(5, key)
        self.assertEqual(self.gateway.units_asked(), [5])
        self.assertEqual(
            [
                FILTER_RUNTIME.value(device)
                for room in snapshot.rooms
                for device in room.devices
                if device.device_id == 5
            ],
            [0],
        )

        self.gateway.silent = {5: GatewayResponseError(2, None)}
        self.gateway.start_poll()
        with self.assertRaises(GatewayResponseError):
            self.client.reset_filter_timer(5, key)

    def test_log_names_a_silent_unit_once(self):
        self.gateway.silent = {4: GatewayResponseError(2, None)}
        with self.assertLogs(client_mod.__name__, "WARNING") as logs:
            for _ in range(60):
                self.refresh()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Raum 4", logs.output[0])
        self.assertIn("gateway returned result 2", logs.output[0])

        self.gateway.silent = {}
        with self.assertLogs(client_mod.__name__, "INFO") as logs:
            for _ in range(60):
                self.refresh()
        self.assertEqual([record.levelname for record in logs.records], ["INFO"])


if __name__ == "__main__":
    unittest.main()
