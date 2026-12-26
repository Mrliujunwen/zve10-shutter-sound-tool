"""Exercise the trigger CLI orchestration with a synthetic camera and program."""
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from test_backend import FakeIO, FakeTransport, Property, decode_properties
import camera_backend as cam
import shutter_trigger as cli
import trigger_patch as selector

PROGRAM = '/system/av-cam.bin'
BACKUP = '/log/.soundlab-avcam-original.bin'
STOCK = b'prefix' + selector.STOCK_BYTES + b'suffix'
PATCHED = b'prefix' + selector.PATCHED_BYTES + b'suffix'
NATIVE = bytes(1216)


class TriggerIO(FakeIO):
    def __init__(self, installed=False):
        program = PATCHED if installed else STOCK
        super().__init__(firmware=cam.sha(program), level=0)
        self.files.update({p: NATIVE for p in cam.TARGETS.values()})
        self.files[PROGRAM] = program
        self.properties[0x2b0022] = Property(8, b'\x05', None)
        self.mounts = ('/dev/nflasha3 /system vfat rw,sync 0 0\n'
                       '/dev/nflasha11 /log vfat rw,dirsync 0 0\n')
        self.writes = []
        if installed:
            self.files[BACKUP] = STOCK

    def command(self, command):
        if command == 'cat /proc/mounts':
            return self.mounts + super().command(command)
        return super().command(command)

    def marked(self, command):
        if command == 'cat /proc/mounts':
            return self.command(command)
        return super().marked(command)


def backup(device, operation):
    device.writes.append('program_backup')
    if operation == 'install':
        device.files.setdefault(BACKUP, STOCK)
    if device.files.get(BACKUP) != STOCK:
        raise cam.CameraError('Invalid program backup')


def native(device):
    device.writes.append('native_backup')
    for kind in cam.TARGETS:
        device.files[cam.DIRECTORY + f'.soundlab-kind{kind}-original.bin'] = NATIVE


def apply(device, operation):
    if device.files.get(BACKUP) != STOCK:
        raise AssertionError('Program write before backup')
    if operation == 'install' and 'native_backup' not in device.writes:
        raise AssertionError('Program write before sound backup')
    device.writes.append(operation)
    device.files[PROGRAM] = selector.transform(device.files[PROGRAM], operation)
    device.firmware = cam.sha(device.files[PROGRAM])


class TriggerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        hashes = dict(ORIGINAL_FW=cam.sha(STOCK), FIRMWARE=cam.sha(PATCHED))
        stack.enter_context(patch.multiple(selector, **hashes, OFFSET=6, SIZE=len(STOCK)))
        stack.enter_context(patch.multiple(cam, **hashes, NATIVE_SHA=cam.sha(NATIVE),
                                           parse_settings=decode_properties, exclusive=nullcontext))
        stack.enter_context(patch.object(cli, 'ensure_program_backup', side_effect=backup))
        stack.enter_context(patch.object(cli, 'ensure_native_backups', side_effect=native))
        self.apply = stack.enter_context(patch.object(cli, 'apply_selector', side_effect=apply))

    def run_action(self, device, operation='install', **options):
        transport = FakeTransport(device, exit_failure=options.pop('exit_failure', False))
        service = cam.CameraService(self.directory, transport=transport)
        return cli.run(service, operation, **options)

    def no_writes(self, device):
        self.assertEqual(device.writes, [])
        self.assertEqual((device.volume_saves, device.transactions, device.drops), (0, 0, 0))
        self.assertFalse(device.temps)

    def test_default_checks_both_directions_without_camera_writes(self):
        for operation in ('install', 'restore'):
            device = TriggerIO(installed=operation == 'restore')
            result = self.run_action(device, operation)
            self.assertEqual(result['status'], 'check_passed')
            self.assertFalse(result['program_write_attempted'])
            path = Path(result['report_dir']) / 'av-cam-before.bin'
            self.assertEqual(path.read_bytes(), device.files[PROGRAM])
            self.no_writes(device)

    def test_invalid_arguments_refused_before_connecting(self):
        transport = FakeTransport(TriggerIO())
        service = cam.CameraService(self.directory, transport=transport)
        for operation, commit in [('unknown', True), ('install', 1), ('restore', 'false')]:
            with self.subTest(operation=operation, commit=commit), self.assertRaises(ValueError):
                cli.run(service, operation, commit=commit)
        self.assertEqual(transport.sessions, 0)

    def test_local_backup_failure_stops_before_device_backups(self):
        device = TriggerIO()
        with patch.object(cli.os, 'fsync', side_effect=OSError('Disk failure')):
            with self.assertRaises(cam.CameraError):
                self.run_action(device, commit=True)
        self.no_writes(device)

    def test_dry_run_rejects_writable_mount_without_remount(self):
        device = TriggerIO()
        device.mode = 'rw'
        with self.assertRaises(cam.CameraError):
            self.run_action(device)
        self.assertEqual(device.mode, 'rw')
        self.no_writes(device)

    def test_install_and_restore_confirmed_only_after_snapshot_refresh(self):
        device = TriggerIO()
        for i, (operation, expected) in enumerate([('install', PATCHED), ('restore', STOCK)], 1):
            device.image_mode = '2'
            result = self.run_action(device, operation, commit=True)
            self.assertEqual(result['status'], 'saved_verified_restart_required')
            self.assertEqual(device.files[PROGRAM], expected)
            self.assertEqual(device.files[BACKUP], STOCK)
            self.assertEqual((device.image_mode, device.drops), ('0', i))
            self.assertEqual(device.volume_saves, 0)
            self.assertEqual(device.transactions, 0)

    def test_preconditions_fail_before_any_backup_or_mutation(self):
        for fault in ('wrong_model', 'wrong_direction', 'nonzero_volume', 'unexpected_mount',
                      'changed_sound', 'startup_pending', 'bad_program', 'wrong_focus'):
            with self.subTest(fault=fault):
                device = TriggerIO(installed=fault == 'wrong_direction')
                if fault == 'wrong_model':
                    device.firmware = '0' * 64
                elif fault == 'nonzero_volume':
                    device.properties[cam.UNITS[0]] = Property(8, b'\x05', None)
                elif fault == 'unexpected_mount':
                    device.mounts = device.mounts.replace('nflasha11', 'wrong')
                elif fault == 'changed_sound':
                    device.files[cam.TARGETS[3]] = bytes(64)
                elif fault == 'startup_pending':
                    device.image_mode = '0'
                elif fault == 'bad_program':
                    device.files[PROGRAM] = STOCK[:-1] + b'!'
                elif fault == 'wrong_focus':
                    device.fault = fault
                with self.assertRaises(cam.CameraError):
                    self.run_action(device, commit=True)
                self.no_writes(device)

    def test_uninstall_requires_verified_original(self):
        device = TriggerIO(installed=True)
        device.files[BACKUP] = b'unknown'
        with self.assertRaises(cam.CameraError):
            self.run_action(device, 'restore', commit=True)
        self.apply.assert_not_called()
        self.assertEqual(device.files[PROGRAM], PATCHED)
        self.assertEqual(device.drops, 0)

    def test_postimage_mismatch_prevents_snapshot_refresh(self):
        device = TriggerIO()
        self.apply.side_effect = lambda device, op: None
        with self.assertRaises(cam.CameraError):
            self.run_action(device, commit=True)
        self.apply.assert_called_once()
        self.assertEqual(device.drops, 0)

    def test_lost_reply_after_write_does_not_repeat_write(self):
        def lose_reply(device, operation):
            apply(device, operation)
            raise cam.CameraError('Lost command response')
        self.apply.side_effect = lose_reply
        device = TriggerIO()
        with self.assertRaises(cam.CameraError):
            self.run_action(device, commit=True)
        self.apply.assert_called_once()
        self.assertEqual(device.files[PROGRAM], PATCHED)
        self.assertEqual(device.files[BACKUP], STOCK)
        self.assertEqual(device.drops, 0)

    def test_backup_creation_failure_prevents_program_change(self):
        for method in ('ensure_program_backup', 'ensure_native_backups'):
            with self.subTest(method=method):
                device = TriggerIO()
                with patch.object(cli, method, side_effect=cam.CameraError('Backup failed')):
                    with self.assertRaises(cam.CameraError):
                        self.run_action(device, commit=True)
                self.apply.assert_not_called()
                self.assertEqual(device.files[PROGRAM], STOCK)
                self.assertEqual(device.drops, 0)

    def test_missing_snapshot_marker_or_session_exit_failure_is_never_success(self):
        for fault in ('snapshot_marker_missing', 'exit_failure'):
            with self.subTest(fault=fault):
                device = TriggerIO()
                device.fault = fault
                with self.assertRaises(cam.CameraError):
                    self.run_action(device, commit=True, exit_failure=fault == 'exit_failure')
                self.assertEqual(device.files[PROGRAM], PATCHED)
                for file in (self.directory / 'backups').glob('*/manifest.json'):
                    report = json.loads(file.read_text(encoding='utf-8'))
                    self.assertNotEqual(report['status'], 'saved_verified_restart_required')


if __name__ == '__main__':
    unittest.main()
