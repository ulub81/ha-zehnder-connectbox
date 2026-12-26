"""Commands of the official app, sent to one paired ConnectBox."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import replace
from typing import Any

from .connection import Priority, Turn
from .const import SENSOR_MODE_LEVEL, VENTILATION_LEVELS
from .errors import (
    CertificateMismatchError,
    CommandValidationError,
    ConnectBoxError,
    GatewayResponseError,
    NoResponseError,
    ProtocolError,
    TransportError,
)
from .firmware import FirmwarePackage
from .models import (
    AttachedDevice,
    DayPlan,
    Room,
    RunMode,
    RunState,
    ScheduledFunction,
    SummerVentilationSettings,
    TemperatureMode,
    Unit,
    WeekPlan,
)
from .profiles import (
    BATH_FUNCTION,
    BOOST_DURATION_MAXIMUM,
    BOOST_DURATION_MINIMUM,
    BOOST_DURATION_STEP,
    FILTER_MAXIMUM,
    FILTER_REMAINING,
    FILTER_RUNTIME,
    LEVEL_ONE_RUNTIME,
    LEVEL_ONE_RUNTIME_VALUES,
    SUMMER_VENTILATION_ROLE,
    SUMMER_VENTILATION_ROLES,
    PropertySpec,
    level_one_runtime,
    settings_verified,
    summer_ventilation_role,
    supports_boost,
    supports_filter_reset,
    supports_sensor_mode,
)
from .protocol import (
    ROOM_BOOST_DURATION,
    UPGRADE_BLOCK_SIZE,
    OperationType,
    UpgradeCommand,
    decode_day_plan_confirm,
    decode_site_info,
    decode_week_plan_confirm,
    encode_active_week_plan,
    encode_day_plan,
    encode_filter_reset_room,
    encode_plan_id,
    encode_property_update,
    encode_remote_access,
    encode_room_boost,
    encode_room_level,
    encode_room_number_update,
    encode_room_settings,
    encode_run_state,
    encode_site_info,
    encode_standby_time_range,
    encode_summer_ventilation_settings,
    encode_upgrade,
    encode_week_plan,
)
from .reader import ConnectBoxReader

# A command waits this long for a connection the gateway refuses, for example
# because it is restarting.
COMMAND_PATIENCE = 20.0
# After a command, the state is read until it shows the change.
SETTLE_INTERVAL = 0.5
SETTLE_TIMEOUT = 10.0
LEVEL_SETTLE_TIMEOUT = 5.0
SUMMER_SETTLE_TIMEOUT = 8.0
FILTER_SETTLE_TIMEOUT = 5.0
# A started boost may end this many seconds later than the room's duration
# allows (clock differences) before it is stopped again as unexpected.
BOOST_END_TOLERANCE = 300
# The app waits at least a minute for the answer to each firmware block.
UPGRADE_REQUEST_TIMEOUT = 60.0
UPGRADE_ABORT_TIMEOUT = 4.0
# The run-state update carries the user location next to the run mode. The
# app's manual mode offers the situations at home and away.
LOCATION_HOME = 1
LOCATION_AWAY = 2
SITUATION_LOCATIONS: dict[int, int] = {
    TemperatureMode.AWAKE: LOCATION_HOME,
    TemperatureMode.AWAY: LOCATION_AWAY,
}
# Gateway results of the app's enumeration (BAD_REQUEST, NOT_EXIST, LOCKED).
RESULT_BAD_REQUEST = 1
RESULT_NOT_EXIST = 7
RESULT_LOCKED = 9
# Read back together with the value a command wrote.
UNIT_SETTINGS = (LEVEL_ONE_RUNTIME, BATH_FUNCTION, SUMMER_VENTILATION_ROLE)
FILTER_COUNTERS = (FILTER_RUNTIME, FILTER_REMAINING, FILTER_MAXIMUM)


@contextmanager
def _after_a_change() -> Iterator[None]:
    """Do not report a change as refused or not sent if reading it back failed."""
    try:
        yield
    except CertificateMismatchError:
        raise
    except (GatewayResponseError, TransportError) as err:
        raise NoResponseError("the change could not be read back") from err


def _function_order(item: ScheduledFunction) -> tuple[int, int, int, int, int]:
    return (
        item.start_minute,
        item.function,
        item.duration_minutes,
        item.room_id,
        item.device_id,
    )


class ConnectBoxClient(ConnectBoxReader):
    """Reads the state of a ConnectBox and changes it.

    Every command is confirmed by what the ConnectBox reports afterwards.
    Commands for different rooms run side by side and share these reads.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Commands that read, change and write the same data exclude each other.
        self._system_lock = asyncio.Lock()
        self._room_locks: dict[int, asyncio.Lock] = {}

    # --- helpers ------------------------------------------------------------

    async def _write(
        self, request: OperationType, body: bytes, *, repeat: bool = True
    ) -> bytes:
        """Send a change before anything else that waits for the connection."""
        return await self.connection.request(
            request,
            body,
            priority=Priority.COMMAND,
            patience=COMMAND_PATIENCE,
            repeat=repeat,
        )

    async def _read_for_command(self) -> RunState:
        """Read the state a command depends on."""
        await self._read_state(Priority.COMMAND, patience=COMMAND_PATIENCE)
        return self._state

    async def _shown(
        self, condition: Callable[[], bool], timeout: float | None = None
    ) -> bool:
        """Read the state until it shows a change; return whether it did."""
        deadline = time.monotonic() + (SETTLE_TIMEOUT if timeout is None else timeout)
        while True:
            with _after_a_change():
                await self._read_for_command()
            if condition():
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(SETTLE_INTERVAL)

    @asynccontextmanager
    async def _room_command(self, room_id: int) -> AsyncIterator[Room]:
        """Read a room and keep other commands from writing it meanwhile."""
        async with self._room_locks.setdefault(room_id, asyncio.Lock()):
            await self._read_for_command()
            room = self._room(room_id)
            if room is None:
                raise CommandValidationError("room_unavailable")
            yield room

    @asynccontextmanager
    async def _unit_command(self, device_id: int) -> AsyncIterator[Unit]:
        """Read a unit and keep other commands from writing its room meanwhile."""
        known = self._unit(device_id)
        if known is None:
            raise CommandValidationError("device_unavailable")
        async with self._room_command(known.room.room_id):
            unit = self._unit(device_id)
            if unit is None:
                raise CommandValidationError("device_unavailable")
            yield unit

    @asynccontextmanager
    async def _command_turn(self) -> AsyncIterator[Turn]:
        """Keep the connection for a command of several requests."""
        async with self.connection.turn(
            Priority.COMMAND, patience=COMMAND_PATIENCE
        ) as turn:
            yield turn

    @staticmethod
    @asynccontextmanager
    async def _locked(
        turn: Turn,
        lock: OperationType,
        release: OperationType,
        body: bytes = b"",
        *,
        refusals: dict[int, str],
    ) -> AsyncIterator[None]:
        """Hold a lock on the gateway, like the app does while editing.

        The refusals name what is told for the results of the lock request.
        """
        try:
            await turn.request(lock, body)
        except GatewayResponseError as err:
            if err.result in refusals:
                raise CommandValidationError(refusals[err.result]) from err
            raise
        try:
            yield
        finally:
            try:
                await turn.request(release, body)
            except ConnectBoxError:
                # Ending the connection releases the lock as well.
                turn.spoiled = True

    # --- operating mode and situation ---------------------------------------

    async def set_run_mode(self, mode: RunMode) -> None:
        """Select an operating mode of the whole system."""
        async with self._system_lock:
            await self._apply_run_mode(mode)

    async def wake(self, mode: RunMode) -> None:
        """Leave standby with the given mode, unless that has happened."""
        if self._state.run_mode != RunMode.OFF:
            return
        async with self._system_lock:
            if (await self._read_for_command()).run_mode == RunMode.OFF:
                await self._apply_run_mode(mode)

    async def _apply_run_mode(self, mode: RunMode) -> None:
        await self._write(
            OperationType.SET_RUN_STATE_REQUEST, encode_run_state(int(mode))
        )
        if not await self._shown(lambda: self._state.run_mode == mode):
            raise ProtocolError(f"gateway reported run mode {self._state.run_mode}")

    async def set_situation(self, temperature_mode: int) -> None:
        """Select a situation of the manual mode."""
        location = SITUATION_LOCATIONS.get(temperature_mode)
        if location is None:
            raise CommandValidationError("situation_not_selectable")
        async with self._system_lock:
            await self._write(
                OperationType.SET_RUN_STATE_REQUEST,
                encode_run_state(int(RunMode.MANUAL), location),
            )

            def applied() -> bool:
                return (self._state.run_mode, self._state.temperature_mode) == (
                    RunMode.MANUAL,
                    temperature_mode,
                )

            if not await self._shown(applied):
                raise ProtocolError(
                    f"gateway reported run mode {self._state.run_mode} and "
                    f"situation {self._state.temperature_mode}"
                )

    async def set_presence(self, home: bool) -> None:
        """Switch between at home and away while the schedule keeps running.

        Tapping the house on the app's start screen in schedule operation
        changed the situation to away and back; the run state reported the
        change as made by the user (field 3 = 2) and the mode stayed
        automatic. The same update as the app's mode change is sent with the
        automatic mode and the location.
        """
        async with self._system_lock:
            if (await self._read_for_command()).run_mode != RunMode.AUTOMATIC:
                raise CommandValidationError("presence_needs_schedule")
            await self._write(
                OperationType.SET_RUN_STATE_REQUEST,
                encode_run_state(
                    int(RunMode.AUTOMATIC), LOCATION_HOME if home else LOCATION_AWAY
                ),
            )

            def applied() -> bool:
                away = self._state.temperature_mode == TemperatureMode.AWAY
                return self._state.run_mode == RunMode.AUTOMATIC and away is not home

            if not await self._shown(applied):
                raise ProtocolError("gateway did not report the presence")

    # --- summer ventilation -------------------------------------------------

    async def _summer_settings_for_command(self) -> SummerVentilationSettings | None:
        """Read the global summer function setting when supported."""
        try:
            body = await self.connection.request(
                OperationType.SUMMER_VENTILATION_REQUEST,
                priority=Priority.COMMAND,
                patience=COMMAND_PATIENCE,
                repeat=True,
            )
        except GatewayResponseError as err:
            if err.result in (RESULT_BAD_REQUEST, RESULT_NOT_EXIST):
                return None
            raise
        self._store_summer_settings(body)
        return self._summer_settings

    async def set_summer_ventilation(self, enabled: bool) -> None:
        """Start or stop the configured summer interval of all units."""
        async with self._system_lock:
            before = await self._read_for_command()
            if not self._supports_summer:
                raise CommandValidationError("summer_not_supported")
            settings = await self._summer_settings_for_command()
            if enabled:
                if settings is None or not settings.enabled:
                    raise CommandValidationError("summer_disabled")
                if not settings.duration_valid:
                    raise CommandValidationError("summer_duration_unavailable")
            if before.run_mode not in (RunMode.AUTOMATIC, RunMode.MANUAL):
                raise CommandValidationError("summer_mode_unavailable")
            if before.temperature_mode in (
                TemperatureMode.AWAKE,
                TemperatureMode.ASLEEP,
            ):
                location = LOCATION_HOME
            elif before.temperature_mode == TemperatureMode.AWAY:
                location = LOCATION_AWAY
            else:
                raise CommandValidationError("situation_unavailable")
            running = before.summer_ventilation_running(time.time())
            if before.summer_ventilation is None or (enabled and running is None):
                raise CommandValidationError("summer_state_unavailable")
            if running if enabled else before.summer_ventilation_stopped:
                return

            await self._write(
                OperationType.SET_RUN_STATE_REQUEST,
                encode_run_state(before.run_mode, location, summer_active=enabled),
            )

            def applied() -> bool:
                state = self._state
                if (state.run_mode, state.temperature_mode) != (
                    before.run_mode,
                    before.temperature_mode,
                ):
                    raise ProtocolError(
                        "run mode or situation changed during summer ventilation"
                    )
                if enabled:
                    return state.summer_ventilation_running(time.time()) is True
                return state.summer_ventilation_stopped

            if not await self._shown(applied, SUMMER_SETTLE_TIMEOUT):
                raise ProtocolError("summer ventilation write was not confirmed")

    async def set_summer_configuration(
        self, *, enabled: bool | None = None, duration_hours: int | None = None
    ) -> None:
        """Change one global summer setting while preserving the other."""
        if (enabled is None and duration_hours is None) or not isinstance(
            enabled, bool | None
        ):
            raise CommandValidationError("invalid_summer_configuration")
        if duration_hours is not None and (
            isinstance(duration_hours, bool)
            or not isinstance(duration_hours, int)
            or not 1 <= duration_hours <= 24
        ):
            raise CommandValidationError("invalid_summer_duration")
        async with self._system_lock:
            before = await self._read_for_command()
            if not self._supports_summer:
                raise CommandValidationError("summer_not_supported")
            settings = await self._summer_settings_for_command()
            if settings is None or settings.duration_hours is None:
                raise CommandValidationError("summer_settings_unavailable")
            if not settings.duration_valid:
                raise CommandValidationError("summer_duration_unavailable")
            if before.summer_ventilation is not False:
                raise CommandValidationError("summer_running")
            hours = settings.duration_hours
            target = SummerVentilationSettings(
                settings.enabled if enabled is None else enabled,
                hours if duration_hours is None else duration_hours,
            )
            if target == settings:
                return
            await self._write(
                OperationType.SET_SUMMER_VENTILATION_REQUEST,
                encode_summer_ventilation_settings(
                    target.enabled, target.duration_hours or hours
                ),
            )
            if await self._summer_settings_for_command() != target:
                raise ProtocolError(
                    "summer ventilation configuration was not confirmed"
                )
            after = await self._read_for_command()
            if (
                after.run_mode != before.run_mode
                or after.temperature_mode != before.temperature_mode
                or after.summer_ventilation is not False
            ):
                raise ProtocolError("run state changed during summer configuration")

    # --- rooms --------------------------------------------------------------

    async def set_level(
        self, room_id: int, level: int, temperature_mode: int | None = None
    ) -> None:
        """Set a room's level for the active or a given situation."""
        if level not in VENTILATION_LEVELS and level != SENSOR_MODE_LEVEL:
            raise CommandValidationError("invalid_level")
        async with self._room_command(room_id) as room:
            if level == 0 and not any(
                device.level_zero_supported for device in room.devices
            ):
                raise CommandValidationError("level_zero_unsupported")
            if level == SENSOR_MODE_LEVEL and not any(
                supports_sensor_mode(room, device) for device in room.devices
            ):
                raise CommandValidationError("sensor_board_unavailable")
            active_mode = self._state.temperature_mode
            mode = active_mode if temperature_mode is None else temperature_mode
            if temperature_mode is not None and room.configured_level(mode) is None:
                raise CommandValidationError("situation_not_configured")
            await self._write(
                OperationType.SET_ROOM_VALUE_REQUEST,
                encode_room_level(room, mode, level),
            )

            def applied() -> bool:
                current = self._room(room_id)
                if mode == active_mode:
                    # The units apply a new level over the radio link, so the
                    # room's target level can lag behind the confirmed write.
                    return current is None or current.target_level in (None, level)
                if current is None:
                    raise ProtocolError("room is no longer available")
                return current.configured_level(mode) == level

            shown = await self._shown(applied, LEVEL_SETTLE_TIMEOUT)
            if not shown and mode != active_mode:
                raise ProtocolError(
                    "gateway did not report the configured situation level"
                )

    async def set_boost_duration(self, room_id: int, minutes: int) -> None:
        """Write a room's boost duration.

        The room is written back as read with only its boost duration
        (field 22) changed; the app showed the written value on the room's
        settings page. The app offers 15 to 120 minutes in steps of 15.
        """
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not BOOST_DURATION_MINIMUM <= minutes <= BOOST_DURATION_MAXIMUM
            or minutes % BOOST_DURATION_STEP
        ):
            raise CommandValidationError("invalid_boost_duration")
        async with self._room_command(room_id) as room:
            self._check_boost(room)
            if room.boost_active(time.time()):
                raise CommandValidationError("boost_active")
            await self._write(
                OperationType.SET_ROOM_REQUEST,
                encode_room_number_update(room, {ROOM_BOOST_DURATION: minutes}),
            )

            def applied() -> bool:
                current = self._room(room_id)
                return current is not None and current.boost_duration == minutes

            if not await self._shown(applied):
                raise ProtocolError("gateway did not report the written boost duration")

    async def set_boost(self, room_id: int, active: bool) -> None:
        """Start a boost for the room's duration or stop it, as the app does.

        The app sends a room-value update with field 15 set to the end of the
        boost as Unix time, or to 0 to end it early. The write is confirmed by
        the end the room reports afterwards (room field 18). A reported end
        later than the duration allows is stopped again and reported.
        """
        async with self._room_command(room_id) as room:
            self._check_boost(room)
            now = time.time()
            if room.boost_active(now) is active:
                return
            until = 0
            if active:
                if self._state.run_mode not in (RunMode.AUTOMATIC, RunMode.MANUAL):
                    raise CommandValidationError("boost_mode_unavailable")
                duration = room.boost_duration
                if (
                    duration is None
                    or not BOOST_DURATION_MINIMUM <= duration <= BOOST_DURATION_MAXIMUM
                ):
                    raise CommandValidationError("boost_duration_unavailable")
                until = int(now) + duration * 60
            await self._write(
                OperationType.SET_ROOM_VALUE_REQUEST, encode_room_boost(room_id, until)
            )

            def applied() -> bool:
                current = self._room(room_id)
                return (
                    current is not None and current.boost_active(time.time()) is active
                )

            if not await self._shown(applied):
                raise ProtocolError(
                    f"gateway did not {'start' if active else 'stop'} the boost"
                )
            current = self._room(room_id)
            reported = (current.boost_until or 0) if current is not None else 0
            if active and reported > until + BOOST_END_TOLERANCE:
                # Do not leave a boost running longer than the room allows.
                await self._write(
                    OperationType.SET_ROOM_VALUE_REQUEST, encode_room_boost(room_id, 0)
                )
                await self._read_for_command()
                raise ProtocolError("gateway reported an unexpected boost end")

    @staticmethod
    def _check_boost(room: Room) -> None:
        """Refuse a room whose units do not offer the boost."""
        if not any(supports_boost(room, device) for device in room.devices):
            raise CommandValidationError("boost_unsupported")

    async def set_room_settings(
        self, room_id: int, *, name: str | None = None, room_type: int | None = None
    ) -> None:
        """Change a room's name or type, as on the app's room page."""
        async with self._room_command(room_id) as room:
            await self._write(
                OperationType.SET_ROOM_REQUEST,
                encode_room_settings(room, name=name, room_type=room_type),
            )

            def applied() -> bool:
                current = self._room(room_id)
                return (
                    current is not None
                    and (name is None or current.name == name)
                    and (room_type is None or current.room_type == room_type)
                )

            if not await self._shown(applied):
                raise ProtocolError("gateway did not report the written room settings")

    # --- units --------------------------------------------------------------

    async def reset_filter_timer(self, device_id: int) -> None:
        """Acknowledge a filter replacement and reset the unit's runtime.

        The room is written with the acknowledgement of the filter warning, as
        the official app does, then the runtime is set to zero. A write must be
        verified promptly, so the unit has to report the new runtime.
        """
        async with self._unit_command(device_id) as unit:
            if not settings_verified(unit.device):
                raise CommandValidationError("filter_reset_unsupported")
            key = unit.device.reported_key(FILTER_RUNTIME.value_id)
            if key is None or not supports_filter_reset(unit.device):
                raise CommandValidationError("filter_runtime_unavailable")
            zero = bytes(FILTER_RUNTIME.length)
            await self._write(
                OperationType.SET_ROOM_REQUEST,
                encode_filter_reset_room(unit.room, device_id),
            )
            await self._write(
                OperationType.SET_DEVICE_PROPERTIES_REQUEST,
                encode_property_update(device_id, key, zero),
            )
            await self._read_back(
                unit.device,
                FILTER_RUNTIME,
                zero,
                FILTER_COUNTERS,
                timeout=FILTER_SETTLE_TIMEOUT,
            )

    async def set_summer_ventilation_role(self, device_id: int, role: int) -> None:
        """Write a unit's role in the summer ventilation.

        The official app sets the role on the unit's settings page; the value
        written from here showed there. It is refused while a summer interval
        runs.
        """
        if role not in SUMMER_VENTILATION_ROLES:
            raise CommandValidationError("invalid_summer_role")
        async with self._unit_command(device_id) as unit:
            if self._state.summer_ventilation:
                raise CommandValidationError("summer_role_interval_active")
            if not settings_verified(unit.device):
                raise CommandValidationError("summer_role_unsupported")
            if summer_ventilation_role(unit.device) is None:
                raise CommandValidationError("summer_role_unavailable")
            await self._write_setting(unit.device, SUMMER_VENTILATION_ROLE, role)

    async def set_level_one_runtime(self, device_id: int, minutes: int) -> None:
        """Write a unit's runtime of level 1 per hour."""
        if isinstance(minutes, bool) or minutes not in LEVEL_ONE_RUNTIME_VALUES:
            raise CommandValidationError("invalid_level_one_runtime")
        async with self._unit_command(device_id) as unit:
            if not settings_verified(unit.device):
                raise CommandValidationError("level_one_runtime_unsupported")
            if level_one_runtime(unit.device) is None:
                raise CommandValidationError("level_one_runtime_unavailable")
            await self._write_setting(unit.device, LEVEL_ONE_RUNTIME, minutes)

    async def _write_setting(
        self, device: AttachedDevice, spec: PropertySpec, value: int
    ) -> None:
        """Write a setting with the key the unit reported, and read it back."""
        key = device.reported_key(spec.value_id)
        if key is None:
            raise ProtocolError(f"the unit does not report its {spec.name}")
        raw = value.to_bytes(spec.length, "little")
        await self._write(
            OperationType.SET_DEVICE_PROPERTIES_REQUEST,
            encode_property_update(device.device_id, key, raw),
        )
        await self._read_back(device, spec, raw, UNIT_SETTINGS)

    async def _read_back(
        self,
        device: AttachedDevice,
        spec: PropertySpec,
        expected: bytes,
        related: tuple[PropertySpec, ...],
        *,
        timeout: float | None = None,
    ) -> None:
        """Request a written value from the unit and check that it took it over."""
        with _after_a_change():
            await self.telemetry.read_back(device, spec, related)

        def applied() -> bool:
            current = self._unit(device.device_id)
            return (
                current is not None
                and current.device.property_bytes(spec.value_id) == expected
            )

        if not await self._shown(applied, timeout):
            raise ProtocolError(f"the unit did not report the written {spec.name}")

    # --- schedules and absence ----------------------------------------------

    async def set_active_week_plan(self, plan_id: int) -> None:
        """Make a weekly schedule the active one, as the app's plan page does.

        The gateway confirmed the request and then reported the schedule's ID
        in the run state (field 6), together with today's daily schedule.
        """
        if self._schedules is not None and self._schedules.week_plan(plan_id) is None:
            raise CommandValidationError("week_plan_unknown")
        async with self._system_lock:
            await self._write(
                OperationType.SET_ACTIVE_WEEK_PLAN_REQUEST,
                encode_active_week_plan(plan_id),
            )
            if not await self._shown(lambda: self._state.week_plan == plan_id):
                raise ProtocolError("gateway did not activate the weekly schedule")

    async def set_absence(
        self, enabled: bool, start: int | None = None, end: int | None = None
    ) -> None:
        """Save or switch off the absence planner.

        Switched on, the gateway puts the system into frost protection for the
        period, as the app explains on the planner's page. A period that is
        not given is kept as reported; switching off sends the reported period
        with mode 0, as tested.
        """
        async with self._system_lock:
            before = await self._read_for_command()
            start = start if start is not None else before.standby_start
            end = end if end is not None else before.standby_end
            if enabled:
                if start is None or end is None:
                    raise CommandValidationError("absence_period_missing")
                if end <= start:
                    raise CommandValidationError("absence_period_invalid")
                if end <= time.time():
                    raise CommandValidationError("absence_period_past")
            await self._write(
                OperationType.SET_STANDBY_TIME_RANGE_REQUEST,
                encode_standby_time_range(enabled, start or 0, end or 0),
            )

            def applied() -> bool:
                state = self._state
                if not enabled:
                    return state.absence_planned is False
                return state.absence_planned is True and (
                    state.standby_start,
                    state.standby_end,
                ) == (start, end)

            if not await self._shown(applied):
                raise ProtocolError("gateway did not report the absence planner")

    async def save_day_plan(self, plan: DayPlan) -> int:
        """Add (plan ID 0) or replace a daily schedule and return its ID.

        A change is made under the schedule's lock, like the app does, so a
        plan another client is editing is refused. The stored schedule is read
        back from the schedule list, which also holds the timed functions.
        """
        plan = replace(
            plan,
            slots=tuple(sorted(plan.slots)),
            functions=tuple(sorted(plan.functions, key=_function_order)),
        )
        plan_id = plan.plan_id
        async with self._command_turn() as turn:
            if plan_id == 0:
                # The gateway dropped the timed functions of a new plan; it
                # kept them when the plan was changed, so they are added with
                # a change right after the plan was created.
                plan_id = decode_day_plan_confirm(
                    await turn.request(
                        OperationType.ADD_DAY_PLAN_REQUEST,
                        encode_day_plan(replace(plan, functions=())),
                    )
                ).plan_id
            if plan.plan_id or plan.functions:
                async with self._plan_lock(turn, plan_id, week=False):
                    await turn.request(
                        OperationType.SET_DAY_PLAN_REQUEST,
                        encode_day_plan(replace(plan, plan_id=plan_id)),
                    )
            await self._read_schedules(turn)
        stored = self._schedules.day_plan(plan_id) if self._schedules else None
        if (
            stored is None
            or stored.name != plan.name
            or tuple(sorted(stored.slots)) != plan.slots
            or tuple(sorted(stored.functions, key=_function_order)) != plan.functions
        ):
            raise ProtocolError("gateway did not store the daily schedule as written")
        await self._read_for_command()
        return plan_id

    async def save_week_plan(self, plan: WeekPlan) -> int:
        """Add (plan ID 0) or replace a weekly schedule and return its ID."""
        plan_id = plan.plan_id
        async with self._command_turn() as turn:
            if plan_id == 0:
                plan_id = decode_week_plan_confirm(
                    await turn.request(
                        OperationType.ADD_WEEK_PLAN_REQUEST, encode_week_plan(plan)
                    )
                ).plan_id
            else:
                async with self._plan_lock(turn, plan_id, week=True):
                    await turn.request(
                        OperationType.SET_WEEK_PLAN_REQUEST, encode_week_plan(plan)
                    )
            await self._read_schedules(turn)
        stored = self._schedules.week_plan(plan_id) if self._schedules else None
        if stored is None or (stored.name, stored.days) != (plan.name, plan.days):
            raise ProtocolError("gateway did not store the weekly schedule as written")
        await self._read_for_command()
        return plan_id

    async def remove_plan(self, plan_id: int, *, week: bool) -> None:
        """Remove a daily or weekly schedule and check that it is gone.

        The gateway refused (result 12) to remove a daily schedule that a
        weekly schedule still used.
        """
        async with self._command_turn() as turn:
            async with self._plan_lock(turn, plan_id, week=week):
                await turn.request(
                    OperationType.REMOVE_WEEK_PLAN_REQUEST
                    if week
                    else OperationType.REMOVE_DAY_PLAN_REQUEST,
                    encode_plan_id(plan_id),
                )
            await self._read_schedules(turn)
        schedules = self._schedules
        if schedules is not None and (
            schedules.week_plan(plan_id) if week else schedules.day_plan(plan_id)
        ):
            raise ProtocolError("gateway still lists the removed schedule")
        await self._read_for_command()

    @asynccontextmanager
    async def _plan_lock(
        self, turn: Turn, plan_id: int, *, week: bool
    ) -> AsyncIterator[None]:
        """Hold a schedule's lock while it is changed, then release it."""
        async with self._locked(
            turn,
            OperationType.LOCK_WEEK_PLAN_REQUEST
            if week
            else OperationType.LOCK_DAY_PLAN_REQUEST,
            OperationType.RELEASE_WEEK_PLAN_REQUEST
            if week
            else OperationType.RELEASE_DAY_PLAN_REQUEST,
            encode_plan_id(plan_id),
            refusals={RESULT_LOCKED: "plan_locked", RESULT_NOT_EXIST: "plan_unknown"},
        ):
            yield

    async def _read_schedules(self, turn: Turn) -> None:
        """Read the schedule list after this client changed it."""
        self._store_schedules(await turn.request(OperationType.SCHEDULES_REQUEST))
        self._data["schedules"].note_read()

    # --- system settings ----------------------------------------------------

    async def set_site_info(
        self, *, name: str | None = None, language: int | None = None
    ) -> None:
        """Change the system name or language, as the app's settings page.

        The site is read, changed under its lock like in the app, and read
        back. Country and time zone are sent back as read.
        """
        async with self._command_turn() as turn:
            async with self._locked(
                turn,
                OperationType.LOCK_SITE_REQUEST,
                OperationType.RELEASE_SITE_REQUEST,
                refusals={RESULT_LOCKED: "site_locked"},
            ):
                site = decode_site_info(
                    await turn.request(OperationType.SITE_INFO_REQUEST)
                )
                await turn.request(
                    OperationType.SET_SITE_INFO_REQUEST,
                    encode_site_info(site, name=name, language=language),
                )
            written = decode_site_info(
                await turn.request(OperationType.SITE_INFO_REQUEST)
            )
        self._site = written
        self._data["site"].note_read()
        if (name is not None and written.name != name) or (
            language is not None and written.language != language
        ):
            raise ProtocolError("gateway did not report the written site settings")

    async def set_remote_access(self, enabled: bool) -> None:
        """Switch the access over the internet."""
        async with self._system_lock:
            await self._write(
                OperationType.SET_REMOTE_ACCESS_REQUEST, encode_remote_access(enabled)
            )
            deadline = time.monotonic() + SETTLE_TIMEOUT
            while True:
                self._store_remote_access(
                    await self._write(OperationType.REMOTE_ACCESS_REQUEST, b"")
                )
                if self._remote_access is enabled:
                    return
                if time.monotonic() >= deadline:
                    raise ProtocolError(
                        "gateway did not report the written access setting"
                    )
                await asyncio.sleep(SETTLE_INTERVAL)

    async def upload_firmware(
        self, package: FirmwarePackage, progress: Callable[[int, int], None]
    ) -> None:
        """Send a firmware package to the ConnectBox as the official app does.

        The package is sent in blocks of 256 bytes, each answered by the
        gateway before the next one: the first block with the start command,
        the others with continue, and then a finish request without a block.
        The gateway checks and installs the package after the finish request
        and restarts; it then updates the units, as the app's update page
        shows. A failed upload is aborted, so the installed firmware stays.
        Nothing else is sent in between.
        """
        data = package.data
        blocks = -(-len(data) // UPGRADE_BLOCK_SIZE)
        sent = 0
        async with self._command_turn() as turn:
            try:
                while sent < blocks:
                    offset = sent * UPGRADE_BLOCK_SIZE
                    await turn.request(
                        OperationType.UPGRADE_REQUEST,
                        encode_upgrade(
                            UpgradeCommand.CONTINUE if sent else UpgradeCommand.START,
                            data[offset : offset + UPGRADE_BLOCK_SIZE],
                        ),
                        timeout=UPGRADE_REQUEST_TIMEOUT,
                    )
                    sent += 1
                    progress(sent, blocks)
                await turn.request(
                    OperationType.UPGRADE_REQUEST,
                    encode_upgrade(UpgradeCommand.FINISH),
                    timeout=UPGRADE_REQUEST_TIMEOUT,
                )
            except BaseException as err:
                if sent:
                    # Ask the gateway to drop the part it has, if it answers.
                    with suppress(ConnectBoxError):
                        await turn.request(
                            OperationType.UPGRADE_REQUEST,
                            encode_upgrade(UpgradeCommand.ABORT),
                            timeout=UPGRADE_ABORT_TIMEOUT,
                        )
                elif (
                    isinstance(err, GatewayResponseError)
                    and err.result == RESULT_LOCKED
                ):
                    raise CommandValidationError("firmware_update_locked") from err
                raise
            finally:
                # The gateway restarts after the upload.
                turn.spoiled = True
        self._request_data("version", "update")
