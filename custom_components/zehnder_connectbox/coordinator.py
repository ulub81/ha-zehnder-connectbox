"""Shared state of one ConnectBox and the way commands are carried out."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import Counter
from collections.abc import Awaitable
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api.client import ConnectBoxClient
from .api.discovery import discover_gateways
from .api.errors import (
    CertificateMismatchError,
    CommandValidationError,
    ConnectBoxError,
    GatewayResponseError,
    TransportError,
)
from .api.models import GatewaySnapshot, Room, RunMode
from .api.profiles import format_version, product_name
from .const import (
    CONF_APP_UUID,
    CONF_CERTIFICATE_SHA256,
    CONF_GATEWAY_UUID,
    CONF_TELEMETRY_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_TELEMETRY_INTERVAL,
    DOMAIN,
    MANUFACTURER,
    MINOR_VERSION,
    POLL_INTERVAL,
)
from .helpers import gateway_name

try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # older Home Assistant logs every failure as an error
    UpdateFailedUnreachable = UpdateFailed  # type: ignore[assignment, misc]

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# The ConnectBox may refuse a connection shortly after the last one ended, as
# it does when the integration is reloaded.
SETUP_PATIENCE = 10.0
# The same for the regular update, for example after a unit refused a value.
UPDATE_PATIENCE = 5.0
# Several notifications arrive for one change, so the state is read after them.
CHANGE_SETTLE_TIME = 0.5
# The last state is kept during a short outage, such as a lost connection, so
# automations do not trip over entities that are unavailable for a moment.
OUTAGE_TOLERANCE = 60.0
OUTAGE_RETRY_INTERVAL = timedelta(seconds=5)
OUTAGE_MAXIMUM_INTERVAL = 60.0
# How often an unreachable ConnectBox is searched at another address.
REDISCOVERY_INTERVAL = 5 * 60.0
BACKGROUND_INTERVAL = 60.0
# The app suggests a period of one day when the absence planner is switched on.
ABSENCE_DEFAULT_DURATION = 24 * 60 * 60

# Newer versions link a unit to its ConnectBox by the ID of the device and
# deprecate the identifiers, which are the only way in older versions.
_SUPPORTS_VIA_DEVICE_ID = (
    "via_device_id"
    in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
)

type ConnectBoxConfigEntry = ConfigEntry[ConnectBoxCoordinator]


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")


async def async_remove_stored_data(hass: HomeAssistant, entry_id: str) -> None:
    """Remove what was remembered for a config entry."""
    await _store(hass, entry_id).async_remove()


class ConnectBoxCoordinator(DataUpdateCoordinator[GatewaySnapshot]):
    """Keep the state of one ConnectBox up to date and carry out commands."""

    config_entry: ConnectBoxConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConnectBoxConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title or DEFAULT_NAME,
            update_interval=POLL_INTERVAL,
            always_update=False,
        )
        self.gateway_uuid: str = entry.data[CONF_GATEWAY_UUID]
        self.client = ConnectBoxClient(
            entry.data[CONF_HOST],
            UUID(self.gateway_uuid),
            UUID(entry.data[CONF_APP_UUID]),
            entry.data[CONF_CERTIFICATE_SHA256],
            live_interval=60.0
            * entry.options.get(CONF_TELEMETRY_INTERVAL, DEFAULT_TELEMETRY_INTERVAL),
            on_change=self._gateway_changed,
        )
        self._reachable = asyncio.Event()
        self._failing_since: float | None = None
        self._searched_at: float | None = None
        self._registered: object = None
        # How often the device of a unit was deleted, by its identifier. Its
        # entities have to be created again if the unit comes back.
        self.deletions: Counter[str] = Counter()
        self._cancel_change_read: CALLBACK_TYPE | None = None
        self._cancel_next_change: CALLBACK_TYPE | None = None
        self._cancel_stop: CALLBACK_TYPE | None = None
        # Remembered over a restart: the last operating mode besides standby,
        # the last level of each room and situation besides standby, and the
        # absence period chosen while the planner is off.
        self._store = _store(hass, entry.entry_id)
        self._active_mode: int | None = None
        self._levels: dict[str, int] = {}
        self._absence: tuple[int | None, int | None] = (None, None)

    # --- life cycle ---------------------------------------------------------

    async def _async_setup(self) -> None:
        """Load what was remembered before the first update."""
        stored = await self._store.async_load() or {}
        self._active_mode = stored.get("run_mode")
        self._levels = dict(stored.get("levels", {}))
        start, end = stored.get("absence", (None, None))
        self._absence = (start, end)

    @callback
    def async_start(self) -> None:
        """Start to read what is not part of the regular update."""
        self._cancel_stop = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_stop
        )
        if self._polls:
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_read_in_background(),
                f"{self.name} background reads",
            )

    async def async_shutdown(self) -> None:
        """Stop updates and end the connection."""
        await super().async_shutdown()
        if self._cancel_stop is not None:
            self._cancel_stop()
            self._cancel_stop = None
        self._set_next_change(None)
        await self.client.close()
        if self._cancel_change_read is not None:
            self._cancel_change_read()
            self._cancel_change_read = None

    async def _async_stop(self, _event: Event) -> None:
        self._cancel_stop = None  # it was only valid once
        await self.async_shutdown()

    # --- updates ------------------------------------------------------------

    @property
    def _polls(self) -> bool:
        """Return whether polling is allowed; if not, only read on request."""
        return not self.config_entry.pref_disable_polling

    async def _async_update_data(self) -> GatewaySnapshot:
        """Read the state of the system and its rooms."""
        first = self.data is None
        try:
            await self.client.update(
                patience=SETUP_PATIENCE if first else UPDATE_PATIENCE
            )
            if first or not self._polls:
                with suppress(ConnectBoxError):
                    await self.client.read_gateway_data()
            if not self._polls:
                with suppress(ConnectBoxError):
                    if await self.client.read_telemetry():
                        await self.client.update(patience=UPDATE_PATIENCE)
        except CertificateMismatchError as err:
            self._reachable.clear()
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="certificate_changed"
            ) from err
        except ConnectBoxError as err:
            return await self._async_handle_outage(err)
        self._failing_since = self._searched_at = None
        self.update_interval = POLL_INTERVAL
        self._reachable.set()
        snapshot = self.client.snapshot
        self._take_note(snapshot)
        return snapshot

    async def _async_handle_outage(self, err: ConnectBoxError) -> GatewaySnapshot:
        """Bridge a short outage with the last state; report a longer one."""
        now = time.monotonic()
        self._reachable.clear()
        if self._failing_since is None:
            self._failing_since = now
        outage = now - self._failing_since
        _LOGGER.debug("No answer from the ConnectBox for %.0f s: %s", outage, err)
        if self.data is not None and outage < OUTAGE_TOLERANCE:
            self.update_interval = OUTAGE_RETRY_INTERVAL
            return self.data
        self.update_interval = timedelta(
            seconds=min(
                max(POLL_INTERVAL.total_seconds(), outage / 10), OUTAGE_MAXIMUM_INTERVAL
            )
        )
        if self._searched_at is None or now - self._searched_at > REDISCOVERY_INTERVAL:
            self._searched_at = now
            await self._async_search()
        raise UpdateFailedUnreachable(
            translation_domain=DOMAIN,
            translation_key="update_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    async def _async_search(self) -> None:
        """Look for the ConnectBox at another address of the local network."""
        targets = await network.async_get_ipv4_broadcast_addresses(self.hass)
        try:
            found = await discover_gateways(str(address) for address in targets)
        except OSError as err:
            _LOGGER.debug("The local network could not be searched: %s", err)
            return
        gateway = found.get(UUID(self.gateway_uuid))
        if gateway is None or gateway.host == self.client.connection.host:
            return
        _LOGGER.info("The ConnectBox moved to another address in the local network")
        self.client.connection.host = gateway.host
        self.update_interval = OUTAGE_RETRY_INTERVAL
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, CONF_HOST: gateway.host}
        )

    @callback
    def _gateway_changed(self) -> None:
        """Read the state soon after the gateway announced a change.

        A requested refresh is dropped while an update is running, which may
        have read the state before the change, and when other data is published
        meanwhile. A timer makes sure that the state is read once more.
        """
        if self._cancel_change_read is None:
            self._cancel_change_read = async_call_later(
                self.hass, CHANGE_SETTLE_TIME, self._async_read_change
            )

    async def _async_read_change(self, _now: datetime) -> None:
        self._cancel_change_read = None
        await self.async_refresh()

    async def _async_read_in_background(self) -> None:
        """Read the gateway's own data and the values of the units when due."""
        while True:
            await self._reachable.wait()
            try:
                if await self.client.read_gateway_data():
                    self._publish()
                if await self.client.read_telemetry():
                    # The gateway reports the values with its state.
                    await self.async_refresh()
            except ConnectBoxError as err:
                # The regular update notices an outage as well and reports it.
                _LOGGER.debug("Background reads interrupted: %s", err)
                await asyncio.sleep(OUTAGE_RETRY_INTERVAL.total_seconds())
            except Exception:
                _LOGGER.exception("Unexpected error in the background reads")
                await asyncio.sleep(BACKGROUND_INTERVAL)
            await self.client.wait_for_work(BACKGROUND_INTERVAL)

    @callback
    def _publish(self) -> None:
        """Show what the client read besides the regular update."""
        if self.data is None:
            return
        snapshot = self.client.snapshot
        if snapshot != self.data:
            self._take_note(snapshot)
            self.async_set_updated_data(snapshot)

    @callback
    def _take_note(self, snapshot: GatewaySnapshot) -> None:
        """Keep the devices and the remembered values up to date."""
        self._register_devices(snapshot)
        self._remember(snapshot)
        self._set_next_change(snapshot.next_change(time.time()))

    @callback
    def _set_next_change(self, moment: float | None) -> None:
        """Update at the time a boost or another limited change ends."""
        if self._cancel_next_change is not None:
            self._cancel_next_change()
            self._cancel_next_change = None
        if moment is not None:
            self._cancel_next_change = async_call_later(
                self.hass, max(0.0, moment - time.time()) + 1.0, self._change_ended
            )

    @callback
    def _change_ended(self, _now: datetime) -> None:
        self._cancel_next_change = None
        self.async_update_listeners()
        self._gateway_changed()

    # --- commands -----------------------------------------------------------

    async def async_execute[T](self, command: Awaitable[T]) -> T:
        """Wait for a command of the client, show its effect, translate errors."""
        try:
            return await command
        except CommandValidationError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=err.translation_key
            ) from err
        except CertificateMismatchError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="certificate_changed"
            ) from err
        except GatewayResponseError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="command_rejected"
            ) from err
        except TransportError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except ConnectBoxError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from err
        finally:
            self._publish()

    async def async_set_power(self, enabled: bool) -> None:
        """Put the whole system into standby or restore its last mode."""
        await self.async_execute(
            self.client.set_run_mode(self.active_mode if enabled else RunMode.OFF)
        )

    async def async_wake(self) -> None:
        """Leave standby, if the system is in it."""
        await self.async_execute(self.client.wake(self.active_mode))

    @property
    def active_mode(self) -> RunMode:
        """Return the last operating mode besides standby."""
        with suppress(ValueError):
            if self._active_mode is not None:
                return RunMode(self._active_mode)
        # Unknown after an installation during standby.
        scheduled = self.data.run_state.week_plan
        return RunMode.AUTOMATIC if scheduled else RunMode.MANUAL

    def last_level(self, room: Room) -> int | None:
        """Return the last level besides standby for the active situation."""
        mode = self.data.run_state.temperature_mode
        return self._levels.get(f"{room.room_id}_{mode}")

    def absence_period(self) -> tuple[int | None, int | None]:
        """Return the saved period while the planner is on, else the chosen one."""
        run_state = self.data.run_state
        if run_state.absence_planned:
            return run_state.standby_start, run_state.standby_end
        return self._absence

    async def async_set_absence(self, enabled: bool) -> None:
        """Switch the absence planner on for the chosen period, or off.

        Without a chosen period the planner starts now and ends a day later,
        as the app suggests when the planner is switched on.
        """
        start, end = self.absence_period()
        if not enabled:
            await self.async_execute(self.client.set_absence(False))
            # Offer the period again when the planner is switched back on.
            self._choose_absence(start, end)
            return
        if start is None:
            start = int(time.time()) // 60 * 60
        if end is None:
            end = start + ABSENCE_DEFAULT_DURATION
        await self.async_execute(self.client.set_absence(True, start, end))
        self._choose_absence(None, None)

    async def async_set_absence_period(
        self, *, start: int | None = None, end: int | None = None
    ) -> None:
        """Change the period; it is written right away while the planner is on."""
        if self.data.run_state.absence_planned:
            await self.async_execute(self.client.set_absence(True, start, end))
            return
        chosen_start, chosen_end = self._absence
        self._choose_absence(
            start if start is not None else chosen_start,
            end if end is not None else chosen_end,
        )

    @callback
    def _choose_absence(self, start: int | None, end: int | None) -> None:
        if (start, end) != self._absence:
            self._absence = (start, end)
            self._save()
            self.async_update_listeners()

    # --- remembered values --------------------------------------------------

    @callback
    def _remember(self, snapshot: GatewaySnapshot) -> None:
        """Remember what a switched-off system or room should return to."""
        run_mode = snapshot.run_state.run_mode
        mode = self._active_mode if run_mode == RunMode.OFF else run_mode
        levels = {
            f"{room.room_id}_{value.temperature_mode}": value.level
            for room in snapshot.rooms
            for value in room.ventilation
            if value.level
        }
        levels = {**self._levels, **levels}
        if (mode, levels) != (self._active_mode, self._levels):
            self._active_mode = mode
            self._levels = levels
            self._save()

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "run_mode": self._active_mode,
                "levels": self._levels,
                "absence": self._absence,
            },
            1.0,
        )

    # --- devices ------------------------------------------------------------

    @callback
    def _rename_entry(self, snapshot: GatewaySnapshot) -> None:
        """Give an entry of an earlier version a better title once.

        A title the user chose is kept.
        """
        entry = self.config_entry
        if entry.minor_version < MINOR_VERSION and snapshot.site is not None:
            unchanged = entry.title == snapshot.site.name
            self.hass.config_entries.async_update_entry(
                entry,
                title=gateway_name(entry.title) if unchanged else entry.title,
                minor_version=MINOR_VERSION,
            )

    def unit_identifier(self, device_id: int) -> str:
        """Return the identifier of a unit in the device registry."""
        return f"{self.gateway_uuid}:{device_id}"

    @callback
    def _register_devices(self, snapshot: GatewaySnapshot) -> None:
        """Keep the ConnectBox and its units in the device registry."""
        self._rename_entry(snapshot)
        described = (
            self.config_entry.title,
            snapshot.version,
            [
                (
                    unit.room.name,
                    unit.device.key,
                    unit.device.hardware_version,
                    unit.device.software_version,
                )
                for unit in snapshot.units
            ],
        )
        if described == self._registered:
            return
        self._registered = described
        registry = dr.async_get(self.hass)
        gateway = registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, self.gateway_uuid)},
            manufacturer=MANUFACTURER,
            model="ConnectBox CU-RF-ZMA",
            name=self.config_entry.title or DEFAULT_NAME,
            sw_version=format_version(snapshot.version.connectbox_version),
            serial_number=snapshot.version.serial_number,
        )
        link: dict[str, Any] = (
            {"via_device_id": gateway.id}
            if _SUPPORTS_VIA_DEVICE_ID
            else {"via_device": (DOMAIN, self.gateway_uuid)}
        )
        for room, device in ((unit.room, unit.device) for unit in snapshot.units):
            registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, self.unit_identifier(device.device_id))},
                manufacturer=MANUFACTURER,
                model=product_name(device),
                name=f"{room.name.strip()} {product_name(device)}",
                hw_version=(
                    str(device.hardware_version) if device.hardware_version else None
                ),
                sw_version=format_version(device.software_version),
                suggested_area=room.name.strip(),
                **link,
            )
