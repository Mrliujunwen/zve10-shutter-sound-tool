"""Offline tests for the on-camera program backup. All data are synthetic."""
import base64
from hashlib import sha256
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trigger_backup as backup
from camera_transport import CameraError

BASH = Path('C:/Program Files/Git/bin/bash.exe')
if not BASH.is_file():
    BASH = Path(shutil.which('bash') or '/unavailable-bash')


def metadata(free=True):
    boot = bytearray(512)
    struct.pack_into('<HBHBHHBH', boot, 11, 512, 32, 1, 1, 512, 0, 0xf8, 125)
    struct.pack_into('<I', boot, 32, 1024000)
    boot[54:62], boot[510:] = b'FAT16   ', b'\x55\xaa'
    table = b'\xf8\xff\xff\xff' + (b'\x00' if free else b'\xff') * 63996
    return [base64.b64encode(b).decode() for b in (boot, boot, table, table)]


class BackupChecks(unittest.TestCase):
    def test_bad_direction_uses_no_device(self):
        device = Mock()
        with self.assertRaises(ValueError):
            backup.ensure_program_backup(device, 'reset')
        self.assertEqual(device.mock_calls, [])

    def test_restore_requires_existing_regular_file(self):
        for operation, status in [('restore', 'missing'), ('restore', 'invalid'), ('install', 'invalid')]:
            device = Mock()
            device.marked.return_value = status
            with self.assertRaises(CameraError):
                backup.ensure_program_backup(device, operation)
            device.command.assert_not_called()

    def test_valid_copy_never_rewritten(self):
        for operation in ('restore', 'install'):
            device = Mock()
            device.marked.return_value = 'present'
            device.sha.return_value = backup.ORIGINAL_FW
            backup.ensure_program_backup(device, operation)
            device.command.assert_called_once()
            self.assertNotIn('>', device.command.call_args.args[0])
            device.sha.assert_called_once_with(backup._BACKUP)

    def test_corrupt_copy_aborts(self):
        device = Mock()
        device.marked.return_value = 'present'
        device.sha.return_value = '0' * 64
        with self.assertRaises(CameraError):
            backup.ensure_program_backup(device, 'install')
        self.assertNotIn('>', device.command.call_args.args[0])

    def test_capacity_or_uncertain_metadata_blocks_creation(self):
        a, b, c, d = metadata()
        for blocks in (metadata(False), [''], [a, base64.b64encode(bytes(512)).decode()],
                       [a, b, c, ''], [a, b, c, metadata(False)[3]],
                       [base64.b64encode(bytes(512)).decode()] * 2):
            device = Mock()
            device.marked.side_effect = ['missing'] + blocks
            with self.assertRaises(CameraError):
                backup.ensure_program_backup(device, 'install')
            device.command.assert_called_once_with('sync')

    def test_install_checks_capacity_and_verifies_after_create(self):
        device = Mock()
        device.marked.side_effect = ['missing'] + metadata()
        device.sha.return_value = backup.ORIGINAL_FW
        backup.ensure_program_backup(device, 'install')
        for call in device.marked.call_args_list[1:]:
            self.assertIn('dd if=/dev/nflasha11', call.args[0])
            self.assertNotIn('of=', call.args[0])
        self.assertIn('set -C', device.command.call_args_list[1].args[0])
        device.sha.assert_called_once_with(backup._BACKUP)


@unittest.skipUnless(BASH.is_file(), 'Requires a local Bash executable')
class BackupShell(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='zve10-backup-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.program = self.root / backup._PROGRAM.lstrip('/')
        self.dest = self.root / backup._BACKUP.lstrip('/')
        self.program.parent.mkdir()
        self.dest.parent.mkdir()
        self.original = b'original sample'
        self.program.write_bytes(self.original)
        (self.root / 'mounts').write_text('/dev/nflasha11 /log vfat rw,relatime 0 0\n')

    def script(self, before_open='', cat='command cat "$@"'):
        with patch.object(backup, 'SIZE', len(self.original)), \
             patch.object(backup, 'ORIGINAL_FW', sha256(self.original).hexdigest()):
            shell = (backup._create().replace('/bin/busybox sha256sum', 'test_hash')
                     .replace('/bin/busybox ', '').replace('/system', './system')
                     .replace('/log', './log').replace('nflasha11 ./log', 'nflasha11 /log')
                     .replace('/proc/mounts', './mounts')
                     .replace('set -C', before_open + '\nset -C'))
        prefix = r'''
sync() { :; }
test_hash() {
  sum=$(command sha256sum -b "$1") || return 1
  printf '%s  %s\n' "${sum%% *}" "$1"
}
''' + 'cat() { ' + cat + '; }\n'
        return subprocess.run([str(BASH), '--noprofile', '--norc', '-s'], cwd=self.root,
                              input=prefix + shell, text=True, timeout=15, capture_output=True)

    def test_exclusive_success_and_no_clobber(self):
        result = self.script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.dest.read_bytes(), self.original)
        self.assertNotEqual(self.script().returncode, 0)
        self.assertEqual(self.dest.read_bytes(), self.original)

    def test_failed_copy_cleans_owned_file(self):
        result = self.script(cat='printf short; return 1')
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertFalse(self.dest.exists())

    def test_racing_destination_survives(self):
        result = self.script(before_open='printf external > ./log/.soundlab-avcam-original.bin')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.dest.read_bytes(), b'external')

    def test_unexpected_program_fails_without_creating_backup(self):
        self.program.write_bytes(b'changed')
        result = self.script()
        self.assertEqual(result.returncode, 72, result.stderr)
        self.assertFalse(self.dest.exists())


if __name__ == '__main__':
    unittest.main()
