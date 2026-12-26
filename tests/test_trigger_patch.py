"""Offline selector and CLI tests with a small synthetic file pair."""
import contextlib
from hashlib import sha256
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trigger_patch as trigger


class TriggerPatchTests(unittest.TestCase):
    def setUp(self):
        prefix = bytes(range(21))
        suffix = bytes(range(40, 80))
        self.stock = prefix + b'\x02\x3b' + suffix
        self.installed = prefix + b'\x03\x23' + suffix
        fixture = patch.multiple(
            trigger, SIZE=len(self.stock), OFFSET=len(prefix),
            ORIGINAL_FW=sha256(self.stock).hexdigest(),
            FIRMWARE=sha256(self.installed).hexdigest())
        fixture.start()
        self.addCleanup(fixture.stop)

    def test_exact_pair_and_round_trip(self):
        result = trigger.transform(self.stock, 'install')
        self.assertEqual(result, self.installed)
        self.assertEqual(trigger.transform(result, 'restore'), self.stock)

    def test_wrong_operation_or_already_applied(self):
        for operation, data in [('update', self.stock), ('restore', self.stock),
                                ('install', self.installed)]:
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                trigger.transform(data, operation)

    def test_size_and_unrelated_byte_changes_rejected(self):
        for data in (self.stock[:-1], self.stock + b'\0', self.stock[:-1] + b'!'):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                trigger.transform(data, 'install')

    def test_bad_offset_rejected_even_if_input_hash_matches(self):
        with patch.object(trigger, 'OFFSET', trigger.OFFSET + 1), self.assertRaises(ValueError):
            trigger.transform(self.stock, 'install')

    def test_output_hash_required_in_both_directions(self):
        for operation, destination, data in [('install', 'FIRMWARE', self.stock),
                                             ('restore', 'ORIGINAL_FW', self.installed)]:
            with self.subTest(operation=operation), patch.object(trigger, destination, '0' * 64):
                with self.assertRaises(ValueError):
                    trigger.transform(data, operation)

    def run_cli(self, *args, expect_error=False):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            if expect_error:
                with self.assertRaises(SystemExit) as error:
                    trigger.main(list(map(str, args)))
                self.assertEqual(error.exception.code, 2)
            else:
                self.assertEqual(trigger.main(list(map(str, args))), 0)

    def test_cli_check_and_exclusive_output(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / '原文件.bin'
            output = Path(folder) / '验证输出.bin'
            source.write_bytes(self.stock)
            self.run_cli('install', source)
            self.run_cli('install', source, '--check-only')
            self.assertEqual(list(Path(folder).iterdir()), [source])
            self.run_cli('install', source, '--output', output)
            self.assertEqual(output.read_bytes(), self.installed)
            self.run_cli('install', source, '--output', source, expect_error=True)
            self.run_cli('restore', output, '--output', output, expect_error=True)
            self.assertEqual(source.read_bytes(), self.stock)
            self.assertEqual(output.read_bytes(), self.installed)

    def test_cli_bad_input_leaves_no_output(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'test.bin'
            output = Path(folder) / 'output.bin'
            source.write_bytes(self.stock + b'\0')
            self.run_cli('install', source, '--output', output, expect_error=True)
            self.assertFalse(output.exists())


if __name__ == '__main__':
    unittest.main()
