"""The firmware update entity."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.zehnder_connectbox.const import DOMAIN

from ..fake_gateway import FakeGateway
from ..test_firmware import package
from .conftest import entity_id


@pytest.fixture
def folder(hass, tmp_path: Path) -> Path:
    """Use a folder for the packages that belongs to the test."""
    hass.config.config_dir = str(tmp_path)
    packages = tmp_path / DOMAIN
    packages.mkdir()
    return packages


async def look_again(hass) -> None:
    """Search the folder again."""
    from homeassistant.helpers.entity_component import async_update_entity

    await async_update_entity(hass, entity_id(hass, "update.firmware"))
    await hass.async_block_till_done()


async def install(hass) -> None:
    """Install the offered package."""
    await hass.services.async_call(
        "update",
        "install",
        {"entity_id": entity_id(hass, "update.firmware")},
        blocking=True,
    )


async def test_without_a_package(hass, folder, gateway, loaded, state) -> None:
    update = state("update.firmware")
    assert update.state == "off"
    assert update.attributes["installed_version"] == "1.8.1"
    assert update.attributes["latest_version"] == "1.8.1"
    assert "Gateway-x.y.z.fw" in update.attributes["release_summary"]


async def test_the_hint_is_in_the_language_of_the_system(
    hass, folder, gateway, entry, state
) -> None:
    hass.config.language = "de"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    summary = state("update.firmware").attributes["release_summary"]
    assert "in den Ordner zehnder_connectbox" in summary


async def test_a_newer_package_is_installed(
    hass, folder: Path, gateway: FakeGateway, loaded, state
) -> None:
    (folder / "Gateway-1.9.0.fw").write_bytes(package())
    (folder / "Gateway-2.0.0.fw").write_bytes(b"damaged")
    await look_again(hass)
    update = state("update.firmware")
    assert update.state == "on"
    assert update.attributes["latest_version"] == "1.9.0"
    assert update.attributes["package"] == "Gateway-1.9.0.fw"
    assert update.attributes["release_summary"].splitlines() == [
        "File found: Gateway-1.9.0.fw",
        "Not usable: Gateway-2.0.0.fw",
    ]
    assert "start like" in update.attributes["left_out"]["Gateway-2.0.0.fw"]
    await install(hass)
    assert gateway.firmware_installed == package()
    assert state("update.firmware").attributes["in_progress"] is False


async def test_a_package_that_changed_is_not_installed(
    hass, folder: Path, gateway, loaded
) -> None:
    path = folder / "Gateway-1.9.0.fw"
    path.write_bytes(package())
    await look_again(hass)
    for contents in (package()[:-1], package((1, 9, 1))):
        path.write_bytes(contents)
        with pytest.raises(HomeAssistantError) as error:
            await install(hass)
        assert error.value.translation_key == "firmware_invalid"
    assert gateway.firmware_installed is None


async def test_an_older_package_is_not_offered(
    hass, folder: Path, gateway, loaded, state
) -> None:
    (folder / "Gateway-1.8.1.fw").write_bytes(package((1, 8, 1)))
    await look_again(hass)
    assert state("update.firmware").state == "off"
    with pytest.raises(HomeAssistantError):
        await install(hass)
