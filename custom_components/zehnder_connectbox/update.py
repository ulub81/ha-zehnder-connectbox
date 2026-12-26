"""Firmware update of the Zehnder system, as on the app's update page."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.translation import async_get_translations

from .api.firmware import (
    FIRMWARE_DIRECTORY,
    FirmwareError,
    FirmwarePackage,
    find_firmware,
    format_version_tuple,
    read_firmware,
)
from .api.models import GatewaySnapshot
from .api.profiles import Version, unpack_version
from .const import DOMAIN
from .coordinator import ConnectBoxConfigEntry, ConnectBoxCoordinator
from .entity import EntityRequest, GatewayEntity, async_add_when_reported

PARALLEL_UPDATES = 0

FIRMWARE_SCAN_INTERVAL = timedelta(minutes=10)
FIRMWARE = UpdateEntityDescription(
    key="firmware",
    device_class=UpdateDeviceClass.FIRMWARE,
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConnectBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the firmware update once the ConnectBox reports its version."""

    def reported(snapshot: GatewaySnapshot) -> Iterator[EntityRequest]:
        if snapshot.version.system_version is not None:
            yield FirmwareUpdate, FIRMWARE

    async_add_when_reported(entry, async_add_entities, reported)


def _refusal(key: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


class FirmwareUpdate(GatewayEntity, UpdateEntity):
    """Install a firmware package of the official app on the system.

    The official app ships the package of the whole system (ConnectBox and
    units), such as Gateway-1.8.1.fw, and offers it when it is newer than
    the installed system version. Home Assistant cannot download it: copy
    the file from the app into the folder zehnder_connectbox of the
    configuration. The newest valid package found there is offered.
    """

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    def __init__(
        self, coordinator: ConnectBoxCoordinator, description: UpdateEntityDescription
    ) -> None:
        super().__init__(coordinator, description)
        # The newest package found, without its contents.
        self._package: FirmwarePackage | None = None
        self._rejected: dict[str, str] = {}
        """Files that are no valid package, and why."""
        self._texts: dict[str, str] = {}
        self._uploaded: int | None = None
        """Uploaded share in percent while an upload is running."""

    async def async_added_to_hass(self) -> None:
        """Look for packages now and every few minutes."""
        await super().async_added_to_hass()
        self._texts = await async_get_translations(
            self.hass, self.hass.config.language, "common", {DOMAIN}
        )
        await self._async_scan()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_scan_and_write, FIRMWARE_SCAN_INTERVAL
            )
        )

    async def async_update(self) -> None:
        """Look for packages again when an update of the entity is requested."""
        await super().async_update()
        await self._async_scan()

    async def _async_scan_and_write(self, _now: object = None) -> None:
        await self._async_scan()
        self.async_write_ha_state()

    async def _async_scan(self) -> None:
        directory = Path(self.hass.config.path(FIRMWARE_DIRECTORY))
        package, self._rejected = await self.hass.async_add_executor_job(
            find_firmware, directory
        )
        # The file is read again for an installation.
        self._package = (
            FirmwarePackage(package.path, package.version, b"")
            if package is not None
            else None
        )

    @property
    def _installed(self) -> Version | None:
        return unpack_version(self.snapshot.version.system_version)

    @property
    def installed_version(self) -> str | None:
        """Return the installed system version."""
        installed = self._installed
        return format_version_tuple(installed) if installed else None

    @property
    def latest_version(self) -> str | None:
        """Return a newer package's version, else the installed version."""
        installed = self._installed
        if (
            self._package is not None
            and installed
            and self._package.version > installed
        ):
            return self._package.version_text
        return self.installed_version

    @property
    def release_summary(self) -> str:
        """Say where packages are looked for and what was left out.

        Home Assistant does not translate this text, so it comes in the language
        of the system.
        """
        lines = [
            self._text("firmware_found", file=self._package.path.name)
            if self._package is not None
            else self._text("firmware_copy", folder=FIRMWARE_DIRECTORY)
        ]
        lines += [self._text("firmware_left_out", file=name) for name in self._rejected]
        return "\n".join(lines)[:255]

    def _text(self, key: str, **values: str) -> str:
        return self._texts.get(f"component.{DOMAIN}.common.{key}", "").format(**values)

    @property
    def in_progress(self) -> bool:
        """Report the upload, then the update of the units the gateway runs."""
        progress = self.snapshot.update_progress
        return self._uploaded is not None or (progress is not None and progress.running)

    @property
    def update_percentage(self) -> int | None:
        """Return the upload's progress, then the progress of the unit update."""
        if self._uploaded is not None:
            return self._uploaded
        progress = self.snapshot.update_progress
        if progress is not None and progress.updating_device_id:
            return progress.progress
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the file name of the package that was found, and the others."""
        return {
            "package": self._package.path.name if self._package else None,
            "folder": FIRMWARE_DIRECTORY,
            "left_out": self._rejected,
        }

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Upload the newest package found, if it is newer than the installed."""
        if self._uploaded is not None:
            raise _refusal("firmware_update_running")
        found, installed = self._package, self._installed
        if found is None or installed is None or found.version <= installed:
            raise _refusal("firmware_not_newer")
        # Read and check the file again; it may have changed since the scan.
        try:
            package = await self.hass.async_add_executor_job(read_firmware, found.path)
        except FirmwareError as err:
            raise _refusal("firmware_invalid") from err
        if package.version != found.version:
            raise _refusal("firmware_invalid")
        self._show_progress(0, 1)
        try:
            await self.coordinator.async_execute(
                self.coordinator.client.upload_firmware(package, self._show_progress)
            )
        finally:
            self._uploaded = None
            self.async_write_ha_state()

    @callback
    def _show_progress(self, done: int, total: int) -> None:
        percentage = done * 100 // total
        if percentage != self._uploaded:
            self._uploaded = percentage
            self.async_write_ha_state()
