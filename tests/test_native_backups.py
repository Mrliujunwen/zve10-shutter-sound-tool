"""Offline backup fault tests with synthetic sound files and mocked mounts."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_backend as camera
from native_backups import ensure_native_backups

BASH = Path('C:/Program Files/Git/bin/bash.exe')
if not BASH.is_file():
    BASH = Path(shutil.which('bash') or '/unavailable-bash')

NATIVE = bytes(1216)
STOCK = b'simulated stock program'
RO = '/dev/nflasha15 /usr ext2 ro,relatime 0 0\n'
RW = RO.replace(' ro,', ' rw,')


class BackupTests(unittest.TestCase):
    def test_nonreadonly_start_refuses_transaction(self):
        device = Mock()
        device.command.return_value = RW
        with self.assertRaises(camera.CameraError):
            ensure_native_backups(device)
        device.command.assert_called_once_with('cat /proc/mounts')
        device.read_file.assert_not_called()

    def test_failure_retries_readonly_without_reporting_success(self):
        device = Mock()
        device.command.side_effect = [RO, camera.CameraError('shell failure'), RW, '', RO]
        with self.assertRaises(camera.CameraError):
            ensure_native_backups(device)
        self.assertIn('mount -o remount,ro /usr', device.command.call_args_list[-2].args[0])
        self.assertEqual(device.command.call_args.args[0], 'cat /proc/mounts')
        device.read_file.assert_not_called()

    def test_wrong_readback_fails_even_after_successful_transaction(self):
        device = Mock()
        device.command.side_effect = [RO, '', RO]
        device.read_file.side_effect = [NATIVE, b'X' * 1216]
        with patch.object(camera, 'NATIVE_SHA', camera.sha(NATIVE)), self.assertRaises(camera.CameraError):
            ensure_native_backups(device)
        self.assertEqual(device.read_file.call_count, 2)


@unittest.skipUnless(BASH.is_file(), 'Requires local Bash for shell transaction tests')
class ShellBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='zve10-originals-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / camera.DIRECTORY.lstrip('/')
        self.audio.mkdir(parents=True)
        self.firmware = self.root / 'system/av-cam.bin'
        self.firmware.parent.mkdir()
        self.firmware.write_bytes(STOCK)
        self.mounts = self.root / 'mounts'
        self.mounts.write_text(RO)
        self.trace = self.root / 'mount-log'
        self.src = {k: self.audio / Path(path).name for k, path in camera.TARGETS.items()}
        self.dst = {k: self.audio / f'.soundlab-kind{k}-original.bin' for k in (2, 3)}
        for path in self.src.values():
            path.write_bytes(NATIVE)
        self.injection = ''
        self.device = Mock()
        self.device.command.side_effect = self.command
        self.device.read_file.side_effect = lambda path, limit: (self.root / path.lstrip('/')).read_bytes()

    def command(self, command):
        if command == 'cat /proc/mounts':
            return self.mounts.read_text()
        # All operations are confined to the disposable tree. Simulate mount
        # and sync; use real hash, publication, cleanup and trap exit codes.
        command = (command.replace('/bin/busybox sha256sum', 'test_hash')
                   .replace('/bin/busybox ', '')
                   .replace('/system/av-cam.bin', './system/av-cam.bin')
                   .replace('/proc/mounts', './mounts')
                   .replace('/usr/share', './usr/share')
                   .replace('for parent in /usr ', 'for parent in ./usr '))
        prefix = r'''
sync() { :; }
mount() {
  echo "$2" >> mount-log
  case "$2" in
    remount,rw) mode=rw ;;
    remount,ro) mode=ro ;;
    *) return 97 ;;
  esac
  printf '/dev/nflasha15 /usr ext2 %s,relatime 0 0\n' "$mode" > mounts
}
test_hash() {
  sum=$(command sha256sum -b "$1") || return 1
  printf '%s  %s\n' "${sum%% *}" "$1"
}
'''
        shell = prefix + self.injection + '\n' + command
        result = subprocess.run([str(BASH), '--noprofile', '--norc', '-s'], cwd=self.root,
                                input=shell, text=True, timeout=20, capture_output=True)
        if result.returncode:
            raise camera.CameraError(f'shell {result.returncode}: {result.stderr}')
        return result.stdout

    def backup(self):
        with patch.object(camera, 'NATIVE_SHA', camera.sha(NATIVE)), \
             patch.object(camera, 'ORIGINAL_FW', camera.sha(STOCK)):
            ensure_native_backups(self.device)

    def test_create_independent_copies_then_recheck_without_remount(self):
        self.backup()
        self.backup()
        self.assertEqual(self.trace.read_text().splitlines(), ['remount,rw', 'remount,ro'])
        self.assertEqual(self.mounts.read_text(), RO)
        for kind in self.dst:
            self.assertEqual(self.dst[kind].read_bytes(), NATIVE)
            self.assertFalse(self.dst[kind].samefile(self.src[kind]))
        self.assertFalse(list(self.audio.glob('.zve10tool-*')))

    def test_wrong_program_or_source_refused_before_mount(self):
        for path in [self.firmware, *self.src.values()]:
            original = path.read_bytes()
            path.write_bytes(b'X' * len(original))
            with self.subTest(path=path), self.assertRaises(camera.CameraError):
                self.backup()
            path.write_bytes(original)
            self.assertFalse(self.trace.exists())
            self.assertFalse(any(path.exists() for path in self.dst.values()))

    def test_unknown_existing_second_backup_blocks_first_copy(self):
        self.dst[3].write_bytes(b'unknown')
        with self.assertRaises(camera.CameraError):
            self.backup()
        self.assertFalse(self.trace.exists())
        self.assertFalse(self.dst[2].exists())
        self.assertEqual(self.dst[3].read_bytes(), b'unknown')

    def test_dangling_link_refused_before_mount(self):
        # Simulate a dangling link even on Windows without symlink privileges.
        self.injection = r'''
test() {
  if [ "$1 $2" = "! -L" ] && [ "$3" = "$dst3" ]; then return 1; fi
  builtin test "$@"
}
'''
        with self.assertRaisesRegex(camera.CameraError, 'shell 65'):
            self.backup()
        self.assertFalse(self.trace.exists())

    def test_racing_creation_never_overwrites_and_cleans_stage(self):
        self.injection = 'link() { printf external > "$2"; command link "$@"; }'
        with self.assertRaisesRegex(camera.CameraError, 'shell 68'):
            self.backup()
        self.assertEqual(self.dst[2].read_bytes(), b'external')
        self.assertFalse(self.dst[3].exists())
        self.assertEqual(self.mounts.read_text(), RO)
        self.assertFalse(list(self.audio.glob('.zve10tool-*')))

    def test_failed_second_copy_can_resume_without_replacing_first(self):
        self.injection = 'link() { test "$2" != "$dst3" && command link "$@"; }'
        with self.assertRaisesRegex(camera.CameraError, 'shell 69'):
            self.backup()
        self.assertEqual(self.dst[2].read_bytes(), NATIVE)
        self.assertFalse(self.dst[3].exists())
        self.assertEqual(self.mounts.read_text(), RO)
        self.assertFalse(list(self.audio.glob('.zve10tool-*')))
        self.injection = 'link() { test "$2" != "$dst2" && command link "$@"; }'
        self.backup()
        self.assertEqual(self.dst[3].read_bytes(), NATIVE)


if __name__ == '__main__':
    unittest.main()
