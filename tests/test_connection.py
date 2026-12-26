"""Requests, answers and notifications on the connection to a gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from custom_components.zehnder_connectbox.api.connection import (
    GatewayConnection,
    Priority,
    Session,
)
from custom_components.zehnder_connectbox.api.errors import (
    CertificateMismatchError,
    GatewayResponseError,
    NoResponseError,
    ProtocolError,
    TransportError,
)
from custom_components.zehnder_connectbox.api.protocol import (
    Frame,
    Operation,
    OperationType,
)

from .conftest import HOST
from .fake_gateway import APP_UUID, CERTIFICATE, GATEWAY_UUID, FakeGateway

ROOMS = OperationType.ROOMS_REQUEST
RUN_STATE = OperationType.RUN_STATE_REQUEST
VERSION = OperationType.VERSION_REQUEST
SET_RUN_STATE = OperationType.SET_RUN_STATE_REQUEST


@pytest.fixture
async def connection(
    gateway: FakeGateway, fast: None
) -> AsyncIterator[GatewayConnection]:
    """Provide a connection that opens with the first request."""
    opened = GatewayConnection(HOST, GATEWAY_UUID, APP_UUID, CERTIFICATE)
    yield opened
    await opened.close()


async def test_requests_share_one_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    answers = await asyncio.gather(*(connection.request(VERSION) for _ in range(5)))
    assert len(set(answers)) == 1
    assert gateway.connects == 1
    assert connection.statistics.requests == 5


async def test_urgent_requests_go_first(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.latency = 0.005
    requests = [
        asyncio.create_task(connection.request(kind, priority=priority))
        for kind, priority in (
            (VERSION, Priority.TELEMETRY),
            (OperationType.SITE_INFO_REQUEST, Priority.TELEMETRY),
            (OperationType.TIME_REQUEST, Priority.GATEWAY_DATA),
            (RUN_STATE, Priority.STATE),
            (ROOMS, Priority.COMMAND),
        )
    ]
    await asyncio.gather(*requests)
    # The first one had the connection to itself; the others are in order.
    assert [operation for operation, _body in gateway.received] == [
        VERSION,
        ROOMS,
        RUN_STATE,
        OperationType.TIME_REQUEST,
        OperationType.SITE_INFO_REQUEST,
    ]


async def test_a_turn_is_not_interrupted(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    async def sequence() -> None:
        async with connection.turn(Priority.TELEMETRY) as turn:
            for _ in range(3):
                await turn.request(VERSION)
                await asyncio.sleep(0.005)

    running = asyncio.create_task(sequence())
    await asyncio.sleep(0.001)
    await connection.request(ROOMS, priority=Priority.COMMAND)
    await running
    assert gateway.received[-1][0] is ROOMS


async def test_a_waiting_request_can_be_given_up(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.latency = 0.01
    first = asyncio.create_task(connection.request(VERSION))
    second = asyncio.create_task(connection.request(ROOMS))
    await asyncio.sleep(0.005)
    second.cancel()
    await first
    assert await connection.request(RUN_STATE)
    assert gateway.count(ROOMS) == 0


async def test_a_request_that_was_given_up_ends_the_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    """The gateway may still wait for the rest of a sequence."""
    await connection.request(VERSION)
    gateway.latency = 0.02
    given_up = asyncio.create_task(connection.request(ROOMS))
    await asyncio.sleep(0.01)
    given_up.cancel()
    with pytest.raises(asyncio.CancelledError):
        await given_up
    assert not gateway.connections
    assert await connection.request(VERSION) == gateway._version(None, b"")
    assert gateway.connects == 2


async def test_a_refusal_ends_the_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.results[ROOMS] = 3
    with pytest.raises(GatewayResponseError) as error:
        await connection.request(ROOMS)
    assert error.value.result == 3
    assert not gateway.connections
    await connection.request(VERSION)
    assert gateway.connects == 2


async def test_a_refused_request_is_repeated_once_on_a_new_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    await connection.request(VERSION)
    gateway.connections[0].blocked = True
    assert await connection.request(ROOMS, repeat=True)
    assert (gateway.connects, gateway.count(ROOMS)) == (2, 2)
    # The gateway means it, so there is no third attempt.
    gateway.results[RUN_STATE] = 2
    with pytest.raises(GatewayResponseError):
        await connection.request(RUN_STATE, patience=5, repeat=True)
    assert gateway.count(RUN_STATE) == 2
    # It is not repeated on its own.
    gateway.connections.clear()
    with pytest.raises(GatewayResponseError):
        await connection.request(RUN_STATE)
    assert gateway.count(RUN_STATE) == 3


async def test_a_gateway_that_hangs_up_is_not_hammered(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    def hang_up(connection, operation, body):
        connection.lose()

    gateway.answer = hang_up  # type: ignore[method-assign]
    with pytest.raises(NoResponseError):
        await connection.request(SET_RUN_STATE, patience=0.5, repeat=True)
    # Without growing pauses there would be some hundred.
    assert 4 <= gateway.connects <= 12


async def test_a_missing_answer_ends_the_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.unanswered[ROOMS] = 1
    with pytest.raises(NoResponseError):
        await connection.request(ROOMS)
    assert not gateway.connections
    await connection.request(ROOMS)
    assert gateway.connects == 2


async def test_a_lost_connection_fails_the_open_request(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.latency = 0.05
    request = asyncio.create_task(connection.request(ROOMS))
    await asyncio.sleep(0.01)
    gateway.drop_connections()
    with pytest.raises(NoResponseError):
        await request
    assert connection.statistics.lost == 1
    assert await connection.request(VERSION)


async def test_an_idle_connection_is_replaced_after_a_loss(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    await connection.request(VERSION)
    gateway.drop_connections()
    await connection.request(VERSION)
    assert gateway.connects == 2


async def test_patience_bridges_a_refused_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.refuse_connections = 1
    with pytest.raises(TransportError):
        await connection.request(VERSION)
    gateway.refuse_connections = 3
    assert await connection.request(VERSION, patience=0.5)


async def test_lost_answers_are_only_requested_again_when_asked_to(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.unanswered[SET_RUN_STATE] = 1
    with pytest.raises(NoResponseError):
        await connection.request(SET_RUN_STATE, b"\x08\x01", patience=1)
    assert gateway.count(SET_RUN_STATE) == 1

    gateway.unanswered[SET_RUN_STATE] = 1
    await connection.request(SET_RUN_STATE, b"\x08\x01", patience=1, repeat=True)
    assert gateway.count(SET_RUN_STATE) == 3


async def test_a_request_that_may_have_been_carried_out_is_told_apart(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    """Without an answer, and then without a connection, it is unknown."""
    gateway.unanswered[SET_RUN_STATE] = 1
    gateway.refuse_connections = 0
    request = asyncio.create_task(
        connection.request(SET_RUN_STATE, b"\x08\x01", patience=0.2, repeat=True)
    )
    await asyncio.sleep(0.05)
    gateway.offline = True
    with pytest.raises(NoResponseError):
        await request
    with pytest.raises(TransportError):
        await connection.request(SET_RUN_STATE, b"\x08\x01", repeat=True)


async def test_the_time_out_of_reach_is_reported(
    gateway: FakeGateway, fast: None
) -> None:
    downtimes: list[float | None] = []
    connection = GatewayConnection(
        HOST, GATEWAY_UUID, APP_UUID, CERTIFICATE, on_connected=downtimes.append
    )
    await connection.request(VERSION)
    gateway.offline = True
    gateway.drop_connections()
    for _ in range(3):
        with pytest.raises(TransportError):
            await connection.request(VERSION)
        await asyncio.sleep(0.01)
    gateway.offline = False
    await connection.request(VERSION)
    await connection.close()
    assert downtimes[0] is None
    assert downtimes[1] is not None
    assert 0.03 <= downtimes[1] < 1


async def test_a_changed_certificate_is_not_retried(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.certificate = "b" * 64
    with pytest.raises(CertificateMismatchError):
        await connection.request(VERSION, patience=5)
    assert gateway.connects == 1


async def test_nothing_is_sent_after_closing(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    await connection.request(VERSION)
    await connection.close()
    with pytest.raises(TransportError):
        await connection.request(VERSION, patience=5)
    assert not gateway.connections


async def test_closing_while_connecting_leaves_no_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    gateway.connect_latency = 0.01
    request = asyncio.create_task(connection.request(VERSION, patience=5))
    await asyncio.sleep(0.002)
    await connection.close()
    with pytest.raises(TransportError):
        await request
    assert gateway.connects == 1
    assert not gateway.connections


async def test_notifications_are_passed_on(gateway: FakeGateway, fast: None) -> None:
    seen: list[tuple[int, bytes]] = []
    connection = GatewayConnection(
        HOST,
        GATEWAY_UUID,
        APP_UUID,
        CERTIFICATE,
        on_notification=lambda operation, body: seen.append((operation.type, body)),
    )
    await connection.request(VERSION)
    gateway.notify(OperationType.ROOM_VALUE_NOTIFICATION, b"\x08\x03")
    await connection.close()
    assert seen == [(207, b"\x08\x03")]
    assert connection.statistics.notifications == {207: 1}


async def test_answers_are_checked(gateway: FakeGateway, fast: None) -> None:
    """A frame from someone else, or of another kind, is no answer."""

    async def answer(frame: Frame) -> None:
        session = Session(GATEWAY_UUID, APP_UUID)
        await session.open(HOST, 1, CERTIFICATE)
        gateway.unanswered[ROOMS] = 1
        request = asyncio.create_task(session.request(ROOMS))
        await asyncio.sleep(0.01)
        session._data_received(frame.encode())
        try:
            await request
        finally:
            await session.close()

    with pytest.raises(ProtocolError, match="unexpected gateway"):
        await answer(Frame(APP_UUID, APP_UUID, Operation(195, reference=1)))
    with pytest.raises(ProtocolError, match="unexpected application"):
        await answer(Frame(GATEWAY_UUID, GATEWAY_UUID, Operation(195, reference=1)))
    with pytest.raises(ProtocolError, match="type 777"):
        await answer(Frame(GATEWAY_UUID, APP_UUID, Operation(777, reference=1)))


async def test_a_broken_stream_ends_the_connection(
    gateway: FakeGateway, connection: GatewayConnection
) -> None:
    await connection.request(VERSION)
    assert connection._session is not None
    connection._session._data_received(b"\xff" * 8)
    assert connection.statistics.last_error == "invalid frame payload length"
    assert await connection.request(VERSION)
    assert gateway.connects == 2
