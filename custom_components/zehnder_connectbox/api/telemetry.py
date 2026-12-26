"""Values the ConnectBox fetches from the ventilation units by radio.

Every requested value is transmitted by radio, and the ConnectBox may only
transmit for a limited share of the time. This module therefore decides which
value of which unit is requested when: live values every few minutes, settings
and counters once an hour, and a unit's fan speeds shortly after its level
changed.

A unit may refuse a single value and still answer the others. A refused value
is left out and tried again after growing pauses; only a unit that answers
nothing any more counts as silent. Every refusal costs a new connection, so
only a few are risked at a time.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace

from .connection import GatewayConnection, Priority
from .errors import GatewayResponseError, NoResponseError, ProtocolError
from .models import AttachedDevice, DeviceKey, PropertyValue, Room, ValueId
from .profiles import LIVE_VALUE_IDS, PropertySpec, UnitProfile, profile_of
from .protocol import (
    OperationType,
    PropertySequenceCommand,
    encode_property_request,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_LIVE_INTERVAL = 2 * 60.0
SLOW_INTERVAL = 60 * 60.0
# A live value that was not confirmed for this long, or for three intervals, is
# not shown any more: the ConnectBox keeps reporting the last one it received,
# for days if need be.
LIVE_MAXIMUM_AGE = 15 * 60.0
SLOW_MAXIMUM_AGE = 24 * 60 * 60.0
# A change the gateway reports is only known to be new if the last report is not
# older than this.
WATCH_GAP = 60.0
# The fans need some time to reach the speed of a new level.
FAN_SETTLE_TIME = 20.0
REQUEST_TIMEOUT = 5.0
RECONNECT_PATIENCE = 10.0
# Requests in one sequence; commands wait until it is complete. The longest one
# that was checked had 14 requests.
SEQUENCE_LENGTH = 10
# Pauses after the first, second and further refusals of a value in a row. The
# pause does not grow for a value the unit has: its radio link may only be weak.
REFUSED_PAUSES = (5 * 60.0, 30 * 60.0, 2 * 60 * 60.0, 6 * 60 * 60.0)
# After this many refusals of a unit, the rest of its values has to wait. A unit
# that has not answered anything by then is silent for now.
REFUSALS_PER_ROUND = 3
ROUND_PAUSE = 60.0
# Pauses after a round without any answer. The next round asks for others.
SILENT_PAUSES = (2 * 60.0, 5 * 60.0, 15 * 60.0)
# The pauses are cut short after a restart of the gateway, but not more often
# than this, because interruptions may also be frequent.
RESTART_PAUSE = 30 * 60.0


def pause_after(pauses: Sequence[float], count: int) -> float:
    """Return the pause after a number of failures in a row."""
    return pauses[min(count, len(pauses)) - 1]


def _sequence(device: AttachedDevice, specs: Sequence[PropertySpec]) -> list[bytes]:
    """Build the requests of one sequence, which has a start and a finish."""
    keys = [spec.request_key(device.product_type) for spec in specs]
    if len(keys) == 1:
        keys *= 2
    commands = [
        PropertySequenceCommand.START,
        *[PropertySequenceCommand.CONTINUE] * (len(keys) - 2),
        PropertySequenceCommand.FINISH,
    ]
    return [
        encode_property_request(command, device.device_id, key)
        for command, key in zip(commands, keys, strict=True)
    ]


@dataclass(slots=True, eq=False)
class ValueState:
    """What is known about one value of a unit."""

    spec: PropertySpec
    due: float = 0.0
    """Time of the next request."""
    current: PropertyValue | None = None
    """Last usable value the gateway reported."""
    answered: bool = False
    """Whether the gateway ever got the value from the unit on request."""
    requested_at: float | None = None
    """Time of an accepted request whose value was not seen yet."""
    confirmed_at: float | None = None
    """Time at which the value was last known to be up to date."""
    refusals: int = 0
    """Refused requests in a row."""
    result: int | None = None
    """Gateway result of the last refusal; none without an answer."""

    @property
    def live(self) -> bool:
        """Return whether the value changes all the time."""
        return self.spec.value_id in LIVE_VALUE_IDS

    def observe(
        self, reported: PropertyValue | None, now: float, *, watched: bool
    ) -> bool:
        """Take over the reported value and return whether there is one.

        A requested value is as old as its request, which may have been before
        an interruption. Any other change was caused by another client.
        """
        if reported is None or not reported.value:
            # The gateway may leave out a value while it fetches a new one.
            return False
        if self.requested_at is not None:
            self.confirmed_at = self.requested_at
            self.requested_at = None
        elif watched and self.current is not None and reported != self.current:
            self.confirmed_at = now
        self.current = reported
        return True


@dataclass(slots=True, eq=False)
class UnitState:
    """What is known about the answers of one unit."""

    name: str
    values: dict[ValueId, ValueState]
    responding: bool | None = None
    silent_rounds: int = 0
    """Rounds in a row without any answer."""
    retry_at: float = 0.0
    logged_problem: str | None = None

    @classmethod
    def create(cls, name: str, profile: UnitProfile) -> UnitState:
        """Start with every value due."""
        return cls(name, {spec.value_id: ValueState(spec) for spec in profile.values})

    @property
    def refused(self) -> tuple[ValueId, ...]:
        """Return the values that were refused repeatedly."""
        return tuple(
            value_id for value_id, value in self.values.items() if value.refusals > 1
        )

    @property
    def known(self) -> int:
        """Return how many of the values the gateway reported."""
        return sum(value.current is not None for value in self.values.values())

    def next_due(self) -> float:
        """Return when the unit should be asked again."""
        return max(self.retry_at, min(value.due for value in self.values.values()))

    def due_values(self, now: float, live_interval: float) -> list[ValueState]:
        """Return what to request now, the most promising values first.

        Live values that become due soon are requested along with the others,
        so the values of a unit stay together. A silent unit is only asked for
        a few values, among them one that was refused before.
        """
        if self.retry_at > now:
            return []
        values = sorted(
            self.values.values(),
            key=lambda value: (value.refusals > 0, value.current is None),
        )
        if self.silent_rounds:
            doubtful = [value for value in values if value.refusals]
            others = values[: len(values) - len(doubtful)]
            count = min(len(others), REFUSALS_PER_ROUND - bool(doubtful))
            return [
                *self._some(others, count),
                *self._some(doubtful, REFUSALS_PER_ROUND - count),
            ]
        if all(value.due > now for value in values):
            return []
        soon = now + live_interval / 4
        return [
            value
            for value in values
            if value.due <= (soon if value.live and not value.refusals else now)
        ]

    def _some(self, values: list[ValueState], count: int) -> list[ValueState]:
        """Return a few of the values, others in each silent round."""
        start = self.silent_rounds * count
        return [
            values[(start + index) % len(values)]
            for index in range(min(count, len(values)))
        ]

    def try_again(self, now: float) -> None:
        """Ask for what was refused without waiting any longer."""
        self.retry_at = 0.0
        self.silent_rounds = 0
        for value in self.values.values():
            if value.refusals:
                value.refusals = 1
                value.due = now


@dataclass(slots=True)
class TelemetryStatistics:
    """Radio traffic caused by this client, for the diagnostics."""

    requests: int = 0
    refusals: int = 0
    lost: int = 0
    last_round_seconds: float | None = None
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=5000))

    def note_request(self, now: float) -> None:
        """Count one value requested by radio."""
        self.requests += 1
        self.recent.append(now)

    def last_hour(self, now: float) -> int:
        """Return how many values were requested during the last hour."""
        return sum(1 for moment in self.recent if now - moment <= 60 * 60)


class Telemetry:
    """Request the values of all units and keep track of their answers."""

    def __init__(
        self,
        connection: GatewayConnection,
        *,
        live_interval: float = DEFAULT_LIVE_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.live_interval = live_interval
        self.statistics = TelemetryStatistics()
        self._connection = connection
        self._clock = clock
        self._units: dict[DeviceKey, UnitState] = {}
        self._observed_at: float | None = None
        self._restarted_at: float | None = None

    @property
    def units(self) -> dict[DeviceKey, UnitState]:
        """Return the state of each unit, for the diagnostics."""
        return self._units

    # --- reported values ----------------------------------------------------

    def observe(self, rooms: Iterable[Room]) -> tuple[Room, ...]:
        """Take over what the gateway reports and return the usable values."""
        now = self._clock()
        watched = self._observed_at is not None and now - self._observed_at <= WATCH_GAP
        self._observed_at = now
        connected: set[DeviceKey] = set()
        result: list[Room] = []
        for room in rooms:
            devices: list[AttachedDevice] = []
            for device in room.devices:
                profile = profile_of(device)
                if profile is None:
                    devices.append(device)
                    continue
                connected.add(device.key)
                unit = self._units.get(device.key)
                if unit is None:
                    unit = UnitState.create(room.name, profile)
                    self._units[device.key] = unit
                unit.name = room.name
                devices.append(self._usable(unit, device, now, watched=watched))
            result.append(replace(room, devices=tuple(devices)))
        for key in self._units.keys() - connected:
            del self._units[key]
        return tuple(result)

    def _usable(
        self, unit: UnitState, device: AttachedDevice, now: float, *, watched: bool
    ) -> AttachedDevice:
        """Return the device with the values that are fit to be shown."""
        live_age = max(LIVE_MAXIMUM_AGE, 3 * self.live_interval)
        properties = {
            value_id: value
            for value_id, value in device.properties.items()
            if value_id not in unit.values
        }
        for value_id, value in unit.values.items():
            reported = value.observe(
                device.properties.get(value_id), now, watched=watched
            )
            if value.current is None:
                continue
            age = now - value.confirmed_at if value.confirmed_at is not None else None
            if value.live:
                usable = age is not None and age <= live_age
            else:
                usable = reported or (age is not None and age <= SLOW_MAXIMUM_AGE)
            if usable:
                properties[value_id] = value.current
        return replace(
            device,
            properties=properties,
            responding=unit.responding,
            refused_values=unit.refused,
        )

    # --- schedule -----------------------------------------------------------

    def next_due(self) -> float | None:
        """Return the seconds until the next request, if any unit is known."""
        if not self._units:
            return None
        due = min(unit.next_due() for unit in self._units.values())
        return max(0.0, due - self._clock())

    def expedite(
        self, key: DeviceKey, specs: Iterable[PropertySpec], delay: float = 0.0
    ) -> None:
        """Request some values of a unit earlier than planned."""
        unit = self._units.get(key)
        if unit is None:
            return
        moment = self._clock() + delay
        for spec in specs:
            value = unit.values.get(spec.value_id)
            if value is not None and not value.refusals:
                value.due = min(value.due, moment)

    def restart(self) -> None:
        """Ask again for what was refused, after a restart of the gateway.

        Units that did not answer before may do so again. The values the
        gateway forgot are requested when they are due; until then the last
        ones are shown.
        """
        now = self._clock()
        if self._restarted_at is not None and now - self._restarted_at < RESTART_PAUSE:
            return
        self._restarted_at = now
        for unit in self._units.values():
            unit.try_again(now)

    # --- requests -----------------------------------------------------------

    async def read(self, rooms: Iterable[Room]) -> bool:
        """Request every value that is due and return whether any was accepted.

        The gateway reports the values afterwards with the rooms. Without a
        connection a TransportError is raised, and the rest stays due.
        """
        started = self._clock()
        plan = [
            (unit, device, values)
            for room in rooms
            for device in room.devices
            if (unit := self._units.get(device.key)) is not None
            and (values := unit.due_values(started, self.live_interval))
        ]
        # Units that answered the most come first.
        plan.sort(key=lambda item: (item[0].silent_rounds, -item[0].known))
        accepted = False
        for unit, device, values in plan:
            accepted |= await self._read_unit(unit, device, values)
        if plan:
            self.statistics.last_round_seconds = self._clock() - started
        return accepted

    async def read_back(
        self,
        device: AttachedDevice,
        written: PropertySpec,
        related: Iterable[PropertySpec] = (),
    ) -> None:
        """Request a value that a command wrote, and others shown with it.

        Only a missing answer for the written value is raised. Others the unit
        refused before are left out.
        """
        unit = self._units.get(device.key)
        if unit is None or written.value_id not in unit.values:
            raise ProtocolError(f"the unit is not asked for its {written.name}")
        values = [unit.values[written.value_id]]
        values += [
            value
            for spec in related
            if spec is not written
            and (value := unit.values.get(spec.value_id)) is not None
            and not value.refusals
        ]
        accepted, error = await self._request_sequence(device, values, Priority.COMMAND)
        for value in values[:accepted]:
            self._accept(value)
        if error is not None and not accepted:
            raise error

    async def _read_unit(
        self, unit: UnitState, device: AttachedDevice, values: list[ValueState]
    ) -> bool:
        """Request values of one unit, going on after a refused one."""
        remaining = deque(values)
        refused: list[ValueState] = []
        answered = complete = False
        try:
            while remaining and len(refused) < REFUSALS_PER_ROUND:
                batch = self._next_batch(remaining)
                accepted, error = await self._request_sequence(device, batch)
                for value in batch[:accepted]:
                    self._accept(value)
                if accepted and unit.silent_rounds:
                    # It answers again, so everything else that is due follows.
                    unit.silent_rounds = 0
                    remaining = deque(
                        value
                        for value in unit.due_values(self._clock(), self.live_interval)
                        if value not in batch and value not in refused
                    )
                answered = answered or accepted > 0
                if error is not None:
                    refused += batch[accepted : accepted + 1]
                    remaining.extendleft(reversed(batch[accepted + 1 :]))
                    for value in batch[accepted : accepted + 1]:
                        value.result = getattr(error, "result", None)
                if isinstance(error, NoResponseError):
                    break
            complete = True
        finally:
            # Without a connection the rest stays due.
            self._conclude(
                unit, refused, remaining if complete else (), answered=answered
            )
        return answered

    @staticmethod
    def _next_batch(remaining: deque[ValueState]) -> list[ValueState]:
        """Take values for one sequence; a doubtful one is requested alone."""
        batch = [remaining.popleft()]
        while (
            remaining
            and not batch[0].refusals
            and not remaining[0].refusals
            and len(batch) < SEQUENCE_LENGTH
        ):
            batch.append(remaining.popleft())
        return batch

    def _accept(self, value: ValueState) -> None:
        now = self._clock()
        value.answered = True
        value.requested_at = now
        value.refusals = 0
        value.result = None
        value.due = now + (self.live_interval if value.live else SLOW_INTERVAL)

    def _conclude(
        self,
        unit: UnitState,
        refused: list[ValueState],
        postponed: Iterable[ValueState],
        *,
        answered: bool,
    ) -> None:
        """Plan the next requests after a unit was asked."""
        now = self._clock()
        if answered:
            unit.responding = True
        if (
            refused
            and not answered
            and (
                unit.silent_rounds
                # Any other value says nothing about the unit: it was refused
                # before, or the unit may not have it.
                or any(
                    not value.refusals and (value.answered or not unit.responding)
                    for value in refused
                )
            )
        ):
            unit.silent_rounds += 1
            unit.retry_at = now + pause_after(SILENT_PAUSES, unit.silent_rounds)
            if unit.silent_rounds > 1:
                # A single failure can also be a lost connection.
                unit.responding = False
        else:
            for value in refused:
                value.refusals += 1
                known = value.answered or value.current is not None
                value.due = now + pause_after(
                    REFUSED_PAUSES[:1] if known else REFUSED_PAUSES, value.refusals
                )
            for value in postponed:
                value.due = max(value.due, now + ROUND_PAUSE)
        self._log_problem(unit, refused)

    async def _request_sequence(
        self,
        device: AttachedDevice,
        values: Sequence[ValueState],
        priority: Priority = Priority.TELEMETRY,
    ) -> tuple[int, GatewayResponseError | NoResponseError | None]:
        """Request values in one sequence and return how many were accepted.

        The error tells why the sequence was not completed.
        """
        requests = _sequence(device, [value.spec for value in values])
        accepted = 0
        error: GatewayResponseError | NoResponseError | None = None
        try:
            async with self._connection.turn(
                priority, patience=RECONNECT_PATIENCE
            ) as turn:
                for body in requests:
                    self.statistics.note_request(self._clock())
                    await turn.request(
                        OperationType.DEVICE_PROPERTIES_REQUEST,
                        body,
                        timeout=REQUEST_TIMEOUT,
                    )
                    accepted += 1
        except GatewayResponseError as err:
            self.statistics.refusals += 1
            error = err
        except NoResponseError as err:
            self.statistics.lost += 1
            error = err
        # A single value is requested twice, at the start and at the finish.
        return min(accepted, len(values)), error

    def _log_problem(self, unit: UnitState, refused: list[ValueState]) -> None:
        """Log once when a unit stops or starts answering."""
        if unit.responding is None:
            return
        problem: str | None = None
        if not unit.responding:
            problem = "silent"
        elif unit.refused:
            problem = ", ".join(unit.values[item].spec.name for item in unit.refused)
        if problem == unit.logged_problem:
            return
        unit.logged_problem = problem
        if not unit.responding:
            results = sorted({str(value.result) for value in refused})
            _LOGGER.warning(
                "The ventilation unit in %s does not answer requests for its values "
                "(gateway result %s); it is asked less often until it does",
                unit.name,
                ", ".join(results),
            )
        elif problem:
            _LOGGER.info(
                "The ventilation unit in %s does not report: %s", unit.name, problem
            )
        else:
            _LOGGER.info("The ventilation unit in %s answers all requests", unit.name)
