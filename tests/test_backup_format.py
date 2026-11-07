"""Synthetic format and boundary checks; no camera settings are distributed."""
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backup_format import BackupFormatError, BackupProperty, MAX_BACKUP_BYTES, parse_backup


def checksum(image):
    struct.pack_into("<I", image, 32, sum(image[:32]) + sum(image[36:]))
    return bytes(image)


def make_image(groups, revision=4):
    """Write small artificial records from independently specified byte values."""
    width = 5 if revision == 2 else 6
    count = sum(len(group) for group in groups)
    row_start = 256 + len(groups) * 6
    data_start = (row_start + count * width + 15) // 16 * 16
    image = bytearray(data_start)
    struct.pack_into("<III4sIIII", image, 0, 0x02E80000, 0, 1,
                     f"BK{revision}\0".encode(), len(groups), count, data_start, 0)
    cursor = 0
    for group_index, group in enumerate(groups):
        struct.pack_into("<HI", image, 256 + group_index * 6, len(group), cursor)
        for item in group:
            row = row_start + cursor * width
            cursor += 1
            if item is None:
                image[row:row + width - 4] = bytes(width - 4)
                struct.pack_into("<I", image, row + width - 4, 0xFFFFFFFF)
                continue
            flags = item.get("attr", 0)
            value = item["data"]
            capacity = item.get("capacity", len(value))
            storage = len(image)
            if "capacity" in item:
                code = 0
                image.extend(struct.pack("<HH", len(value), capacity))
            elif len(value) > 254 or item.get("extended"):
                code = 255
                image.extend(struct.pack("<H", len(value)))
            else:
                code = len(value)
            image.extend(value + bytes(capacity - len(value)))
            if flags & 0x74:
                reset = item.get("reset", bytes(len(value)))
                if len(reset) != len(value):
                    raise ValueError("Synthetic reset value must have the current length")
                image.extend(reset + bytes(capacity - len(reset)))
            image[row:row + width - 4] = flags.to_bytes(width - 4, "little")
            struct.pack_into("<I", image, row + width - 4, (code << 24) | storage)
    struct.pack_into("<I", image, 28, len(image) - data_start)
    return checksum(image)


def patch_number(blob, offset, value, width=4):
    image = bytearray(blob)
    image[offset:offset + width] = value.to_bytes(width, "little")
    return checksum(image)


def row_offset(blob, index):
    groups = struct.unpack_from("<I", blob, 16)[0]
    width = 5 if blob[14] == ord("2") else 6
    return 256 + groups * 6 + index * width


