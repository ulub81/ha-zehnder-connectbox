"""Fixtures for tests against a simulated ConnectBox."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from unittest.mock import patch

import pytest

from custom_components.zehnder_connectbox.api.client import ConnectBoxClient

from .fake_gateway import (
    APP_UUID,
    CERTIFICATE,
    GATEWAY_UUID,
    NETWORK,
    FakeGateway,
    FakeTransport,
)

HOST = "192.0.2.1"


@pytest.fixture
def gateway() -> Iterator[FakeGateway]:
    """Provide a simulated ConnectBox in place of every TLS connection."""
    simulated = FakeGateway()
    NETWORK[HOST] = simulated
    with patch(
        "custom_components.zehnder_connectbox.api.connection.TlsTransport",
        FakeTransport,
    ):
        yield simulated
    NETWORK.clear()


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten the times a command waits for the gateway."""
    module = "custom_components.zehnder_connectbox.api"
    for name, value in (
        ("client.SETTLE_INTERVAL", 0.01),
        ("client.SETTLE_TIMEOUT", 0.05),
        ("client.LEVEL_SETTLE_TIMEOUT", 0.05),
        ("client.SUMMER_SETTLE_TIMEOUT", 0.05),
        ("client.FILTER_SETTLE_TIMEOUT", 0.05),
        ("client.COMMAND_PATIENCE", 0.3),
        ("connection.RECONNECT_DELAY", 0.02),
        ("connection.REQUEST_TIMEOUT", 0.1),
        ("telemetry.REQUEST_TIMEOUT", 0.1),
        ("telemetry.RECONNECT_PATIENCE", 0.2),
    ):
        monkeypatch.setattr(f"{module}.{name}", value)


@pytest.fixture
async def client(gateway: FakeGateway, fast: None) -> AsyncIterator[ConnectBoxClient]:
    """Provide a client that is paired with the simulated ConnectBox."""
    paired = ConnectBoxClient(HOST, GATEWAY_UUID, APP_UUID, CERTIFICATE)
    yield paired
    await paired.close()
