"""Pairing with a ConnectBox and checks before there is a pairing."""

from __future__ import annotations

from contextlib import suppress
from uuid import UUID, uuid4

from .connection import Session
from .const import DEFAULT_PORT
from .errors import ConnectBoxError, GatewayResponseError, PairingError
from .models import PairingData
from .protocol import OperationType, decode_pairing, encode_pairing

PAIRING_NICKNAME = "Home Assistant"


async def pair(
    host: str,
    gateway_uuid: UUID,
    *,
    timeout: float,
    port: int = DEFAULT_PORT,
    nickname: str = PAIRING_NICKNAME,
) -> PairingData:
    """Pair a new local identity after physical confirmation at the gateway."""
    app_uuid = uuid4()
    proposed_remote_uuid = uuid4()
    session = Session(gateway_uuid, app_uuid)
    try:
        fingerprint = await session.open(host, port, None)
        app_id, assigned_remote_uuid = decode_pairing(
            await session.request(
                OperationType.PAIR_REQUEST,
                encode_pairing(app_uuid, proposed_remote_uuid, nickname),
                timeout=timeout,
            )
        )
    except ConnectBoxError as err:
        raise PairingError("local pairing did not complete") from err
    finally:
        await session.close()
    return PairingData(
        app_uuid=app_uuid,
        remote_uuid=assigned_remote_uuid or proposed_remote_uuid,
        app_id=app_id,
        certificate_sha256=fingerprint,
    )


async def check_gateway_identity(
    host: str, gateway_uuid: UUID, *, port: int = DEFAULT_PORT
) -> None:
    """Check a known gateway over TLS without pairing or storing new trust.

    Only used after explicit reauth confirmation when UDP is unavailable. The
    session checks source and destination UUIDs before handling a reply. Even
    for an unpaired-request refusal, this checks that the reply reports the
    expected gateway UUID. Physical pairing is still required before accepting
    its certificate.
    """
    session = Session(gateway_uuid, uuid4())
    try:
        await session.open(host, port, None)
        with suppress(GatewayResponseError):
            await session.request(OperationType.VERSION_REQUEST)
    finally:
        await session.close()
