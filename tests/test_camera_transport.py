"""Camera workflow checks with fake services; no USB device is enumerated."""
import base64
from collections import deque
import hashlib
import itertools
from pathlib import Path
import re
import subprocess
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_transport as transport


class FakeService:
    def __init__(self, command=None):
        self.calls = []
        self.enabled = False
        self.replies = deque()
        self.command = command or (lambda script: (b"output\n", 0))
        self.volumes = {0x2B0038: b"\x02", 0x2B002A: b"\x03"}
        self.read_override = None

    def read_hasp(self):
        self.calls.append(("read_hasp",))
        return b"fake"

    def set_terminal(self, enabled):
        self.calls.append(("set_terminal", enabled))
        self.enabled = enabled

    def read_terminal(self):
        return self.replies.popleft() if self.replies else b""

    def write_terminal(self, data):
        if not self.enabled:
            raise AssertionError("Terminal was not enabled")
        script = data.decode("ascii")
        self.calls.append(("write_terminal",))
        match = re.search(r"'(ZVETOOL_[0-9a-f]{2})' '([0-9a-f]{30})'", script)
        if not match:
            raise AssertionError("Missing command completion marker")
        output, code = self.command(script)
        framed = output + b"\n" + "".join(match.groups()).encode() + b":" + str(code).encode() + b"\n"
        self.replies.extend(framed[i:i + 64] for i in range(0, len(framed), 64))

    def write_file(self, path, data):
        if self.enabled:
            raise AssertionError("File control requires terminal off")
        self.calls.append(("write_file", path, data))

    def read_backup(self, unit):
        if self.enabled:
            raise AssertionError("Backup control requires terminal off")
        self.calls.append(("read_backup", unit))
        return self.read_override(unit) if self.read_override else self.volumes[unit]

    def write_backup(self, unit, value):
        if self.enabled:
            raise AssertionError("Backup control requires terminal off")
        self.calls.append(("write_backup", unit, value))
        self.volumes[unit] = value

    def save_backup(self, subsystem):
        self.calls.append(("save_backup", subsystem))

    def auth_start(self):
        self.calls.append(("auth_start",))

    def authenticate(self):
        self.calls.append(("authenticate",))

    def auth_stop(self):
        self.calls.append(("auth_stop",))


class FileResponses:
    def __init__(self, data):
        self.data = data
        self.commands = []
        self.hash_calls = 0
        self.after_hash = None
        self.chunk_transform = lambda data: data

    def __call__(self, command):
        self.commands.append(command)
        if command.startswith('/bin/busybox stat -c %s '):
            return str(len(self.data))
        if command.startswith('/bin/busybox sha256sum '):
            self.hash_calls += 1
            digest = self.after_hash if self.hash_calls > 1 and self.after_hash else hashlib.sha256(self.data).hexdigest()
            return digest + '  ' + command.split(' ', 2)[2]
        match = re.fullmatch(r'/bin/busybox dd if=/tmp_network/sample bs=(\d+) skip=(\d+) count=1 status=none \| /bin/busybox base64', command)
        if not match:
            raise AssertionError('Unexpected bounded file command')
        size, index = map(int, match.groups())
        chunk = self.chunk_transform(self.data[index * size:(index + 1) * size])
        return base64.encodebytes(chunk).decode()


