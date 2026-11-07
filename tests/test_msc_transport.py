"""Synthetic USB frame tests; no USB enumeration, upstream imports or real data."""
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import msc_transport as msc


def status(code=0, *, tag=0, residue=0, signature=b'USBS'):
    return struct.pack('<4sIIB', signature, tag, residue, code)


def inquiry(vendor=b'Sony', family=b'DSC'):
    value = bytearray(36)
    value[4] = 31
    value[8:16] = vendor.ljust(8, b' ')
    value[16:32] = family.ljust(16, b' ')
    return bytes(value)


def model_reply(model=b'ZV-E10', opaque=b'synthetic'):
    body = struct.pack('<I', len(opaque)) + opaque + bytes(4) + bytes([len(model)]) + model + bytes(9)
    return (struct.pack('<IHH8x', len(body), 1, 1) + body).ljust(8192, b'\0')


class Pipes:
    def __init__(self, reads, identity=(0x054c, 0x0d95)):
        self.reads = list(reads)
        self.writes = []
        self.identity = identity

    def getId(self):
        return self.identity

    def write(self, data, ep=0):
        if ep != 0:
            raise AssertionError('Identity query used terminal endpoint')
        self.writes.append(bytes(data))

    def read(self, size, ep=0, timeout=None):
        if ep != 0 or not self.reads:
            raise AssertionError('Unexpected USB read')
        value = self.reads.pop(0)
        if len(value) > size:
            raise AssertionError('Synthetic fixture exceeds requested read')
        return value


def normal_reads(response=None, device_info=None):
    info = inquiry() if device_info is None else device_info
    return [status(), info[:5], status(), info, status(), status(),
            model_reply() if response is None else response, status()]


class IdentityTests(unittest.TestCase):
    def test_identity_and_exact_outbound_protocol_frames(self):
        pipes = Pipes(normal_reads())
        self.assertEqual(msc.verify_camera(pipes), 'ZV-E10')
        self.assertFalse(pipes.reads)
        cdbs = [bytes(6), bytes.fromhex('120000000500'), bytes.fromhex('120000002400'),
                struct.pack('<BI7x', 0x7a, 1), struct.pack('<BI7x', 0x7a, 1)]
        lengths = [0, 5, 36, 8192, 8192]
        flags = [0, 128, 128, 0, 128]
        frames = [struct.pack('<4sIIBBB16s', b'USBC', 0, n, f, 0, len(c), c.ljust(16, b'\0'))
                  for c, n, f in zip(cdbs, lengths, flags)]
        request = struct.pack('<IHH8x', 0, 1, 0).ljust(8192, b'\0')
        self.assertEqual(pipes.writes, frames[:4] + [request, frames[4]])

    def test_non_normal_identity_is_refused_without_transfers(self):
        for identity in ((0x054c, 0x0336), (0x054c, 0x0994), (0x1234, 0x0d95)):
            pipes = Pipes([], identity)
            with self.assertRaises(msc.IdentityError):
                msc.verify_camera(pipes)
            self.assertFalse(pipes.writes)

    def test_non_sony_or_non_dsc_stops_before_vendor_command(self):
        for info in (inquiry(b'Other'), inquiry(family=b'Camcorder')):
            pipes = Pipes(normal_reads(device_info=info))
            with self.assertRaises(msc.IdentityError):
                msc.verify_camera(pipes)
            self.assertEqual(len(pipes.writes), 3)

    def test_csw_signature_tag_phase_and_residue_are_checked(self):
        for bad in (status(signature=b'BAD!'), status(tag=1), status(2), status(residue=1), bytes(5)):
            with self.subTest(bad=bad), self.assertRaises(msc.IdentityError):
                msc.verify_camera(Pipes([bad]))

    def test_short_inquiry_and_invalid_announced_length_are_rejected(self):
        for first in (bytes(4), bytes(5), bytes([0,0,0,0,255])):
            pipes = Pipes([status(), first, status(residue=5-len(first))])
            with self.assertRaises(msc.IdentityError):
                msc.verify_camera(pipes)

    def test_model_parser_rejects_declared_sizes_and_truncated_fields(self):
        for response in (bytes(15), struct.pack('<I', 9000)+bytes(8192-4),
                         struct.pack('<IHH8x', 9, 1, 1)+bytes([255])*9,
                         struct.pack('<IHH8x', 9, 1, 1)+bytes(9)):
            with self.subTest(size=len(response)), self.assertRaises(msc.IdentityError):
                msc._read_model(response)

    def test_only_model_is_returned(self):
        self.assertEqual(msc._read_model(model_reply(b'OTHER-MODEL')), 'OTHER-MODEL')
        with self.assertRaises(msc.IdentityError):
            msc._read_model(model_reply(b'ZV\0E10'))

    def test_busy_retry_is_bounded_and_other_sense_is_fatal(self):
        sense = bytearray(18); sense[2] = 9; sense[12:14] = b'\x81\x81'
        pipes = Pipes([item for _ in range(6) for item in (status(1), bytes(sense), status())])
        with patch.object(msc.time, 'sleep'), self.assertRaises(msc.IdentityError):
            msc._IdentityChannel(pipes).checked(msc._MODEL_CDB, payload=bytes(8192))
        self.assertEqual(sum(len(w) == 8192 for w in pipes.writes), 6)
        bad_sense = bytearray(18); bad_sense[2] = 5; bad_sense[12] = 0x20
        with self.assertRaises(msc.IdentityError):
            msc._IdentityChannel(Pipes([status(1), bytes(bad_sense), status()])).checked(bytes(6))

    def test_busy_can_finish_without_duplicate_model_data(self):
        sense = bytearray(18); sense[2] = 9; sense[12:14] = b'\x81\x81'
        pipes = Pipes([status(1), bytes(sense), status(), status()])
        with patch.object(msc.time, 'sleep'):
            result = msc._IdentityChannel(pipes).checked(msc._MODEL_CDB, payload=bytes(8192))
        self.assertEqual(result, b'')
        self.assertFalse(pipes.reads)


if __name__ == '__main__':
    unittest.main()
