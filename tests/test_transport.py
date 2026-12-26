"""The TLS connection against a real server on this machine."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import socket
import ssl
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from custom_components.zehnder_connectbox.api.errors import (
    CertificateMismatchError,
    TransportError,
)
from custom_components.zehnder_connectbox.api.transport import (
    TlsTransport,
    normalize_fingerprint,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")


class Server:
    """An echo server with the ConnectBox's kind of certificate and cipher."""

    def __init__(self, context: ssl.SSLContext, fingerprint: str) -> None:
        self.fingerprint = fingerprint
        self.clean_ends = 0
        self.port = 0
        self._context = context
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        """Listen on a free port."""
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, ssl=self._context
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.append(writer)
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
            self.clean_ends += 1
        except (OSError, ssl.SSLError):
            pass
        finally:
            writer.close()

    def reset(self) -> None:
        """Cut all connections without a goodbye."""
        for writer in self._writers:
            writer.transport.abort()

    async def stop(self) -> None:
        """Stop listening."""
        assert self._server is not None
        self._server.close()
        self.reset()


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """Create a P-256 certificate like the one of the ConnectBox."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")])
    now = dt.datetime.now(dt.UTC)
    signed = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + signed.public_bytes(serialization.Encoding.PEM)
    )
    der = signed.public_bytes(serialization.Encoding.DER)
    return path, hashlib.sha256(der).hexdigest()


@pytest.fixture
async def server(certificate: tuple[Path, str]) -> AsyncIterator[Server]:
    """Run a TLS 1.2 server with the ConnectBox's cipher."""
    path, fingerprint = certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE-ECDSA-AES256-GCM-SHA384")
    context.load_cert_chain(path)
    running = Server(context, fingerprint)
    await running.start()
    yield running
    await running.stop()


class Client:
    """Collects what a transport reports."""

    def __init__(self, port: int, fingerprint: str | None = None) -> None:
        self.received = bytearray()
        self.ends: list[Exception | None] = []
        self.transport = TlsTransport(
            "127.0.0.1",
            port,
            expected_fingerprint=fingerprint,
            on_data=self.received.extend,
            on_closed=self.ends.append,
        )


async def until(condition: Callable[[], bool], timeout: float = 5) -> None:
    """Wait for something that happens within a moment."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


def tls_threads() -> int:
    """Return how many connections still have their thread."""
    return sum(thread.name.endswith("-tls") for thread in threading.enumerate())


async def test_data_is_exchanged(server: Server) -> None:
    client = Client(server.port, server.fingerprint.upper())
    assert await client.transport.connect() == server.fingerprint
    client.transport.write(b"hello ")
    client.transport.write(b"gateway")
    await until(lambda: client.received == b"hello gateway")
    await client.transport.close()
    assert client.ends == [None]
    await until(lambda: server.clean_ends == 1)
    assert tls_threads() == 0


async def test_large_amounts_pass_in_both_directions(server: Server) -> None:
    client = Client(server.port)
    await client.transport.connect()
    # With small buffers, writing has to wait for the gateway again and again.
    assert client.transport._socket is not None
    client.transport._socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
    data = bytes(range(256)) * 2048
    for start in range(0, len(data), 8192):
        client.transport.write(data[start : start + 8192])
    await until(lambda: len(client.received) >= len(data), timeout=60)
    assert client.received == data
    await client.transport.close()


async def test_a_changed_certificate_is_refused(server: Server) -> None:
    client = Client(server.port, "0" * 64)
    with pytest.raises(CertificateMismatchError):
        await client.transport.connect()
    await client.transport.close()
    assert client.ends == []
    assert tls_threads() == 0


async def test_an_unreachable_gateway_is_reported() -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    client = Client(port)
    with pytest.raises(TransportError, match="ConnectionRefusedError"):
        await client.transport.connect()
    await client.transport.close()
    assert client.ends == []


async def test_a_lost_connection_is_reported_once(server: Server) -> None:
    client = Client(server.port)
    await client.transport.connect()
    client.transport.write(b"x")
    await until(lambda: client.received == b"x")
    server.reset()
    await until(lambda: bool(client.ends))
    client.transport.write(b"too late")
    await client.transport.close()
    assert len(client.ends) == 1
    assert isinstance(client.ends[0], TransportError)
    assert tls_threads() == 0


async def test_a_stopped_attempt_leaves_nothing_behind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A server that accepts the connection but never answers the handshake.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        client = Client(silent.getsockname()[1])
        attempt = asyncio.create_task(client.transport.connect())
        await asyncio.sleep(0.1)
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
    await until(lambda: tls_threads() == 0)
    await asyncio.sleep(0)
    assert client.ends == []
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


async def test_closing_before_connecting() -> None:
    client = Client(1)
    await client.transport.close()
    await client.transport.close()


def test_fingerprints() -> None:
    assert normalize_fingerprint(":".join(["AB"] * 32)) == "ab" * 32
    for value in ("", "ab" * 31, "xy" * 32):
        with pytest.raises(ValueError):
            normalize_fingerprint(value)