class CameraIOTests(unittest.TestCase):
    def make_io(self, service=None):
        service = service or FakeService()
        return transport.CameraIO(service, lambda message: None), service

    def clock(self):
        return patch.object(transport.time, 'monotonic', side_effect=itertools.count(0, .001).__next__)

    def test_setup_terminal_switch_and_split_completion_marker(self):
        io, service = self.make_io(FakeService(lambda script: (b'x' * 203, 0)))
        with self.clock():
            output = io.command("printf 'test'")
        self.assertIn('x' * 203, output)
        self.assertEqual(service.calls[:3], [('read_hasp',), ('set_terminal', False), ('set_terminal', True)])
        io.terminal_off()
        self.assertFalse(io.terminal)
        self.assertFalse(service.enabled)

    def test_nonzero_shell_result_is_an_error(self):
        io, _ = self.make_io(FakeService(lambda script: (b'failed\n', 71)))
        with self.clock(), self.assertRaisesRegex(transport.CameraError, '71'):
            io.command('false')

    @unittest.skipUnless(Path('C:/Program Files/Git/bin/bash.exe').is_file(), 'Git Bash is needed for exit-status verification')
    def test_marked_keeps_real_shell_failure_after_its_end_marker(self):
        def execute(script):
            # Only the fixed printf/false test commands execute, in a local shell.
            process = subprocess.run(['C:/Program Files/Git/bin/bash.exe', '--noprofile', '--norc', '-s'],
                input=script, text=True, capture_output=True, timeout=5)
            # The complete generated script itself supplies the actual marker.
            return process.stdout.encode()
        service = FakeService()
        def raw_write(data):
            service.replies.append(execute(data.decode('ascii')))
        service.write_terminal = raw_write
        io, _ = self.make_io(service)
        with self.clock():
            self.assertEqual(io.marked("printf 'hello\\n'"), 'hello')
            with self.assertRaisesRegex(transport.CameraError, '1'):
                io.marked("printf 'hello\\n'; false")

    def test_bounded_file_read_checks_both_hashes_and_chunk_boundaries(self):
        io, _ = self.make_io()
        data = bytes(range(256)) * 200
        responses = FileResponses(data)
        io.marked = responses
        self.assertEqual(io.read_file('/tmp_network/sample'), data)
        self.assertEqual(responses.hash_calls, 2)
        self.assertEqual(sum(' dd ' in command for command in responses.commands), 2)

    def test_file_read_rejects_truncated_or_same_length_corruption(self):
        for transform in (lambda data: data[:-1], lambda data: bytes([data[0] ^ 1]) + data[1:]):
            io, _ = self.make_io()
            responses = FileResponses(b'correct bytes')
            responses.chunk_transform = transform
            io.marked = responses
            with self.assertRaises(transport.CameraError):
                io.read_file('/tmp_network/sample')

    def test_file_read_rejects_changed_final_hash_and_oversize_before_data(self):
        io, _ = self.make_io()
        responses = FileResponses(b'correct bytes')
        responses.after_hash = '0' * 64
        io.marked = responses
        with self.assertRaises(transport.CameraError):
            io.read_file('/tmp_network/sample')
        responses = FileResponses(b'12345')
        io.marked = responses
        with self.assertRaises(transport.CameraError):
            io.read_file('/tmp_network/sample', limit=4)
        self.assertEqual(len(responses.commands), 1)

    def test_temporary_upload_disables_terminal_before_file_control(self):
        io, service = self.make_io()
        io.terminal = service.enabled = True
        io.command = Mock(return_value='')
        io.read_file = Mock(return_value=b'audio')
        path = '/tmp_network/zve10tool-' + 'a' * 32 + '-new2'
        io.put_temp(path, b'audio')
        self.assertEqual(service.calls[-2:], [('set_terminal', False), ('write_file', path, b'audio')])
        io.command.assert_called_once_with('test ! -e ' + path)
        io.read_file.assert_called_once_with(path, 24832)

    def test_upload_rejects_other_paths_and_unbounded_content_before_io(self):
        io, service = self.make_io()
        service.calls.clear()
        io.command = Mock(side_effect=AssertionError('Should not execute'))
        for path, data in (('/system/av-cam.bin', b'x'),
                           ('/tmp_network/zve10tool-' + 'a' * 32 + '-new2', b''),
                           ('/tmp_network/zve10tool-' + 'a' * 32 + '-new2', bytes(24833))):
            with self.assertRaises(ValueError):
                io.put_temp(path, data)
        self.assertFalse(service.calls)

    def test_save_volume_only_writes_two_whitelisted_units_and_subsystem(self):
        io, service = self.make_io()
        io.terminal = service.enabled = True
        service.calls.clear()
        io.save_volumes([7, 4])
        self.assertEqual(service.calls[0], ('set_terminal', False))
        self.assertEqual([event for event in service.calls if event[0] == 'write_backup'],
                         [('write_backup', 0x2B0038, b'\x07'), ('write_backup', 0x2B002A, b'\x04')])
        self.assertEqual([event for event in service.calls if event[0] == 'save_backup'], [('save_backup', 0x2B)])
        self.assertEqual(io.get_volumes(), [7, 4])

    def test_invalid_volume_values_never_reach_service(self):
        io, service = self.make_io()
        service.calls.clear()
        for levels in ([True, 2], [-1, 2], [8, 2], [1], [1, 2, 3], [1.0, 2]):
            with self.assertRaises(ValueError):
                io.save_volumes(levels)
        self.assertFalse(service.calls)

    def test_volume_readback_failure_prevents_save(self):
        io, service = self.make_io()
        service.calls.clear()
        service.read_override = lambda unit: b'\x00'
        with self.assertRaises(transport.CameraError):
            io.save_volumes([7, 7])
        self.assertNotIn(('save_backup', 0x2B), service.calls)
        self.assertEqual(sum(call[0] == 'write_backup' for call in service.calls), 1)

    def test_double_volume_read_rejects_unstable_value(self):
        io, service = self.make_io()
        answers = iter((b'\x01', b'\x02'))
        service.read_override = lambda unit: next(answers)
        with self.assertRaises(transport.CameraError):
            io.get_volumes()


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.libusb = ModuleType('libusb_package')
        self.libusb.find = Mock()
        self.usb = ModuleType('usb')
        self.usb.__path__ = []
        self.usb.util = ModuleType('usb.util')
        self.usb.util.dispose_resources = Mock()
        self.msc = ModuleType('msc_transport')
        self.msc.verify_camera = Mock(return_value='ZV-E10')
        self.modules = patch.dict(sys.modules, {'libusb_package': self.libusb, 'usb': self.usb,
            'usb.util': self.usb.util, 'msc_transport': self.msc})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        prepare_patch = patch.object(transport, 'prepare')
        self.prepare = prepare_patch.start()
        self.addCleanup(prepare_patch.stop)

    def test_unknown_absent_multiple_or_inaccessible_device_never_opens_session(self):
        cases = ([], [{'pid': 0x0994, 'accessible': True}], [{'pid': 0x1234, 'accessible': True}],
                 [{'pid': 0x0336, 'accessible': False}], [{'pid': 0x0336, 'accessible': True}] * 2)
        for rows in cases:
            with self.subTest(rows=rows), patch.object(transport, 'probe', return_value=rows), self.assertRaises(transport.CameraError):
                with transport.UsbTransport().session(lambda text: None):
                    self.fail('Invalid USB identity reached an active session')
        self.libusb.find.assert_not_called()

    def test_service_session_authenticates_then_closes_and_disposes(self):
        device, pipes, service = object(), object(), FakeService()
        self.libusb.find.return_value = [device]
        with patch.object(transport, 'probe', return_value=[{'pid': 0x0336, 'accessible': True}]), \
             patch('usb_pipes.UsbPipes', return_value=pipes), patch('service_protocol.ServiceLink', return_value=service) as link:
            with transport.UsbTransport().session(lambda text: None) as io:
                self.assertIs(io.camera, service)
                self.assertEqual(service.calls[:2], [('auth_start',), ('authenticate',)])
            link.assert_called_once_with(pipes)
        self.assertEqual(service.calls[-2:], [('set_terminal', False), ('auth_stop',)])
        self.usb.util.dispose_resources.assert_called_once_with(device)

    def test_session_body_failure_still_closes_service_and_disposes(self):
        device, service = object(), FakeService()
        self.libusb.find.return_value = [device]
        with patch.object(transport, 'probe', return_value=[{'pid': 0x0336, 'accessible': True}]), \
             patch('usb_pipes.UsbPipes'), patch('service_protocol.ServiceLink', return_value=service), self.assertRaisesRegex(RuntimeError, 'test failure'):
            with transport.UsbTransport().session(lambda text: None):
                raise RuntimeError('test failure')
        self.assertEqual(service.calls[-2:], [('set_terminal', False), ('auth_stop',)])
        self.usb.util.dispose_resources.assert_called_once_with(device)

    def test_mass_storage_checks_model_before_authentication(self):
        device = object()
        self.libusb.find.return_value = [device]
        self.msc.verify_camera.return_value = 'UNSUPPORTED'
        with patch.object(transport, 'probe', return_value=[{'pid': 0x0D95, 'accessible': True}]), \
             patch('usb_pipes.UsbPipes'), patch('service_protocol.ServiceLink') as link, self.assertRaises(transport.CameraError):
            with transport.UsbTransport().session(lambda text: None):
                self.fail('Wrong camera model accepted')
        link.assert_not_called()
        self.usb.util.dispose_resources.assert_called_once_with(device)

    def test_mode_switch_reconnects_service_endpoint_and_reauthenticates(self):
        first, second = object(), object()
        switching, final = FakeService(), FakeService()
        self.libusb.find.side_effect = [[first], [second]]
        rows = [[{'pid': 0x0D95, 'accessible': True}], [{'pid': 0x0336, 'accessible': True}]]
        with patch.object(transport, 'probe', side_effect=rows), patch('usb_pipes.UsbPipes'), \
             patch('service_protocol.ServiceLink', side_effect=[switching, final]):
            with transport.UsbTransport().session(lambda text: None) as io:
                self.assertIs(io.camera, final)
        self.assertEqual(switching.calls, [('auth_start',), ('authenticate',)])
        self.assertEqual(final.calls[:2], [('auth_start',), ('authenticate',)])
        self.assertEqual([call.kwargs['idProduct'] for call in self.libusb.find.call_args_list], [0x0D95, 0x0336])
        self.assertEqual([call.args[0] for call in self.usb.util.dispose_resources.call_args_list], [first, second])


if __name__ == '__main__':
    unittest.main()
