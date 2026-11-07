"""Offline fault injection: no USB, GUI, actual camera settings or device calls."""
from collections import namedtuple
import contextlib
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import camera_backend as backend

Property = namedtuple('Property', 'attr data resetData')
OLD = bytes(64)
NEW = (b'\0' + bytes([7])*31)*2
EXTERNAL = (b'\0' + bytes([3])*31)*2
EXTRA_UNIT = 0x120001


def encode_properties(props):
    return json.dumps({str(k): [v.attr, v.data.hex(), None if v.resetData is None else v.resetData.hex()]
                       for k, v in props.items()}, sort_keys=True).encode()


def decode_properties(blob):
    return {int(k): Property(v[0], bytes.fromhex(v[1]), None if v[2] is None else bytes.fromhex(v[2]))
            for k, v in json.loads(blob).items()}


class FakeIO:
    """Stateful protocol boundary fake; shell transactions are modeled explicitly.

    This checks backend orchestration and failure policy, not shell interpreter
    semantics or hardware behavior. It never imports or calls UsbTransport.
    """
    def __init__(self, *, firmware=backend.FIRMWARE, fault=None, mode='ro', level=5):
        self.firmware = firmware
        self.fault = fault
        self.fault_fired = False
        self.mode = mode
        self.image_mode = '2'
        self.drops = 0
        self.calls = []
        self.temps = {}
        self.files = {path: OLD for path in backend.TARGETS.values()}
        self.properties = {u: Property(8, bytes([level]), None) for u in backend.UNITS}
        self.properties[0x2b0093] = Property(8, b'\0', None)
        self.properties[EXTRA_UNIT] = Property(4, b'keep', b'reset')
        self.transactions = 0
        self.volume_saves = 0

    def _hit(self, name):
        if self.fault == name and not self.fault_fired:
            self.fault_fired = True
            return True
        return False

    def sha(self, path):
        self.calls.append(('sha', path))
        if path == '/system/av-cam.bin':
            return self.firmware
        if path.endswith('Dslr_Emnt_FocusLock.bin'):
            return '0'*64 if self.fault == 'wrong_focus' else backend.FOCUS_SHA
        data = encode_properties(self.properties) if path == '/setting/Backup.bin' else self.files[path]
        return hashlib.sha256(data).hexdigest()

    def read_file(self, path, limit=2*1024*1024):
        self.calls.append(('read', path))
        if path == '/setting/Backup.bin':
            props = dict(self.properties)
            if self.volume_saves and self._hit('settings_attribute_changed'):
                p = props[EXTRA_UNIT]
                props[EXTRA_UNIT] = p._replace(attr=p.attr+1)
            return encode_properties(props)
        if self.transactions and path == backend.TARGETS[2] and self._hit('final_audio_read_mismatch'):
            return OLD if self.files[path] != OLD else NEW
        return self.files[path]

    def get_volumes(self):
        self.calls.append(('get_volumes',))
        return [self.properties[u].data[0] for u in backend.UNITS]

    def save_volumes(self, levels):
        self.calls.append(('save_volumes', list(levels)))
        self.volume_saves += 1
        if self._hit('volume_partial_write'):
            unit = backend.UNITS[0]
            self.properties[unit] = self.properties[unit]._replace(data=bytes([levels[0]]))
            raise backend.CameraError('injected lost volume reply after first write')
        for unit, value in zip(backend.UNITS, levels):
            self.properties[unit] = self.properties[unit]._replace(data=bytes([value]))

    def put_temp(self, path, data):
        self.calls.append(('put_temp', path))
        if self._hit('temp_upload_failed'):
            raise backend.CameraError('injected upload interruption')
        self.temps[path] = bytes(data)

    def marked(self, command):
        self.calls.append(('marked', command))
        return {'cat /sys/power/image_dev': '*wbi4',
                'cat /sys/power/image_mode': self.image_mode,
                'cat /proc/ssboot/state': 'idle'}[command]

    def command(self, command):
        self.calls.append(('command', command))
        if command == 'cat /proc/mounts':
            return f'/dev/nflasha15 /usr ext2 {self.mode},relatime 0 0\nnone /tmp_network tmpfs rw 0 0\n'
        if 'zt_started=0' in command:
            self.transactions += 1
            self.mode = 'rw'
            for kind, path in backend.TARGETS.items():
                ram = re.search(r'/tmp_network/zve10tool-[a-f0-9]{32}-new'+str(kind), command)[0]
                self.files[path] = self.temps[ram]
                if kind == 2 and self._hit('resource_partial_commit'):
                    raise backend.CameraError('injected disconnect after first rename')
                if kind == 2 and self._hit('resource_external_change'):
                    self.files[path] = EXTERNAL
                    raise backend.CameraError('injected unrelated external bytes after first rename')
            if self.fault == 'readonly_restore_failed':
                raise backend.CameraError('injected read-only restoration failure')
            self.mode = 'ro'
            if self._hit('resource_commit_marker_missing'):
                return '\ntransaction finished without confirmation\n'
            return '\nZVETOOL_COMMIT_OK\n'
        if command == backend.FRESHBOOT:
            self.image_mode = '0'
            if self._hit('snapshot_command_failed'):
                raise backend.CameraError('injected snapshot I/O error')
            if self.fault != 'snapshot_marker_missing':
                self.drops += 1
            return ''
        if command == 'dmesg':
            return ''.join(f'[{n+1}.000000] dropped wbi\n' for n in range(self.drops))
        if 'mount -o remount,ro /usr' in command:
            if self.fault == 'readonly_restore_failed':
                raise backend.CameraError('injected persistent read-only failure')
            self.mode = 'ro'
            return ''
        if command.startswith('rm -f '):
            for path in command[6:].split():
                self.temps.pop(path, None)
            return ''
        raise AssertionError('Unmodeled command: ' + command)


