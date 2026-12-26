"""Errors of the ConnectBox client, independent of Home Assistant."""

from __future__ import annotations


class ConnectBoxError(Exception):
    """Base of all errors raised while talking to a ConnectBox."""


class TransportError(ConnectBoxError):
    """The ConnectBox could not be reached; nothing was changed on it."""


class CertificateMismatchError(TransportError):
    """The certificate of a previously trusted ConnectBox changed."""


class ProtocolError(ConnectBoxError):
    """The ConnectBox sent invalid data or did not confirm a change."""


class NoResponseError(ProtocolError):
    """A request was sent, but its answer is missing.

    The ConnectBox may have carried out the request.
    """


class GatewayResponseError(ProtocolError):
    """The ConnectBox refused a request."""

    def __init__(self, result: int, description: str | None = None) -> None:
        self.result = result
        super().__init__(description or f"gateway returned result {result}")


class PairingError(ConnectBoxError):
    """Pairing at the ConnectBox did not complete."""


class CommandValidationError(ValueError):
    """A command cannot run in the current state or with the supplied values."""

    def __init__(self, translation_key: str) -> None:
        self.translation_key = translation_key
        super().__init__(translation_key)
