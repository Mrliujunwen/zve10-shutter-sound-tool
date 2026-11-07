from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from usb_pipes import UsbPipes


class Descriptor(list):
    bInterfaceProtocol = 0x50


class Device:
    idVendor = 0x054c
    idProduct = 0x0336

    def __init__(self):
        self.calls = []
        self.reply = b'abc'
        self.short_write = False
        self.endpoints = Descriptor(SimpleNamespace(bmAttributes=2, bEndpointAddress=a)
                                    for a in (0x02, 0x81, 0x04, 0x83))

    def get_active_configuration(self):
        return {(0, 0): self.endpoints}

    def read(self, endpoint, length, timeout):
        self.calls.append(('read', endpoint, length, timeout))
        return self.reply

    def write(self, endpoint, data, timeout):
        self.calls.append(('write', endpoint, data, timeout))
        return len(data) - int(self.short_write)

    def ctrl_transfer(self, *args, **kwargs):
        self.calls.append(('control', args, kwargs))


class PipeTests(unittest.TestCase):
    def test_data_and_terminal_channels_follow_descriptor_directions(self):
        dev = Device()
        pipes = UsbPipes(dev)
        self.assertEqual(pipes.getId(), (0x054c, 0x0336))
        self.assertEqual(pipes.read(3, ep=1, timeout=100), b'abc')
        pipes.write(b'hello', ep=1)
        self.assertEqual(dev.calls, [('read', 0x83, 3, 100), ('write', 0x04, b'hello', 5000)])

    def test_unrelated_device_and_missing_terminal_pipes_are_rejected(self):
        dev = Device()
        dev.idProduct = 0x0994
        with self.assertRaises(ValueError):
            UsbPipes(dev)
        dev.idProduct = 0x0336
        dev.endpoints = dev.endpoints[:2]
        with self.assertRaises(ValueError):
            UsbPipes(dev)

    def test_mass_storage_requires_bot_protocol(self):
        dev = Device()
        dev.idProduct = 0x0d95
        dev.endpoints.bInterfaceProtocol = 0
        with self.assertRaises(ValueError):
            UsbPipes(dev)

    def test_short_write_and_oversized_read_are_errors(self):
        dev = Device()
        pipes = UsbPipes(dev)
        dev.short_write = True
        with self.assertRaises(IOError):
            pipes.write(b'abc')
        with self.assertRaises(IOError):
            pipes.read(2)

    def test_limits_and_unknown_control_never_reach_device(self):
        dev = Device()
        pipes = UsbPipes(dev)
        for action in (lambda: pipes.read(0), lambda: pipes.read(1048577),
                       lambda: pipes.read(1, ep=-1), lambda: pipes.read(1, timeout=0),
                       lambda: pipes.write(b''), lambda: pipes.write(b'x', ep=2),
                       lambda: pipes.vendor_request_out(1, 2, 3)):
            with self.assertRaises(ValueError):
                action()
        self.assertFalse(dev.calls)

    def test_only_two_mode_controls_are_allowed(self):
        dev = Device()
        pipes = UsbPipes(dev)
        pipes.vendor_request_out(1, 0x37ff, 0xd7aa)
        pipes.vendor_request_out(1, 0xc800, 0x2855)
        self.assertEqual([call[1] for call in dev.calls],
                         [(0x43, 1, 0x37ff, 0xd7aa, b''), (0x43, 1, 0xc800, 0x2855, b'')])


if __name__ == '__main__':
    unittest.main()
