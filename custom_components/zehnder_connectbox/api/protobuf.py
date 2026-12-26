"""Minimal Protocol Buffers wire helpers used by the ConnectBox protocol."""

from __future__ import annotations

from enum import IntEnum
from typing import NamedTuple

from .errors import ProtocolError


class ProtobufDecodeError(ProtocolError):
    """Raised when a message cannot be decoded safely."""


class WireType(IntEnum):
    """Protocol Buffers wire types used by the gateway."""

    VARINT = 0
    FIXED_64 = 1
    BYTES = 2
    FIXED_32 = 5


_WIRE_TYPES = {int(item): item for item in WireType}
_FIXED_LENGTHS = {WireType.FIXED_64: 8, WireType.FIXED_32: 4}


class Field(NamedTuple):
    """A decoded wire field."""

    number: int
    wire_type: WireType
    value: int | bytes


type Fields = tuple[Field, ...]


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as a Protocol Buffers varint."""
    if value < 0:
        raise ValueError("varint values cannot be negative")

    encoded = bytearray()
    while value >= 0x80:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _field_key(number: int, wire_type: WireType) -> bytes:
    if number < 1:
        raise ValueError("field numbers must be positive")
    return encode_varint((number << 3) | int(wire_type))


def encode_uint(number: int, value: int) -> bytes:
    """Encode an unsigned integer field."""
    return _field_key(number, WireType.VARINT) + encode_varint(value)


def encode_bytes(number: int, value: bytes) -> bytes:
    """Encode a length-delimited field."""
    return _field_key(number, WireType.BYTES) + encode_varint(len(value)) + value


def encode_string(number: int, value: str) -> bytes:
    """Encode a UTF-8 string field."""
    return encode_bytes(number, value.encode())


def encode_field(field: Field) -> bytes:
    """Encode one already decoded field again."""
    if field.wire_type is WireType.VARINT:
        return encode_uint(field.number, int(field.value))
    value = bytes(field.value)
    if field.wire_type is WireType.BYTES:
        return encode_bytes(field.number, value)
    if len(value) != _FIXED_LENGTHS[field.wire_type]:
        raise ProtocolError("invalid fixed-width Protocol Buffers field")
    return _field_key(field.number, field.wire_type) + value


def encode_fields(fields: Fields) -> bytes:
    """Encode decoded fields again, including those with an unknown meaning."""
    return b"".join(encode_field(field) for field in fields)


def decode_fields(message: bytes) -> Fields:
    """Decode the supported wire types without interpreting message schemas."""
    fields: list[Field] = []
    offset = 0
    size = len(message)
    while offset < size:
        key, offset = _decode_varint(message, offset)
        number = key >> 3
        if number == 0:
            raise ProtobufDecodeError("invalid field number 0")
        wire_type = _WIRE_TYPES.get(key & 0x07)
        if wire_type is None:
            raise ProtobufDecodeError("unsupported wire type")
        value: int | bytes
        if wire_type is WireType.VARINT:
            value, offset = _decode_varint(message, offset)
        else:
            if wire_type is WireType.BYTES:
                length, offset = _decode_varint(message, offset)
            else:
                length = _FIXED_LENGTHS[wire_type]
            end = offset + length
            if end > size:
                raise ProtobufDecodeError(f"truncated {wire_type.name} field")
            value = message[offset:end]
            offset = end
        fields.append(Field(number, wire_type, value))
    return tuple(fields)


def _decode_varint(message: bytes, offset: int) -> tuple[int, int]:
    try:
        value = message[offset]
        offset += 1
        if value < 0x80:
            return value, offset
        value &= 0x7F
        for shift in range(7, 70, 7):
            current = message[offset]
            offset += 1
            value |= (current & 0x7F) << shift
            if current < 0x80:
                return value, offset
    except IndexError:
        raise ProtobufDecodeError("truncated varint") from None
    raise ProtobufDecodeError("varint is longer than 10 bytes")


def decode_packed_uints(value: bytes) -> tuple[int, ...]:
    """Decode a packed repeated field of varints."""
    values: list[int] = []
    offset = 0
    while offset < len(value):
        item, offset = _decode_varint(value, offset)
        values.append(item)
    return tuple(values)


def uint_value(fields: Fields, number: int) -> int | None:
    """Return the first varint value for a field number."""
    for field in fields:
        if field.number == number and field.wire_type is WireType.VARINT:
            return int(field.value)
    return None


def bytes_value(fields: Fields, number: int) -> bytes | None:
    """Return the first byte value for a field number."""
    for field in fields:
        if field.number == number and field.wire_type is WireType.BYTES:
            return bytes(field.value)
    return None


def text_value(fields: Fields, number: int) -> str | None:
    """Return the first text for a field number; an empty one counts as missing."""
    value = bytes_value(fields, number)
    return value.decode(errors="replace") if value else None


def uint_values(fields: Fields, number: int) -> tuple[int, ...]:
    """Return every varint value for a field number."""
    return tuple(
        int(field.value)
        for field in fields
        if field.number == number and field.wire_type is WireType.VARINT
    )


def bytes_values(fields: Fields, number: int) -> tuple[bytes, ...]:
    """Return every byte value for a field number."""
    return tuple(
        bytes(field.value)
        for field in fields
        if field.number == number and field.wire_type is WireType.BYTES
    )


def repeated_uints(fields: Fields, number: int) -> tuple[int, ...]:
    """Return a repeated number field, written one by one or packed."""
    values = list(uint_values(fields, number))
    for packed in bytes_values(fields, number):
        values.extend(decode_packed_uints(packed))
    return tuple(values)
