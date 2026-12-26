"""Requests to a ConnectBox over one connection that is kept open.

The ConnectBox answers every request with the reference it was sent with, and
passes changes made by other clients on as notifications without one. Requests
are sent one after the other. Urgent ones go first, so a command does not have
to wait until all units have been read.

A request that was refused or interrupted may leave something open on the
ConnectBox, such as a sequence or a lock, and may make it refuse everything
else on this connection. After any failure the connection is therefore replaced
before somebody else uses it.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from uuid import UUID

from .const import DEFAULT_PORT
from .errors import (
    CertificateMismatchError,
    ConnectBoxError,
    GatewayResponseError,
    NoResponseError,
    ProtocolError,
    TransportError,
)
from .protocol import CONFIRMATIONS, Frame, FrameBuffer, Operation, OperationType
from .transport import TlsTransport

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 8.0
# The ConnectBox may refuse a connection shortly after the last one ended.
RECONNECT_DELAY = 1.0
RECONNECT_DELAY_MAXIMUM = 5.0

type NotificationHandler = Callable[[Operation, bytes], None]


class Priority(IntEnum):
    """Order in which waiting requests are sent."""

    COMMAND = 0
    STATE = 1
    GATEWAY_DATA = 2
    TELEMETRY = 3


class Session:
    """Requests, answers and notifications on a single connection."""

    def __init__(
        self,
        gateway_uuid: UUID,
        app_uuid: UUID,
        *,
        on_notification: NotificationHandler | None = None,
        on_lost: Callable[[ConnectBoxError], None] | None = None,
    ) -> None:
        self._gateway_uuid = gateway_uuid
        self._app_uuid = app_uuid
        self._on_notification = on_notification
        self._on_lost = on_lost
        self._transport: TlsTransport | None = None
        self._buffer = FrameBuffer()
        self._reference = 0
        self._pending: dict[int, asyncio.Future[Frame]] = {}
        self._error: ConnectBoxError | None = None

    @property
    def usable(self) -> bool:
        """Return whether requests can be sent."""
        return self._transport is not None and self._error is None

    async def open(self, host: str, port: int, certificate_sha256: str | None) -> str:
        """Connect and return the fingerprint of the gateway's certificate."""
        self._transport = TlsTransport(
            host,
            port,
            expected_fingerprint=certificate_sha256,
            on_data=self._data_received,
            on_closed=self._connection_lost,
        )
        try:
            return await self._transport.connect()
        except TransportError as err:
            self._error = err
            raise

    async def close(self) -> None:
        """End the connection; open requests fail."""
        if self._error is None:
            self._error = TransportError("connection closed")
        self._fail_pending(NoResponseError("connection closed"))
        if self._transport is not None:
            await self._transport.close()

    async def request(
        self,
        request: OperationType,
        body: bytes = b"",
        *,
        timeout: float | None = None,
    ) -> bytes:
        """Send a request and return the body of its confirmation."""
        if self._transport is None or self._error is not None:
            raise TransportError("not connected") from self._error
        self._reference = self._reference % 0xFFFFFFFF + 1
        reference = self._reference
        frame = Frame(
            source=self._app_uuid,
            destination=self._gateway_uuid,
            operation=Operation(type=request, reference=reference),
            body=body,
        ).encode()
        answer: asyncio.Future[Frame] = asyncio.get_running_loop().create_future()
        self._pending[reference] = answer
        self._transport.write(frame)
        if timeout is None:
            timeout = REQUEST_TIMEOUT
        try:
            async with asyncio.timeout(timeout):
                response = await answer
        except TimeoutError:
            raise NoResponseError(
                f"no answer to {request.name} within {timeout:g} s"
            ) from None
        finally:
            self._pending.pop(reference, None)
        operation = response.operation
        if operation.type != CONFIRMATIONS[request]:
            raise ProtocolError(
                f"gateway answered {request.name} with type {operation.type}"
            )
        if operation.result not in (None, 0):
            raise GatewayResponseError(operation.result, operation.description)
        return response.body

    def _data_received(self, data: bytes) -> None:
        if self._error is not None:
            return
        try:
            for frame in self._buffer.feed(data):
                self._frame_received(frame)
        except ProtocolError as err:
            # The stream cannot be read any further.
            self._connection_lost(err)

    def _frame_received(self, frame: Frame) -> None:
        if frame.source != self._gateway_uuid:
            raise ProtocolError("received a frame from an unexpected gateway")
        reference = frame.operation.reference
        if frame.destination != self._app_uuid:
            if reference in self._pending:
                raise ProtocolError("received a frame for an unexpected application")
            return
        answer = self._pending.get(reference) if reference is not None else None
        if answer is not None:
            if not answer.done():
                answer.set_result(frame)
        elif self._on_notification is not None:
            self._on_notification(frame.operation, frame.body)

    def _connection_lost(self, error: Exception | None) -> None:
        if self._error is not None:
            return
        self._error = (
            error
            if isinstance(error, ConnectBoxError)
            else TransportError("gateway closed the connection")
        )
        # A request without its answer may still have been carried out.
        self._fail_pending(
            error
            if isinstance(error, ProtocolError)
            else NoResponseError(f"connection lost ({self._error})")
        )
        if self._on_lost is not None:
            self._on_lost(self._error)

    def _fail_pending(self, error: ConnectBoxError) -> None:
        for answer in self._pending.values():
            if not answer.done():
                answer.set_exception(error)


