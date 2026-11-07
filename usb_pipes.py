"""Bounded PyUSB endpoint adapter for the two supported camera USB modes."""
from dataclasses import dataclass


@dataclass(frozen=True)
class PipePair:
    incoming: int
    outgoing: int


class UsbPipes:
    def __init__(self, device):
        identity = (int(device.idVendor), int(device.idProduct))
        if identity not in ((0x054c, 0x0d95), (0x054c, 0x0336)):
            raise ValueError('Unsupported USB device')
        self._device = device
        self._identity = identity
        descriptor = device.get_active_configuration()[(0, 0)]
        incoming, outgoing = [], []
        for endpoint in descriptor:
            if (endpoint.bmAttributes & 3) != 2:
                continue
            address = int(endpoint.bEndpointAddress)
            (incoming if address & 0x80 else outgoing).append(address)
        needed = 2 if identity[1] == 0x0336 else 1
        if len(incoming) < needed or len(outgoing) < needed:
            raise ValueError('Required camera data/terminal endpoints are absent')
        self._pairs = tuple(PipePair(a, b) for a, b in zip(incoming, outgoing))
        if identity[1] == 0x0d95 and descriptor.bInterfaceProtocol != 0x50:
            raise ValueError('Only USB Bulk-Only mass storage is supported')

    def getId(self):
        return self._identity

    def read(self, length, ep=0, timeout=None):
        if type(length) is not int or not 0 < length <= 1024*1024:
            raise ValueError('USB read size out of bounds')
        if type(ep) is not int or not 0 <= ep < len(self._pairs):
            raise ValueError('Unknown USB channel')
        wait = 5000 if timeout is None else int(timeout)
        if not 1 <= wait <= 30000:
            raise ValueError('USB read timeout out of bounds')
        data = bytes(self._device.read(self._pairs[ep].incoming, length, timeout=wait))
        if len(data) > length:
            raise IOError('Oversized USB response')
        return data

    def write(self, data, ep=0):
        if not isinstance(data, bytes) or not 0 < len(data) <= 1024*1024:
            raise ValueError('USB write size out of bounds')
        if type(ep) is not int or not 0 <= ep < len(self._pairs):
            raise ValueError('Unknown USB channel')
        sent = self._device.write(self._pairs[ep].outgoing, data, timeout=5000)
        if sent != len(data):
            raise IOError('Incomplete USB write')

    def vendor_request_out(self, request, value, index, data=b''):
        # Only the observed service-mode start/stop controls are exposed.
        if (request, value, index) not in ((1, 0x37ff, 0xd7aa), (1, 0xc800, 0x2855)) or data:
            raise ValueError('Unsupported camera mode control')
        self._device.ctrl_transfer(0x43, request, value, index, b'', timeout=5000)
