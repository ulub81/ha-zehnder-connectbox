"""Local UDP discovery of ConnectBox gateways."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Iterable
from contextlib import suppress
from uuid import UUID

from .const import DEFAULT_PORT
from .models import DiscoveredGateway
from .protobuf import (
    ProtobufDecodeError,
    bytes_value,
    decode_fields,
    text_value,
    uint_value,
)

_LOGGER = logging.getLogger(__name__)

DISCOVERY_REQUEST = b"\x0a\x00"
DISCOVERY_TIMEOUT = 3.0
# A request or its answer may get lost, so the request is sent again.
DISCOVERY_REPEAT = 1.0


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    """Collect the answers of the gateways."""

    def __init__(self) -> None:
        self.gateways: dict[UUID, DiscoveredGateway] = {}
        self.found = asyncio.Event()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Take over an answer that identifies a gateway."""
        gateway = decode_discovery_response(data, addr[0])
        if gateway is not None:
            self.gateways[gateway.gateway_uuid] = gateway
            self.found.set()

    def error_received(self, exc: Exception) -> None:
        """Ignore targets that cannot be reached."""
        _LOGGER.debug("Discovery request failed: %s", exc)

    async def wait(self, seconds: float, *, first: bool) -> None:
        """Wait for answers, or only until one gateway was found."""
        if not first:
            await asyncio.sleep(seconds)
            return
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self.found.wait()


async def discover_gateways(
    targets: Iterable[str],
    timeout: float = DISCOVERY_TIMEOUT,
    *,
    first: bool = False,
) -> dict[UUID, DiscoveredGateway]:
    """Ask broadcast or single addresses for gateways.

    With first, the search ends as soon as one gateway answered.
    """
    addresses = await _resolve(set(targets))
    if not addresses:
        return {}
    transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        _DiscoveryProtocol, local_addr=("0.0.0.0", 0), allow_broadcast=True
    )
    try:
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout):
                while not (first and protocol.gateways):
                    for address in addresses:
                        transport.sendto(DISCOVERY_REQUEST, address)
                    await protocol.wait(DISCOVERY_REPEAT, first=first)
    finally:
        transport.close()
    return protocol.gateways


async def _resolve(targets: set[str]) -> set[tuple[str, int]]:
    """Return the IPv4 addresses of the targets, which may be host names."""
    addresses: set[tuple[str, int]] = set()
    for target in targets:
        with suppress(OSError, UnicodeError):
            for info in await asyncio.get_running_loop().getaddrinfo(
                target, DEFAULT_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM
            ):
                addresses.add((str(info[4][0]), DEFAULT_PORT))
    return addresses


def decode_discovery_response(payload: bytes, host: str) -> DiscoveredGateway | None:
    """Validate and decode the public identity fields in a discovery response."""
    try:
        nested = bytes_value(decode_fields(payload), 2)
        if nested is None:
            return None
        fields = decode_fields(nested)
    except ProtobufDecodeError:
        return None
    raw_uuid = bytes_value(fields, 2)
    if raw_uuid is None or len(raw_uuid) != 16:
        return None
    return DiscoveredGateway(
        host=host,
        gateway_uuid=UUID(bytes=raw_uuid),
        name=text_value(fields, 4),
        serial_number=text_value(fields, 5),
        gateway_type=uint_value(fields, 6),
        protocol_version=uint_value(fields, 3),
    )