class _Turns:
    """Give the connection to one waiting party at a time, urgent ones first."""

    def __init__(self) -> None:
        self._busy = False
        self._order = itertools.count()
        self._waiting: list[tuple[Priority, int, asyncio.Future[None]]] = []

    @asynccontextmanager
    async def next(self, priority: Priority) -> AsyncIterator[None]:
        """Wait for the turn and hold it for the duration of the context."""
        if self._busy:
            turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            heapq.heappush(self._waiting, (priority, next(self._order), turn))
            try:
                await turn
            except asyncio.CancelledError:
                if turn.done() and not turn.cancelled():
                    self._pass_on()
                raise
        else:
            self._busy = True
        try:
            yield
        finally:
            self._pass_on()

    def _pass_on(self) -> None:
        while self._waiting:
            _priority, _order, turn = heapq.heappop(self._waiting)
            if not turn.done():
                turn.set_result(None)
                return
        self._busy = False


@dataclass(slots=True)
class ConnectionStatistics:
    """What happened on the connection, for the diagnostics."""

    connected: int = 0
    refused: int = 0
    lost: int = 0
    requests: int = 0
    last_error: str | None = None
    connected_at: float | None = None
    """Unix time of the current or last connection."""
    durations: dict[str, list[float]] = field(default_factory=dict)
    """Number, sum and maximum of the answer times per request, in seconds."""
    notifications: dict[int, int] = field(default_factory=dict)

    def note_request(self, request: OperationType, seconds: float) -> None:
        """Count an answered request."""
        self.requests += 1
        entry = self.durations.setdefault(request.name, [0, 0.0, 0.0])
        entry[0] += 1
        entry[1] += seconds
        entry[2] = max(entry[2], seconds)


