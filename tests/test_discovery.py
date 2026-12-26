"""The search for gateways, with gateways on this machine."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from uuid import UUID

import pytest

from custom_components.zehnder_connectbox.api import discovery
from custom_components.zehnder_connectbox.api.protobuf import (
    encode_bytes,
    encode_string,
    encode_uint,
)

from .fake_gateway import GATEWAY_UUID

pytestmark = pytest.mark.usefixtures("socket_enabled")


def response(uuid: UUID = GATEWAY_UUID, name: str | None = "Home") -> bytes:
    """Build the answer of a gateway."""
    fields = encode_bytes(2, uuid.bytes) + encode_uint(3, 1)
    if name is not None:
        fields += encode_string(4, name)
    fields += encode_string(5, "SERIAL-1") + encode_uint(6, 1)
    return encode_bytes(2, fields)


class Gateway(asyncio.DatagramProtocol):
    """Answers the search, after it ignored some requests."""

    def __init__(self) -> None:
        self.ignore = 0
        self.requests = 0
        self.answers = [response()]

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Keep the transport for the answers."""
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Answer a request."""
        assert data == b"\x0a\x00"
        self.requests += 1
        if self.requests > self.ignore:
            for answer in self.answers:
                self.transport.sendto(answer, addr)  # type: ignore[attr-defined]


@pytest.fixture
async def gateway(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Gateway]:
    """Run a gateway on a free port."""
    transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        Gateway, local_addr=("127.0.0.1", 0)
    )
    port = transport.get_extra_info("sockname")[1]
    monkeypatch.setattr(discovery, "DEFAULT_PORT", port)
    monkeypatch.setattr(discovery, "DISCOVERY_REPEAT", 0.05)
    yield protocol
    transport.close()


async def test_a_gateway_is_found(gateway: Gateway) -> None:
    found = await discovery.discover_gateways(["127.0.0.1", "127.0.0.1"], 0.02)
    assert list(found) == [GATEWAY_UUID]
    item = found[GATEWAY_UUID]
    assert (item.host, item.name, item.serial_number) == (
        "127.0.0.1",
        "Home",
        "SERIAL-1",
    )
    assert gateway.requests == 1


async def test_a_lost_request_is_repeated(gateway: Gateway) -> None:
    gateway.ignore = 2
    started = time.monotonic()
    found = await discovery.discover_gateways(["127.0.0.1"], 5, first=True)
    assert list(found) == [GATEWAY_UUID]
    # The search does not go on once the only gateway answered.
    assert time.monotonic() - started < 1


async def test_nobody_answers(gateway: Gateway) -> None:
    gateway.ignore = 1000
    assert await discovery.discover_gateways(["127.0.0.1"], 0.1, first=True) == {}
    assert gateway.requests >= 2


async def test_host_names_are_looked_up(gateway: Gateway) -> None:
    found = await discovery.discover_gateways(["localhost"], 1, first=True)
    assert found[GATEWAY_UUID].host == "127.0.0.1"


async def test_an_unknown_name_is_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_args, **_kwargs):
        raise OSError("unknown name")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fail)
    assert await discovery.discover_gateways(["nowhere.invalid"], 1) == {}


async def test_other_answers_are_ignored(gateway: Gateway) -> None:
    gateway.answers = [b"", b"\xff", b"\x12\x02\x12\x00", b"\x08\x01"]
    assert await discovery.discover_gateways(["127.0.0.1"], 0.05) == {}


def test_a_gateway_without_a_name() -> None:
    item = discovery.decode_discovery_response(response(name=None), "192.0.2.1")
    assert item is not None
    assert (item.name, item.gateway_type) == (None, 1)
