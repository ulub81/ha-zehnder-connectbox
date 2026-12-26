"""Small helpers for the entities."""

from __future__ import annotations

from datetime import UTC, datetime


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
