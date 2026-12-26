"""Small helpers for names and times."""

from __future__ import annotations

from datetime import UTC, datetime

from .const import DEFAULT_NAME


def gateway_name(site_name: str | None) -> str:
    """Return what a ConnectBox is called in Home Assistant.

    The name of the system is often just "Home", which does not tell what it is.
    """
    name = (site_name or "").strip()
    if not name:
        return DEFAULT_NAME
    return name if "connectbox" in name.casefold() else f"ConnectBox {name}"


def utc_datetime(timestamp: int | None) -> datetime | None:
    """Turn a Unix time of the ConnectBox into a date, if it is a valid one."""
    if not timestamp:
        return None
    try:
        return datetime.fromtimestamp(timestamp, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def utc_text(timestamp: int | None) -> str | None:
    """Return a Unix time of the ConnectBox as text for an attribute."""
    moment = utc_datetime(timestamp)
    return moment.isoformat() if moment is not None else None
