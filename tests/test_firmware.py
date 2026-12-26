"""Firmware packages as the official app ships them."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from custom_components.zehnder_connectbox.api import firmware
from custom_components.zehnder_connectbox.api.firmware import (
    FirmwareError,
    find_firmware,
    parse_firmware,
    read_firmware,
)


def package(
    version: tuple[int, int, int] = (1, 9, 0), payload: bytes = b"\x5a" * 1000
) -> bytes:
    """Build a package laid out like the app's Gateway-1.8.1.fw."""
    text = ".".join(str(part) for part in version).encode()
    header = b"".join(
        (
            b"Info",
            struct.pack("<IIII", 72, 2, len(payload), zlib.crc32(payload)),
            struct.pack("<IIII", 0, *version),
            text.ljust(32, b"\0"),
            b"\x03\x01",  # start of the component table
        )
    )
    # The app's file has 69 bytes before the payload.
    return header.ljust(69, b"\0") + payload


def test_a_valid_package() -> None:
    found = parse_firmware(package(), Path("Gateway-1.9.0.fw"))
    assert (found.version, found.version_text) == ((1, 9, 0), "1.9.0")


@pytest.mark.parametrize(
    "damaged",
    [
        b"Xnfo" + package()[4:],
        package()[:-1] + b"\0",
        package()[:-10],
        package()[:60],
        package().replace(b"1.9.0", b"1.9.1"),
    ],
)
def test_damaged_packages_are_refused(damaged: bytes) -> None:
    with pytest.raises(FirmwareError):
        parse_firmware(damaged, Path("x.fw"))


def test_a_huge_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(firmware, "FIRMWARE_MAX_SIZE", 100)
    path = tmp_path / "Gateway-1.9.0.fw"
    path.write_bytes(package())
    with pytest.raises(FirmwareError):
        read_firmware(path)
    with pytest.raises(FirmwareError):
        parse_firmware(package(), path)
    with pytest.raises(FirmwareError):
        read_firmware(tmp_path / "missing.fw")


def test_the_newest_valid_package_is_found(tmp_path: Path) -> None:
    (tmp_path / "Gateway-1.8.1.fw").write_bytes(package((1, 8, 1)))
    (tmp_path / "Gateway-1.9.0.fw").write_bytes(package((1, 9, 0)))
    (tmp_path / "Gateway-2.0.0.fw").write_bytes(package((2, 0, 0))[:-1])
    (tmp_path / "notes.txt").write_text("not a package")
    found, rejected = find_firmware(tmp_path)
    assert found is not None
    assert found.version == (1, 9, 0)
    assert [item.partition(":")[0] for item in rejected] == ["Gateway-2.0.0.fw"]
    assert find_firmware(tmp_path / "missing") == (None, [])
