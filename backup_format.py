"""Bounded, read-only decoding of this camera's saved settings format.

The on-disk BK2/BK4 record layouts are supported within the layout observed on
the ZV-E10 2.02. This is not a general firmware editor: there is no serialization
or write API. Opaque header fields are covered by the checksum and preserved in
the caller's original backup, rather than interpreted as settings.
"""
from dataclasses import dataclass


MAX_BACKUP_BYTES = 2 * 1024 * 1024
_HEADER_BYTES = 256
_LAYOUT_TAG = 0x02E80000
_RESET_FLAGS = 0x74


class BackupFormatError(ValueError):
    """The supplied bytes do not describe a complete supported settings file."""


@dataclass(frozen=True, slots=True)
class BackupProperty:
    attr: int
    data: bytes
    resetData: bytes | None


def parse_backup(blob: bytes) -> dict[int, BackupProperty]:
    """Decode settings without trusting lengths, offsets, or directory indices.

    Complete saved images, a contiguous subsystem directory, and the observed
    layout tag are required. A property may share storage with another property;
    the total returned byte payload is nevertheless limited to 2 MiB.
    """
    if not isinstance(blob, bytes):
        raise TypeError("Backup input must be immutable bytes")
    total = len(blob)
    if not _HEADER_BYTES <= total <= MAX_BACKUP_BYTES:
        raise BackupFormatError("Backup length is outside the supported range")

    def number(offset: int, width: int = 4) -> int:
        return int.from_bytes(blob[offset:offset + width], "little")

    revision = blob[12:16]
    if revision not in (b"BK2\0", b"BK4\0"):
        raise BackupFormatError("Unsupported backup revision")
    if number(0) != _LAYOUT_TAG:
        raise BackupFormatError("Unsupported backup layout")
    if number(8) != 1:
        raise BackupFormatError("Backup was not marked complete")

    group_count = number(16)
    row_count = number(20)
    payload_start = number(24)
    payload_length = number(28)
    if not 1 <= group_count <= 65536 or row_count == 0:
        raise BackupFormatError("Invalid backup directory counts")
    if payload_start < _HEADER_BYTES or payload_length == 0 or payload_start + payload_length != total:
        raise BackupFormatError("Backup data extent does not match its file length")
    row_width = 5 if revision == b"BK2\0" else 6
    rows_start = _HEADER_BYTES + group_count * 6
    if rows_start + row_count * row_width > payload_start:
        raise BackupFormatError("Backup directory overlaps its data area")
    if number(32) != sum(blob[:32]) + sum(blob[36:]):
        raise BackupFormatError("Backup checksum does not match")

    # Validate the complete directory before exposing any property values.
    groups: list[tuple[int, int]] = []
    expected_row = 0
    for group in range(group_count):
        entry = _HEADER_BYTES + group * 6
        count = number(entry, 2)
        first = number(entry + 2)
        if first != expected_row or first + count > row_count:
            raise BackupFormatError("Subsystem directory is not a bounded contiguous partition")
        groups.append((first, count))
        expected_row += count
    if expected_row != row_count:
        raise BackupFormatError("Subsystem directory does not account for every row")

    def data_span(offset: int, length: int) -> None:
        if offset < payload_start or offset > total or length > total - offset:
            raise BackupFormatError("Property storage exceeds the backup data area")

    result: dict[int, BackupProperty] = {}
    returned_bytes = 0
    for group, (first, count) in enumerate(groups):
        for ordinal in range(count):
            row = rows_start + (first + ordinal) * row_width
            flags = number(row, row_width - 4)
            locator = number(row + row_width - 4)
            if locator == 0xFFFFFFFF:
                continue
            storage = locator & 0xFFFFFF
            length_code = locator >> 24
            if length_code == 0:
                data_span(storage, 4)
                used = number(storage, 2)
                capacity = number(storage + 2, 2)
                storage += 4
            elif length_code == 255:
                data_span(storage, 2)
                used = capacity = number(storage, 2)
                storage += 2
            else:
                used = capacity = length_code
            if used > capacity:
                raise BackupFormatError("Property length exceeds its reserved capacity")
            has_reset = bool(flags & _RESET_FLAGS)
            data_span(storage, capacity * (2 if has_reset else 1))
            returned_bytes += used * (2 if has_reset else 1)
            if returned_bytes > MAX_BACKUP_BYTES:
                raise BackupFormatError("Aliased property payloads exceed the output limit")
            current = blob[storage:storage + used]
            reset = blob[storage + capacity:storage + capacity + used] if has_reset else None
            result[(group << 16) | ordinal] = BackupProperty(flags, current, reset)
    return result