class FakeTransport:
    def __init__(self, device, exit_failure=False):
        self.device = device
        self.sessions = 0
        self.exit_failure = exit_failure

    @contextlib.contextmanager
    def session(self, log):
        self.sessions += 1
        try:
            yield self.device
        finally:
            if self.exit_failure:
                raise backend.CameraError('injected service-exit failure')


class BackendFaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        # No full personal Backup.bin fixture or OS-wide camera lock is used.
        self.parse_patch = patch.object(backend, 'parse_settings', decode_properties)
        self.lock_patch = patch.object(backend, 'exclusive', contextlib.nullcontext)
        self.parse_patch.start(); self.lock_patch.start()
        self.addCleanup(self.parse_patch.stop); self.addCleanup(self.lock_patch.stop)
        self.addCleanup(self.temp.cleanup)

    def make_service(self, **kw):
        device = FakeIO(**kw)
        transport = FakeTransport(device)
        return backend.CameraService(self.folder, transport=transport), device, transport

    def prepared(self, data=NEW):
        return SimpleNamespace(data=data, sha256=hashlib.sha256(data).hexdigest(), title='fake test sound')

    def manifest(self):
        files = list((self.folder/'backups').glob('*/manifest.json'))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding='utf-8'))

    def assert_no_mutation_calls(self, device):
        self.assertFalse(any(c[0] in ('put_temp', 'save_volumes') for c in device.calls))
        self.assertEqual(device.transactions, 0)
        self.assertEqual(device.drops, 0)

    def assert_failed_report(self):
        report = self.manifest()
        self.assertEqual(report['status'], 'failed_review_report')
        self.assertFalse(report['restart_verified'])
        return report

    def test_unknown_and_unpatched_firmware_never_upload_or_write_volume(self):
        for firmware in ('bad'*21+'x', backend.ORIGINAL_FW):
            with self.subTest(firmware=firmware):
                service, device, _ = self.make_service(firmware=firmware)
                with self.assertRaises(backend.CameraError):
                    service.apply_audio(self.prepared(), 7)
                self.assert_no_mutation_calls(device)

    def test_invalid_volume_refused_before_device_session(self):
        service, device, transport = self.make_service()
        for level in (-1, 8, True, 1.5, '7', None):
            with self.subTest(level=level), self.assertRaises(backend.CameraError):
                service.set_volume(level)
        self.assertEqual(transport.sessions, 0)
        self.assert_no_mutation_calls(device)

    def test_prepared_hash_or_audio_layout_rejected_before_device_session(self):
        service, _, transport = self.make_service()
        bad = self.prepared(); bad.sha256 = '0'*64
        for prepared in (bad, self.prepared(b'x'), self.prepared(bytes([0x28])+bytes(63))):
            with self.assertRaises(backend.CameraError):
                service.apply_audio(prepared, 7)
        self.assertEqual(transport.sessions, 0)

    def test_wrong_focus_refuses_all_writes(self):
        service, device, _ = self.make_service(fault='wrong_focus')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assert_no_mutation_calls(device)

    def test_success_saves_only_two_audio_files_and_two_volumes_then_requires_restart(self):
        service, device, _ = self.make_service()
        extra = device.properties[EXTRA_UNIT]
        result = service.apply_audio(self.prepared(), 7)
        self.assertTrue(result['requires_restart'])
        self.assertEqual(device.files, {p: NEW for p in backend.TARGETS.values()})
        self.assertEqual(device.get_volumes(), [7, 7])
        self.assertEqual(device.properties[EXTRA_UNIT], extra)
        self.assertEqual(device.mode, 'ro'); self.assertEqual(device.image_mode, '0')
        self.assertEqual(device.drops, 1); self.assertFalse(device.temps)
        self.assertEqual(self.manifest()['status'], 'saved_verified_restart_required')

    def test_volume_only_does_not_upload_or_replace_audio(self):
        service, device, _ = self.make_service()
        service.set_volume(0)
        self.assertEqual(device.get_volumes(), [0, 0])
        self.assertEqual(device.transactions, 0)
        self.assertFalse(any(c[0] == 'put_temp' for c in device.calls))
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})

    def test_pending_mode_zero_can_be_refreshed(self):
        service, device, _ = self.make_service()
        device.image_mode = '0'
        result = service.set_volume(5)
        self.assertTrue(result['requires_restart'])
        self.assertEqual(device.drops, 1)
        self.assertEqual(device.volume_saves, 0)

    def test_restore_native_reads_camera_backups_without_packaged_audio_assets(self):
        service, device, _ = self.make_service()
        synthetic_native = bytes(1216)  # Synthetic test-only bytes, not a Sony resource.
        original_paths = [backend.DIRECTORY+f'.soundlab-kind{k}-original.bin' for k in (2, 3)]
        for path in original_paths:
            device.files[path] = synthetic_native
        with patch.object(backend, 'NATIVE_SHA', backend.sha(synthetic_native)):
            result = service.restore_native(7)
        self.assertTrue(result['requires_restart'])
        for path in backend.TARGETS.values():
            self.assertEqual(device.files[path], synthetic_native)
        self.assertTrue(all(('read', path) in device.calls for path in original_paths))

    def test_restore_native_rejects_missing_or_wrong_camera_backup_before_writes(self):
        for payload in (None, bytes(64), bytes(1216)):
            with self.subTest(payload_length=None if payload is None else len(payload)):
                service, device, _ = self.make_service()
                if payload is not None:
                    for kind in (2, 3):
                        device.files[backend.DIRECTORY+f'.soundlab-kind{kind}-original.bin'] = payload
                with self.assertRaises(backend.CameraError):
                    service.restore_native(7)
                self.assert_no_mutation_calls(device)

    def test_unknown_external_resource_bytes_are_not_overwritten_during_rollback(self):
        service, device, _ = self.make_service(fault='resource_external_change')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.files[backend.TARGETS[2]], EXTERNAL)
        self.assertEqual(device.transactions, 1)
        self.assertEqual(sum(c[0] == 'put_temp' for c in device.calls), 4)
        self.assertEqual(device.get_volumes(), [5, 5])
        self.assertEqual(device.mode, 'ro')
        self.assertTrue(any('audio:' in error for error in self.assert_failed_report()['rollback_errors']))

    def test_upload_failure_leaves_audio_settings_and_readonly_unchanged(self):
        service, device, _ = self.make_service(fault='temp_upload_failed')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(device.get_volumes(), [5, 5]); self.assertEqual(device.mode, 'ro')
        self.assertEqual(device.transactions, 0); self.assertEqual(device.drops, 0)
        self.assert_failed_report()

    def test_partial_resource_commit_rolls_back_both_files_and_restores_readonly(self):
        service, device, _ = self.make_service(fault='resource_partial_commit')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertGreaterEqual(device.transactions, 2)
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(device.mode, 'ro'); self.assertFalse(device.temps)
        self.assertEqual(self.assert_failed_report()['rollback_errors'], [])

    def test_missing_resource_commit_marker_causes_rollback(self):
        service, device, _ = self.make_service(fault='resource_commit_marker_missing')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(self.assert_failed_report()['rollback_errors'], [])

    def test_partial_volume_write_restores_both_volumes_and_audio(self):
        service, device, _ = self.make_service(fault='volume_partial_write')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.get_volumes(), [5, 5])
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(device.mode, 'ro'); self.assertEqual(device.drops, 0)
        self.assertEqual(self.assert_failed_report()['rollback_errors'], [])

    def test_changed_unrelated_property_is_detected_and_attempted_changes_rolled_back(self):
        service, device, _ = self.make_service(fault='settings_attribute_changed')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.get_volumes(), [5, 5])
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(self.assert_failed_report()['rollback_errors'], [])

    def test_final_audio_read_mismatch_causes_audio_and_volume_rollback(self):
        service, device, _ = self.make_service(fault='final_audio_read_mismatch')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assertEqual(device.get_volumes(), [5, 5])
        self.assertEqual(device.files, {p: OLD for p in backend.TARGETS.values()})
        self.assertEqual(self.assert_failed_report()['rollback_errors'], [])

    def test_readonly_failure_is_reported_and_never_success(self):
        service, device, _ = self.make_service(fault='readonly_restore_failed')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        report = self.assert_failed_report()
        self.assertTrue(any(e['event'] == 'cleanup_failed' for e in report['events']))
        self.assertTrue(report['rollback_errors'])
        self.assertEqual(device.drops, 0)

    def test_missing_snapshot_marker_does_not_claim_success_or_start_unsafe_rollback(self):
        service, device, _ = self.make_service(fault='snapshot_marker_missing')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        report = self.assert_failed_report()
        self.assertNotIn('rollback_errors', report)
        self.assertEqual(device.transactions, 1)
        self.assertEqual(device.files, {p: NEW for p in backend.TARGETS.values()})
        self.assertEqual(device.mode, 'ro')

    def test_snapshot_io_error_is_failure_even_with_audio_and_settings_saved(self):
        service, device, _ = self.make_service(fault='snapshot_command_failed')
        with self.assertRaises(backend.CameraError):
            service.apply_audio(self.prepared(), 7)
        self.assert_failed_report()
        self.assertEqual(device.get_volumes(), [7, 7])
        self.assertEqual(device.transactions, 1)

    def test_service_exit_error_does_not_return_success(self):
        service, device, transport = self.make_service()
        transport.exit_failure = True
        with self.assertRaises(backend.CameraError):
            service.set_volume(7)
        self.assert_failed_report()
        self.assertEqual(device.mode, 'ro')

    def test_read_state_finishes_an_existing_writable_mount_without_resource_writes(self):
        service, device, _ = self.make_service(mode='rw')
        result = service.inspect()
        self.assertTrue(result['trigger_ready']); self.assertEqual(device.mode, 'ro')
        self.assert_no_mutation_calls(device)

    def test_compare_settings_rejects_ids_attributes_reset_and_unrelated_data(self):
        _, device, _ = self.make_service()
        before = dict(device.properties)
        for mutate in (
            lambda p: p.pop(EXTRA_UNIT),
            lambda p: p.__setitem__(EXTRA_UNIT, p[EXTRA_UNIT]._replace(attr=9)),
            lambda p: p.__setitem__(EXTRA_UNIT, p[EXTRA_UNIT]._replace(resetData=b'bad')),
            lambda p: p.__setitem__(EXTRA_UNIT, p[EXTRA_UNIT]._replace(data=b'bad')),
        ):
            after = dict(before); mutate(after)
            with self.assertRaises(backend.CameraError):
                backend.compare_settings(before, after, [5, 5])


if __name__ == '__main__':
    unittest.main()