class GatewayConnection:
    """The connection to one paired ConnectBox, opened again when needed."""

    def __init__(
        self,
        host: str,
        gateway_uuid: UUID,
        app_uuid: UUID,
        certificate_sha256: str,
        *,
        port: int = DEFAULT_PORT,
        on_notification: NotificationHandler | None = None,
        on_connected: Callable[[float | None], None] | None = None,
    ) -> None:
        self.host = host
        self.statistics = ConnectionStatistics()
        self._port = port
        self._gateway_uuid = gateway_uuid
        self._app_uuid = app_uuid
        self._certificate_sha256 = certificate_sha256
        self._on_notification = on_notification
        # Told how long the gateway was out of reach, if it was.
        self._on_connected = on_connected
        self._session: Session | None = None
        self._turns = _Turns()
        self._closed = False
        self._unreachable_since: float | None = None

    async def close(self) -> None:
        """End the connection for good."""
        self._closed = True
        await self._drop()

    @asynccontextmanager
    async def turn(
        self, priority: Priority, *, patience: float = 0.0
    ) -> AsyncIterator[Turn]:
        """Send several requests without others in between.

        Without a connection, one is opened. If the gateway refuses it, further
        attempts are made for the given number of seconds. Whatever goes wrong
        during the turn, the connection is not used any further.
        """
        deadline = time.monotonic() + patience
        async with self._turns.next(priority):
            turn = Turn(await self._connected_session(deadline), self.statistics)
            try:
                yield turn
            except BaseException:
                turn.spoiled = True
                raise
            finally:
                if turn.spoiled:
                    await self._drop()

    async def run[T](
        self,
        work: Callable[[Turn], Awaitable[T]],
        priority: Priority,
        *,
        patience: float = 0.0,
        repeat: bool = False,
    ) -> T:
        """Carry out some requests in one turn and return their result.

        With repeat, they are sent again on a new connection: while there is
        patience left if an answer got lost, and once if they were refused, in
        case that was due to the connection. Only use it for requests that have
        the same effect when carried out twice.
        """
        deadline = time.monotonic() + patience
        delay = 0.0
        lost: NoResponseError | None = None
        refused = False
        while True:
            try:
                async with self.turn(
                    priority, patience=deadline - time.monotonic()
                ) as turn:
                    return await work(turn)
            except GatewayResponseError:
                if not repeat or refused:
                    raise
                refused = True
            except NoResponseError as err:
                if not repeat or self._closed or time.monotonic() + delay >= deadline:
                    raise
                lost = err
            except TransportError as err:
                if lost is not None and not isinstance(err, CertificateMismatchError):
                    # An earlier attempt may have been carried out.
                    raise lost from err
                raise
            _LOGGER.debug("Sending requests again on a new connection")
            await asyncio.sleep(delay)
            delay = min(max(RECONNECT_DELAY, delay * 1.5), RECONNECT_DELAY_MAXIMUM)

    async def request(
        self,
        request: OperationType,
        body: bytes = b"",
        *,
        priority: Priority = Priority.STATE,
        timeout: float | None = None,
        patience: float = 0.0,
        repeat: bool = False,
    ) -> bytes:
        """Send one request and return the body of its confirmation."""
        return await self.run(
            lambda turn: turn.request(request, body, timeout=timeout),
            priority,
            patience=patience,
            repeat=repeat,
        )

    async def _connected_session(self, deadline: float) -> Session:
        """Return the open session, connecting until the deadline if needed."""
        delay = RECONNECT_DELAY
        while True:
            if self._closed:
                raise TransportError("the connection was closed")
            if self._session is not None and self._session.usable:
                return self._session
            try:
                return await self._connect()
            except CertificateMismatchError:
                raise
            except TransportError as err:
                if time.monotonic() + delay > deadline:
                    raise
                _LOGGER.debug("Connecting again in %.0f s (%s)", delay, err)
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, RECONNECT_DELAY_MAXIMUM)

    async def _connect(self) -> Session:
        await self._drop()
        session = Session(
            self._gateway_uuid,
            self._app_uuid,
            on_notification=self._notification_received,
            on_lost=self._session_lost,
        )
        now = time.monotonic()
        try:
            await session.open(self.host, self._port, self._certificate_sha256)
        except TransportError as err:
            self.statistics.refused += 1
            self.statistics.last_error = str(err)
            if self._unreachable_since is None:
                self._unreachable_since = now
            await session.close()
            raise
        except asyncio.CancelledError:
            await session.close()
            raise
        if self._closed:
            # Ended for good while the connection was being opened.
            await session.close()
            raise TransportError("the connection was closed")
        self._session = session
        self.statistics.connected += 1
        self.statistics.connected_at = time.time()
        downtime = (
            time.monotonic() - self._unreachable_since
            if self._unreachable_since is not None
            else None
        )
        self._unreachable_since = None
        if self._on_connected is not None:
            self._on_connected(downtime)
        return session

    async def _drop(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    def _session_lost(self, error: ConnectBoxError) -> None:
        self.statistics.lost += 1
        self.statistics.last_error = str(error)
        _LOGGER.debug("Connection to the ConnectBox lost: %s", error)

    def _notification_received(self, operation: Operation, body: bytes) -> None:
        counts = self.statistics.notifications
        counts[operation.type] = counts.get(operation.type, 0) + 1
        if self._on_notification is not None:
            self._on_notification(operation, body)


class Turn:
    """The right to use the connection for a few requests in a row."""

    def __init__(self, session: Session, statistics: ConnectionStatistics) -> None:
        self.spoiled = False
        """Whether the connection is replaced after this turn."""
        self._session = session
        self._statistics = statistics

    async def request(
        self,
        request: OperationType,
        body: bytes = b"",
        *,
        timeout: float | None = None,
    ) -> bytes:
        """Send one request and return the body of its confirmation."""
        started = time.monotonic()
        try:
            return await self._session.request(request, body, timeout=timeout)
        finally:
            self._statistics.note_request(request, time.monotonic() - started)