class BackupFormatTests(unittest.TestCase):
    def setUp(self):
        self.base = make_image([[{"attr": 8, "data": b"A"}, None],
                                [{"attr": 0x40, "data": b"BC", "reset": b"DE"}]])

    def test_v4_preserves_flags_values_resets_and_sparse_ids(self):
        image = make_image([[{"attr": 0x108, "data": b"A"}, None], [],
                            [{"attr": 0x40, "data": b"BC", "reset": b"DE"}]])
        self.assertEqual(parse_backup(image), {
            0: BackupProperty(0x108, b"A", None),
            0x20000: BackupProperty(0x40, b"BC", b"DE"),
        })

    def test_v2_uses_its_own_entry_width(self):
        image = make_image([[{"attr": 8, "data": b"A"}, {"attr": 4, "data": b"B", "reset": b"C"}],
                            [{"attr": 0, "data": b"DE"}]], revision=2)
        self.assertEqual(parse_backup(image), {0: BackupProperty(8, b"A", None),
            1: BackupProperty(4, b"B", b"C"), 0x10000: BackupProperty(0, b"DE", None)})

    def test_extended_and_variable_records_use_correct_reset_position(self):
        image = make_image([[{"attr": 0x40, "data": b"X" * 300, "reset": b"Y" * 300},
                             {"attr": 0x10, "data": b"abc", "capacity": 7, "reset": b"def"},
                             {"attr": 0, "data": b"", "capacity": 0}]])
        actual = parse_backup(image)
        self.assertEqual(actual[0], BackupProperty(0x40, b"X" * 300, b"Y" * 300))
        self.assertEqual(actual[1], BackupProperty(0x10, b"abc", b"def"))
        self.assertEqual(actual[2], BackupProperty(0, b"", None))

    def test_input_type_length_and_complete_header(self):
        for image in (b"", bytes(255), bytes(MAX_BACKUP_BYTES + 1)):
            with self.subTest(length=len(image)), self.assertRaises(BackupFormatError):
                parse_backup(image)
        with self.assertRaises(TypeError):
            parse_backup(bytearray(self.base))

    def test_signature_layout_and_completion_guards(self):
        for offset, value in ((0, 0), (8, 0), (8, 2), (12, int.from_bytes(b"BK3\0", "little"))):
            with self.subTest(offset=offset, value=value), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(self.base, offset, value))

    def test_checksum_covers_header_padding_and_data(self):
        for offset in (4, 100, len(self.base) - 1, 32):
            image = bytearray(self.base)
            image[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(BackupFormatError):
                parse_backup(bytes(image))

    def test_exact_declared_length_is_required(self):
        size = struct.unpack_from("<I", self.base, 28)[0]
        for image in (self.base[:-1], self.base + b"\0", patch_number(self.base, 28, size + 1),
                      patch_number(self.base, 28, size - 1)):
            with self.assertRaises(BackupFormatError):
                parse_backup(image)

    def test_directory_count_and_data_overlap_guards(self):
        for offset, value in ((16, 0), (16, 65537), (20, 0), (20, 0xFFFFFFFF), (24, 256), (28, 0)):
            with self.subTest(offset=offset, value=value), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(self.base, offset, value))

    def test_subsystem_gap_overlap_and_out_of_bounds_are_rejected(self):
        for offset, value, width in ((258, 1, 4), (264, 1, 4), (264, 4, 4), (256, 4, 2), (262, 0, 2)):
            with self.subTest(offset=offset, value=value), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(self.base, offset, value, width))

    def test_property_pointer_must_stay_in_data_area(self):
        pointer = row_offset(self.base, 0) + 2
        for offset in (0, 255, len(self.base), 0xFFFFFF):
            with self.subTest(offset=offset), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(self.base, pointer, (1 << 24) | offset))

    def test_truncated_variable_and_extended_headers(self):
        pointer = row_offset(self.base, 0) + 2
        for code, missing in ((0, 3), (255, 1)):
            with self.subTest(code=code), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(self.base, pointer, (code << 24) | (len(self.base) - missing)))

    def test_variable_used_length_cannot_exceed_capacity(self):
        image = make_image([[{"data": b"A", "capacity": 2}]])
        start = struct.unpack_from("<I", image, 24)[0]
        with self.assertRaises(BackupFormatError):
            parse_backup(patch_number(image, start, 3, 2))

    def test_entire_current_and_reset_capacity_must_fit(self):
        for flags in (0, 0x40):
            image = make_image([[{"attr": flags, "data": b"A", "capacity": 4}]])
            start = struct.unpack_from("<I", image, 24)[0]
            with self.subTest(flags=flags), self.assertRaises(BackupFormatError):
                parse_backup(patch_number(image, start + 2, 5, 2))

    def test_shared_storage_is_valid_and_returns_independent_properties(self):
        image = make_image([[{"data": b"abcd"}, None]])
        locator = struct.unpack_from("<I", image, row_offset(image, 0) + 2)[0]
        image = patch_number(image, row_offset(image, 1) + 2, locator)
        actual = parse_backup(image)
        self.assertEqual(actual[0].data, b"abcd")
        self.assertEqual(actual[0], actual[1])

    def test_aliases_cannot_expand_output_without_bound(self):
        image = make_image([[{"data": b"X" * 65535}] + [None] * 33])
        locator = struct.unpack_from("<I", image, row_offset(image, 0) + 2)[0]
        for row in range(1, 34):
            image = patch_number(image, row_offset(image, row) + 2, locator)
        with self.assertRaisesRegex(BackupFormatError, "output limit"):
            parse_backup(image)


if __name__ == "__main__":
    unittest.main()
