"""TLS connection to a ConnectBox, served by a thread of its own.

The ConnectBox speaks TLS 1.2 with ECDHE-ECDSA and AES-256-GCM, but refuses the
handshake when the client offers the long list of signature algorithms that
current OpenSSL versions send. Python's ssl module cannot shorten that list, so
the connection uses tlslite-ng. That library is blocking and written in Python:
decrypting the state of six units takes some 15 ms. One thread per connection
therefore does all TLS work, and the event loop only exchanges plain bytes with
it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import selectors
import socket
import string
import threading
from collections import deque
from collections.abc import Callable, Iterator

from tlslite import HandshakeSettings, TLSConnection
from tlslite.errors import TLSError

from .errors import CertificateMismatchError, TransportError

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 5.0
HANDSHAKE_TIMEOUT = 8.0
CLOSE_TIMEOUT = 2.0
READ_SIZE = 16384


def normalize_fingerprint(value: str) -> str:
    """Normalize and validate a SHA-256 certificate fingerprint."""
    normalized = value.lower().replace(":", "").replace(" ", "")
    if len(normalized) != 64 or any(
        char not in string.hexdigits for char in normalized
    ):
        raise ValueError("invalid SHA-256 certificate fingerprint")
    return normalized


def _handshake_settings() -> HandshakeSettings:
    """Return a TLS 1.2 configuration limited to this gateway connection."""
    settings = HandshakeSettings()
    settings.minVersion = (3, 3)
    settings.maxVersion = (3, 3)
    settings.cipherNames = ["aes256gcm", "aes128gcm", "aes256", "aes128"]
    settings.macNames = ["aead", "sha384", "sha256", "sha"]
    settings.keyExchangeNames = ["ecdhe_ecdsa", "ecdhe_rsa", "rsa"]
    settings.eccCurves = ["secp256r1", "secp384r1", "secp521r1"]
    settings.keyShares = ["secp256r1"]
    settings.rsaSigHashes = ["sha256", "sha1", "sha384", "sha512"]
    settings.rsaSchemes = ["pkcs1"]
    settings.ecdsaSigHashes = ["sha256", "sha1", "sha384", "sha512"]
    settings.more_sig_schemes = []
    settings.useEncryptThenMAC = False
    settings.usePaddingExtension = False
    settings.use_heartbeat_extension = False
    settings.certificate_compression_send = []
    settings.certificate_compression_receive = []
    return settings


class TlsTransport:
    """One TLS connection with a pinned certificate.

    The callbacks run in the event loop: on_data for received bytes, and
    on_closed once when an established connection ended for any reason.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        expected_fingerprint: str | None,
        on_data: Callable[[bytes], None],
        on_closed: Callable[[Exception | None], None],
    ) -> None:
        self._address = (host, port)
        self._expected_fingerprint = (
            normalize_fingerprint(expected_fingerprint)
            if expected_fingerprint is not None
            else None
        )
        self._on_data = on_data
        self._on_closed = on_closed
        self._loop = asyncio.get_running_loop()
        self._established: asyncio.Future[str] = self._loop.create_future()
        self._ended = asyncio.Event()
        self._outgoing: deque[bytes] = deque()
        self._closing = False
        self._socket: socket.socket | None = None
        # The thread waits for the connection and for this pair, over which the
        # event loop tells it about data to send or that it should end.
        self._wake_receiver, self._wake_sender = socket.socketpair()
        self._wake_receiver.setblocking(False)
        self._wake_sender.setblocking(False)
        self._thread = threading.Thread(
            target=self._run, name=f"{__package__}-tls", daemon=True
        )

    async def connect(self) -> str:
        """Connect, check the certificate and return its fingerprint."""
        self._thread.start()
        try:
            # This does not cancel the future, which the thread still completes.
            await asyncio.wait((self._established,))
        except asyncio.CancelledError:
            # Nobody waits for the result any more.
            self._established.add_done_callback(
                lambda future: future.cancelled() or future.exception()
            )
            await self.close()
            raise
        return self._established.result()

    def write(self, data: bytes) -> None:
        """Send data; a failure ends the connection."""
        self._outgoing.append(data)
        self._wake()

    async def close(self) -> None:
        """End the connection and wait until its thread is done."""
        self._closing = True
        if self._thread.ident is None:
            self._close_wake_pair()
            return
        self._wake()
        if self._established.done():
            await self._wait_for_end()
        if not self._ended.is_set() and self._socket is not None:
            # The thread waits for a gateway that does not answer. Without a
            # socket it still tries to connect and ends by itself.
            with contextlib.suppress(OSError):
                self._socket.shutdown(socket.SHUT_RDWR)
        await self._wait_for_end()
        if self._ended.is_set():
            self._thread.join()  # reporting the end was its last step

    async def _wait_for_end(self) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await self._ended.wait()

    def _wake(self) -> None:
        # A full or closed pair means the thread is about to look or has ended.
        with contextlib.suppress(OSError):
            self._wake_sender.send(b"\0")

    def _close_wake_pair(self) -> None:
        self._wake_receiver.close()
        self._wake_sender.close()

    # --- in the event loop, called by the thread ----------------------------

    def _call(self, callback: Callable[..., None], *args: object) -> None:
        """Run a callback in the event loop, unless that is shutting down."""
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(callback, *args)

    def _connected(self, fingerprint: str) -> None:
        if not self._established.done():
            self._established.set_result(fingerprint)

    def _finished(self, error: Exception | None) -> None:
        self._close_wake_pair()
        self._ended.set()
        if not self._established.done():
            self._established.set_exception(error or TransportError("closed"))
        elif not self._established.exception():
            self._on_closed(error)

    # --- in the thread ------------------------------------------------------

    def _run(self) -> None:
        error: Exception | None = None
        tls: TLSConnection | None = None
        try:
            tls = self._open()
            self._exchange(tls)
        except TransportError as err:
            error = err
        except (OSError, TLSError) as err:
            error = TransportError(f"{type(err).__name__}: {err}")
            error.__cause__ = err
        except Exception as err:
            _LOGGER.debug("Unexpected error on the TLS connection", exc_info=True)
            error = TransportError(f"unexpected {type(err).__name__}")
            error.__cause__ = err
        finally:
            self._shut(tls)
            self._call(self._finished, error)

    def _open(self) -> TLSConnection:
        """Connect, complete the handshake and check the certificate."""
        connection = socket.create_connection(self._address, timeout=CONNECT_TIMEOUT)
        self._socket = connection
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        connection.settimeout(HANDSHAKE_TIMEOUT)
        tls = TLSConnection(connection)
        try:
            tls.handshakeClientCert(settings=_handshake_settings(), serverName=None)
            chain = tls.session.serverCertChain
            if chain is None or not chain.x509List:
                raise TransportError("gateway did not provide a certificate")
            certificate = bytes(chain.x509List[0].writeBytes())
            fingerprint = hashlib.sha256(certificate).hexdigest()
            if self._expected_fingerprint is not None and not hmac.compare_digest(
                fingerprint, self._expected_fingerprint
            ):
                raise CertificateMismatchError("gateway certificate changed")
        except BaseException:
            self._shut(tls)
            raise
        self._call(self._connected, fingerprint)
        return tls

    def _exchange(self, tls: TLSConnection) -> None:
        """Send queued data and pass on received data until told to end.

        tlslite's generators yield 0 or 1 while they wait to read or to write.
        """
        connection = self._socket
        assert connection is not None
        connection.setblocking(False)
        reader = tls.readAsync(min=1)
        writer: Iterator[int] | None = None
        with selectors.DefaultSelector() as selector:
            selector.register(self._wake_receiver, selectors.EVENT_READ)
            selector.register(connection, selectors.EVENT_READ)
            while True:
                while writer is not None or self._outgoing:
                    if writer is None:
                        writer = tls.writeAsync(self._outgoing.popleft())
                    if next(writer, None) is not None:
                        break  # the send buffer is full
                    writer = None

                while isinstance(received := next(reader), bytes):
                    if not received:
                        return  # the gateway ended the connection properly
                    self._call(self._on_data, received)
                    reader = tls.readAsync(min=1)

                if self._closing and writer is None and not self._outgoing:
                    return
                wants_to_write = writer is not None or received == 1
                selector.modify(
                    connection,
                    selectors.EVENT_READ
                    | (selectors.EVENT_WRITE if wants_to_write else 0),
                )
                selector.select()
                with contextlib.suppress(BlockingIOError):
                    self._wake_receiver.recv(4096)

    def _shut(self, tls: TLSConnection | None) -> None:
        """Say goodbye to the gateway and close the socket without raising."""
        connection = self._socket
        if connection is None:
            return
        with contextlib.suppress(Exception):
            connection.settimeout(1.0)
            if tls is not None:
                tls.close()
        with contextlib.suppress(OSError):
            connection.close()
