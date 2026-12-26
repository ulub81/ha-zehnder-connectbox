"""Start and end of the absence planner's period."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity, DateTimeEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.models import GatewaySnapshot
from .coordinator import ConnectBoxConfigEntry
from .entity import EntityRequest, GatewayEntity, async_add_when_reported
from .helpers import utc_datetime

PARALLEL_UPDATES = 0

ABSENCE_START = DateTimeEntityDescription(
    key="absence_start", entity_category=EntityCategory.CONFIG
)
ABSENCE_END = DateTimeEntityDescription(
    key="absence_end", entity_category=EntityCategory.CONFIG
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the period once the ConnectBox reports the absence planner."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        if snapshot.run_state.standby_mode is not None:
            yield AbsenceStart, ABSENCE_START
            yield AbsenceEnd, ABSENCE_END

    async_add_when_reported(entry, async_add_entities, reported)


def _whole_minutes(value: datetime) -> int:
    """Return the Unix time in whole minutes, as the app offers it."""
    return int(value.timestamp()) // 60 * 60


class AbsenceStart(GatewayEntity, DateTimeEntity):
    """Start of the absence planner's period.

    While the planner is on, a change is written right away. While it is off,
    the time is kept until the planner is switched on, like in the app, where
    the period is saved together with the planner.
    """

    @property
    def native_value(self) -> datetime | None:
        """Return the saved or chosen start."""
        return utc_datetime(self.coordinator.absence_period()[0])

    async def async_set_value(self, value: datetime) -> None:
        """Change the start."""
        await self.coordinator.async_set_absence_period(start=_whole_minutes(value))


class AbsenceEnd(GatewayEntity, DateTimeEntity):
    """End of the absence planner's period, kept like its start."""

    @property
    def native_value(self) -> datetime | None:
        """Return the saved or chosen end."""
        return utc_datetime(self.coordinator.absence_period()[1])

    async def async_set_value(self, value: datetime) -> None:
        """Change the end."""
        await self.coordinator.async_set_absence_period(end=_whole_minutes(value))
