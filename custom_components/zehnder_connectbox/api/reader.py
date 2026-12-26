"""State of a paired ConnectBox: what it reports and what it announces.

The operating state and the rooms are read often. They are stored on the
ConnectBox, so reading them does not use the radio link. Everything else is read
in the background: the data stored on the ConnectBox when it announced a change,
and the values of the units as planned by the telemetry.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, replace
from uuid import UUID

from .connection import GatewayConnection, Priority, Turn
from .const import DEFAULT_PORT
from .errors import ProtocolError, TransportError
from .models import (
    ActionLogEntry,
    AttachedDevice,
    GatewaySnapshot,
    PairedApp,
    Room,
    RunState,
    Schedules,
    SiteInfo,
    SummerVentilationSettings,
    Unit,
    UpdateProgress,
    VersionInfo,
)
from .profiles import (
    ERROR_CODE_SPECS,
    ERROR_HOURS_SPECS,
    EXHAUST_FAN_ENABLED,
    FAN_SPECS,
    PropertySpec,
    supports_summer_ventilation,
)
from .protocol import (
    Operation,
    OperationType,
    decode_action_log,
    decode_local_time_offset,
    decode_paired_apps,
    decode_remote_access,
    decode_rooms,
    decode_run_state,
    decode_schedules,
    decode_site_info,
    decode_summer_ventilation_settings,
    decode_update_progress,
    decode_version,
)
from .telemetry import (
    DEFAULT_LIVE_INTERVAL,
    FAN_SETTLE_TIME,
    REFUSED_PAUSES,
    Telemetry,
    pause_after,
)

_LOGGER = logging.getLogger(__name__)

# The gateway announces most changes, so its data is only read again now and
# then in case an announcement was missed.
GATEWAY_DATA_INTERVAL = 15 * 60.0
SUMMER_SETTINGS_INTERVAL = 5 * 60.0
UPDATE_RUNNING_INTERVAL = 30.0
# Pause before a schedule is searched again that the gateway does not list.
UNKNOWN_PLAN_INTERVAL = 60.0
# A ConnectBox that was out of reach for this long was probably restarted.
RESTART_TIME = 45.0
HISTORY_LENGTH = 50
# These report the gateway's local time, so its offset has to be known first.
LOCAL_TIME_DATA = ("history", "users")
# The gateway logs the radio duty cycle in its history under this nickname.
DUTY_CYCLE_NICKNAME = "ComfoRF DUTY CYCLE"


def is_duty_cycle(entry: ActionLogEntry) -> bool:
    """Return whether the gateway logged its radio traffic, not a change."""
    return entry.nickname == DUTY_CYCLE_NICKNAME


@dataclass(slots=True)
class _GatewayData:
    """One kind of data stored on the gateway and when it is read again."""

    request: OperationType
    store: Callable[[bytes | None], None]
    interval: float = GATEWAY_DATA_INTERVAL
    due: float = 0.0
    read_at: float = 0.0
    failures: int = 0
    """Requests in a row that were refused or not answered."""

    def note_read(self) -> None:
        """Plan the next request after the data was read."""
        self.read_at = time.monotonic()
        self.due = self.read_at + self.interval
        self.failures = 0


class ConnectBoxReader:
    """Reads the state of a ConnectBox and keeps what it reported last."""

    def __init__(
        self,
        host: str,
        gateway_uuid: UUID,
        app_uuid: UUID,
        certificate_sha256: str,
        *,
        port: int = DEFAULT_PORT,
        live_interval: float = DEFAULT_LIVE_INTERVAL,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.connection = GatewayConnection(
            host,
            gateway_uuid,
            app_uuid,
            certificate_sha256,
            port=port,
            on_notification=self._notification_received,
            on_connected=self._connected,
        )
        self.telemetry = Telemetry(self.connection, live_interval=live_interval)
        # Called when the gateway announced a change that should be read now.
        self._on_change = on_change
        self._version: VersionInfo | None = None
        self._run_state: RunState | None = None
        self._rooms: tuple[Room, ...] = ()
        self._decoded_rooms: dict[bytes, Room] = {}
        self._summer_settings: SummerVentilationSettings | None = None
        self._schedules: Schedules | None = None
        self._action_log: tuple[ActionLogEntry, ...] | None = None
        self._logged: set[ActionLogEntry] = set()
        self._remote_access: bool | None = None
        self._site: SiteInfo | None = None
        self._paired_apps: tuple[PairedApp, ...] | None = None
        self._update_progress: UpdateProgress | None = None
        self._local_time_offset: int | None = None
        self._work = asyncio.Event()
        # State reads are numbered, so callers that wait can share one.
        self._state_lock = asyncio.Lock()
        self._state_reads_started = 0
        self._state_reads_done = 0
        self._data = {
            "time": _GatewayData(OperationType.TIME_REQUEST, self._store_time),
            "version": _GatewayData(OperationType.VERSION_REQUEST, self._store_version),
            "summer_settings": _GatewayData(
                OperationType.SUMMER_VENTILATION_REQUEST,
                self._store_summer_settings,
                SUMMER_SETTINGS_INTERVAL,
            ),
            "schedules": _GatewayData(
                OperationType.SCHEDULES_REQUEST, self._store_schedules
            ),
            "history": _GatewayData(
                OperationType.ACTION_LOG_REQUEST, self._store_history
            ),
            "remote_access": _GatewayData(
                OperationType.REMOTE_ACCESS_REQUEST, self._store_remote_access
            ),
            "site": _GatewayData(OperationType.SITE_INFO_REQUEST, self._store_site),
            "users": _GatewayData(OperationType.PAIRED_APPS_REQUEST, self._store_users),
            "update": _GatewayData(
                OperationType.UPDATE_PROGRESS_REQUEST, self._store_update
            ),
        }

    async def close(self) -> None:
        """End the connection for good."""
        await self.connection.close()

    # --- state --------------------------------------------------------------

    @property
    def snapshot(self) -> GatewaySnapshot:
        """Return everything known at the moment."""
        if self._version is None:
            raise TransportError("the version was not read yet")
        return GatewaySnapshot(
            self._version,
            self._state,
            self._rooms,
            self._summer_settings if self._supports_summer else None,
            self._schedules,
            action_log=self._action_log,
            remote_access=self._remote_access,
            site=self._site,
            paired_apps=self._paired_apps,
            update_progress=self._update_progress,
        )

    async def update(self, *, patience: float = 0.0) -> GatewaySnapshot:
        """Read the state of the system and its rooms.

        If the gateway refuses a connection, further attempts are made for the
        given number of seconds.
        """
        if self._version is None:
            self._store_version(
                await self.connection.request(
                    OperationType.VERSION_REQUEST, patience=patience, repeat=True
                )
            )
            self._data["version"].note_read()
        await self._read_state(Priority.STATE, patience=patience)
        return self.snapshot

    async def _read_state(self, priority: Priority, *, patience: float = 0.0) -> None:
        """Read the run state and the rooms.

        Callers that wait at the same time share the next read. One that is
        already under way does not count, because it may miss a change the
        caller just made.
        """
        deadline = time.monotonic() + patience
        needed = self._state_reads_started + 1
        async with self._state_lock:
            if self._state_reads_done >= needed:
                return
            self._state_reads_started += 1
            number = self._state_reads_started
            self._take_over(
                *await self.connection.run(
                    self._request_state,
                    priority,
                    patience=deadline - time.monotonic(),
                    repeat=True,
                )
            )
            self._state_reads_done = number

    async def _request_state(self, turn: Turn) -> tuple[RunState, tuple[Room, ...]]:
        run_state = decode_run_state(
            await turn.request(OperationType.RUN_STATE_REQUEST)
        )
        rooms = decode_rooms(
            await turn.request(OperationType.ROOMS_REQUEST), self._decoded_rooms
        )
        return run_state, rooms

    def _take_over(self, run_state: RunState, rooms: tuple[Room, ...]) -> None:
        """Store a new state and plan the reads that follow from its changes."""
        before, known = self._run_state, {room.room_id: room for room in self._rooms}
        units, summer = set(self.telemetry.units), self._supports_summer
        self._run_state = run_state
        self._decoded_rooms = {room.raw: room for room in rooms}
        self._rooms = self.telemetry.observe(rooms)
        if self.telemetry.units.keys() - units or self._supports_summer != summer:
            self._work.set()
        self._request_unknown_plans(run_state)
        if before is None:
            return
        system_changed = (before.run_mode, before.summer_ventilation) != (
            run_state.run_mode,
            run_state.summer_ventilation,
        )
        for room in rooms:
            old = known.get(room.room_id)
            if old is None:
                continue
            if system_changed or (room.target_level, room.boost_until) != (
                old.target_level,
                old.boost_until,
            ):
                self._expedite(
                    room.devices, (*FAN_SPECS, EXHAUST_FAN_ENABLED), FAN_SETTLE_TIME
                )
            errors = {device.key: device.errors for device in old.devices}
            self._expedite(
                (
                    device
                    for device in room.devices
                    if device.errors != errors.get(device.key, device.errors)
                ),
                (*ERROR_CODE_SPECS, *ERROR_HOURS_SPECS),
            )

    def _expedite(
        self,
        devices: Iterable[AttachedDevice],
        specs: tuple[PropertySpec, ...],
        delay: float = 0.0,
    ) -> None:
        for device in devices:
            self.telemetry.expedite(device.key, specs, delay)
            self._work.set()

    @property
    def _state(self) -> RunState:
        if self._run_state is None:
            raise TransportError("the state was not read yet")
        return self._run_state

    @property
    def _supports_summer(self) -> bool:
        return supports_summer_ventilation(self._rooms)

    def _room(self, room_id: int) -> Room | None:
        return next((room for room in self._rooms if room.room_id == room_id), None)

    def _unit(self, device_id: int) -> Unit | None:
        return next(
            (
                Unit(room, device)
                for room in self._rooms
                for device in room.devices
                if device.device_id == device_id
            ),
            None,
        )

    # --- data read in the background ----------------------------------------

    async def read_gateway_data(self) -> bool:
        """Read what is due of the data stored on the gateway.

        Returns whether anything was due. Without a connection a
        TransportError is raised, and the rest stays due.
        """
        found = False
        for data in self._relevant_data():
            if data.due <= time.monotonic():
                found = True
                await self._read_data(data)
        return found

    async def read_telemetry(self) -> bool:
        """Request the values that are due from the units by radio.

        Returns whether any was accepted. The gateway reports them with the
        next read of the state.
        """
        return await self.telemetry.read(self._rooms)

    async def wait_for_work(self, maximum: float) -> None:
        """Wait until something is due, but not longer than the given time."""
        now = time.monotonic()
        waits = [maximum, *(data.due - now for data in self._relevant_data())]
        if (telemetry := self.telemetry.next_due()) is not None:
            waits.append(telemetry)
        with suppress(TimeoutError):
            async with asyncio.timeout(max(0.0, min(waits))):
                await self._work.wait()
        self._work.clear()

    @property
    def refused_data(self) -> list[str]:
        """Return the kinds of data the gateway refused, for the diagnostics."""
        return sorted(name for name, data in self._data.items() if data.failures)

    def _relevant_data(self) -> Iterator[_GatewayData]:
        for name, data in self._data.items():
            if name == "summer_settings" and not self._supports_summer:
                continue
            if name in LOCAL_TIME_DATA and self._local_time_offset is None:
                continue
            yield data

    async def _read_data(self, data: _GatewayData) -> None:
        """Read one kind of data; without a connection an error is raised."""
        try:
            data.store(
                await self.connection.request(
                    data.request, priority=Priority.GATEWAY_DATA
                )
            )
        except ProtocolError as err:
            # Refused, not answered, or not readable. Older or newer firmware
            # may not know every request, which must not disturb the others.
            data.failures += 1
            data.due = time.monotonic() + pause_after(REFUSED_PAUSES, data.failures)
            _LOGGER.debug("%s is not available: %s", data.request.name, err)
            if data.failures > 1:
                data.store(None)
        else:
            data.note_read()

    def _request_data(self, *names: str) -> None:
        """Read some of the gateway's data again soon, unless it was refused."""
        for name in names:
            if not self._data[name].failures:
                self._data[name].due = 0.0
        self._work.set()

    def _store_version(self, body: bytes | None) -> None:
        if body is not None:
            self._version = decode_version(body)

    def _store_time(self, body: bytes | None) -> None:
        if body is not None:
            self._local_time_offset = decode_local_time_offset(body) or 0
        elif self._local_time_offset is None:
            self._local_time_offset = 0  # the gateway does not tell its time

    def _store_summer_settings(self, body: bytes | None) -> None:
        self._summer_settings = (
            decode_summer_ventilation_settings(body) if body is not None else None
        )

    def _store_schedules(self, body: bytes | None) -> None:
        self._schedules = decode_schedules(body) if body is not None else None

    def _store_history(self, body: bytes | None) -> None:
        if body is not None:
            self._add_history(decode_action_log(body), complete=True)

    def _store_remote_access(self, body: bytes | None) -> None:
        self._remote_access = decode_remote_access(body) if body is not None else None

    def _store_site(self, body: bytes | None) -> None:
        self._site = decode_site_info(body) if body is not None else None

    def _store_users(self, body: bytes | None) -> None:
        self._paired_apps = (
            tuple(
                replace(app, last_active=self._unix_time(app.last_active))
                for app in decode_paired_apps(body)
            )
            if body is not None
            else None
        )

    def _store_update(self, body: bytes | None) -> None:
        progress = decode_update_progress(body) if body is not None else None
        self._update_progress = progress
        self._data["update"].interval = (
            UPDATE_RUNNING_INTERVAL
            if progress is not None and progress.running
            else GATEWAY_DATA_INTERVAL
        )

    def _unix_time(self, local: int | None) -> int | None:
        """Turn the gateway's local time into Unix time."""
        return local - (self._local_time_offset or 0) if local else local

    def _add_history(
        self, entries: tuple[ActionLogEntry, ...], *, complete: bool
    ) -> bool:
        """Add log entries and return whether a client changed something.

        The gateway forgets its log when it restarts, so entries that were
        read before are kept. They are compared as the gateway reports them,
        because its local time shifts against Unix time twice a year.
        """
        new = [entry for entry in entries if entry not in self._logged]
        self._logged = set(entries) if complete else self._logged.union(new)
        merged = sorted(
            (
                *(
                    replace(entry, timestamp=self._unix_time(entry.timestamp))
                    for entry in new
                ),
                *(self._action_log or ()),
            ),
            key=lambda entry: entry.timestamp or 0,
            reverse=True,
        )
        # Only the latest entry of the radio traffic is of interest.
        self._action_log = (
            *[entry for entry in merged if is_duty_cycle(entry)][:1],
            *[entry for entry in merged if not is_duty_cycle(entry)][:HISTORY_LENGTH],
        )
        return any(not is_duty_cycle(entry) for entry in new)

    def _request_unknown_plans(self, run_state: RunState) -> None:
        """Read the schedules again when the state names one they lack."""
        schedules, day_plan = self._schedules, run_state.day_plan
        if schedules is None or (
            time.monotonic() - self._data["schedules"].read_at < UNKNOWN_PLAN_INTERVAL
        ):
            return
        if (
            run_state.week_plan is not None
            and schedules.week_plan(run_state.week_plan) is None
        ) or (day_plan is not None and schedules.day_plan(day_plan.plan_id) is None):
            self._request_data("schedules")

    # --- called by the connection -------------------------------------------

    def _connected(self, downtime: float | None) -> None:
        """Read everything again after the gateway was probably restarted."""
        if downtime is None or downtime < RESTART_TIME:
            return
        self.telemetry.restart()
        for data in self._data.values():
            data.due = 0.0
            data.failures = 0
        self._work.set()

    def _notification_received(self, operation: Operation, body: bytes) -> None:
        """Take over what the gateway announces.

        It forwards the changes of other clients, such as the official app, to
        every connected client. Whatever was changed is read again right away.
        """
        try:
            if operation.type == OperationType.SCHEDULES_NOTIFICATION:
                schedules = decode_schedules(body)
                if schedules.week_plans:
                    self._schedules = schedules
                    self._data["schedules"].note_read()
                else:
                    self._request_data("schedules")
            elif operation.type == OperationType.ACTION_LOG_NOTIFICATION:
                entries = decode_action_log(body)
                if not entries or self._local_time_offset is None:
                    self._request_data("history")
                elif not self._add_history(entries, complete=False):
                    return  # logged about once a minute; nothing changed
            elif operation.type == OperationType.SITE_INFO_NOTIFICATION:
                self._request_data("site")
            else:
                self._request_data("summer_settings")
        except ProtocolError as err:
            _LOGGER.debug("Unreadable notification %s: %s", operation.type, err)
            self._request_data("schedules", "history")
        if self._on_change is not None:
            self._on_change()
