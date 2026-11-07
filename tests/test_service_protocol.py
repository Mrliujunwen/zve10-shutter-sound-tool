"""Synthetic protocol tests. No USB device or upstream package is used."""
import hashlib
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from service_protocol import (AuthenticationError, CommandRejected, DataCodec,
                              ProtocolError, ServiceLink, _sha1_with_length,
                              authentication_digest)
from service_auth_data import SHA1_ROUND_DATA, SHA256_ROUND_DATA


def auth_reply(code, body=b'', salt=0):
    return struct.pack('>HH', (code + salt) ^ 0xffff, salt) + body.ljust(512, b'\0')


def service_reply(sequence, body=b'', status=0, function=0x40, remaining=None):
    return struct.pack('<IHHBBBB', len(body) if remaining is None else remaining,
                       function, sequence, 0, 0, 0, status) + body


class FakeDriver:
    def __init__(self, pid=0x0336):
        self.pid = pid
        self.incoming = bytearray()
        self.writes = []
        self.reads = []
        self.controls = []
        self.short_read = 0
        self.terminal = []
        self.control_error = None
        self.write_result = None

    def getId(self):
        return 0x054c, self.pid

    def vendor_request_out(self, *args):
        self.controls.append(args)
        if self.control_error:
            raise self.control_error

    def write(self, data, ep=0):
        self.writes.append((ep, data))
        return self.write_result

    def read(self, length, ep=0, timeout=None):
        self.reads.append((length, ep, timeout))
        if ep == 1:
            result = self.terminal.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        count = min(length, self.short_read) if self.short_read else length
        result = bytes(self.incoming[:count])
        del self.incoming[:count]
        return result


def ready(pid=0x0336, algorithms=(8, 8, 8)):
    driver = FakeDriver(pid)
    challenge = bytes(range(256)) * 2
    for algorithm in algorithms:
        driver.incoming.extend(auth_reply(algorithm, challenge, salt=13))
        driver.incoming.extend(auth_reply(4))
    driver.incoming.extend(auth_reply(6, b'\1'))
    link = ServiceLink(driver)
    link.auth_start()
    link.authenticate()
    driver.writes.clear()
    driver.reads.clear()
    return link, driver


class HashTests(unittest.TestCase):
    def test_faulty_length_fixed_vectors(self):
        self.assertEqual(_sha1_with_length(bytes(32), 0).hex(),
                         '272fde283e76a7990c4a12cf4ef36b5d59b89501')
        self.assertEqual(_sha1_with_length(bytes(1024), 0).hex(),
                         '7e466ca83c740d7d0e9d05804f53346765a467b9')

    def test_sha1_compression_matches_standard_at_padding_boundaries(self):
        for size in (0, 1, 4, 31, 32, 55, 56, 63, 64, 65, 511, 512, 1024, 1080):
            data = bytes((n * 73 + 9) & 255 for n in range(size))
            with self.subTest(size=size):
                self.assertEqual(_sha1_with_length(data, size * 8), hashlib.sha1(data).digest())

    def test_normal_mode_uses_only_first_four_challenge_bytes(self):
        challenge = b'abcd' + b'x' * 508
        for index in range(3):
            self.assertEqual(authentication_digest(challenge, index, 2, False), hashlib.sha1(b'abcd').digest())
            self.assertEqual(authentication_digest(challenge, index, 8, False), hashlib.sha256(b'abcd').digest())

    def test_service_mode_round_data_and_faulty_length(self):
        challenge = bytes(range(256)) * 2
        for index in range(3):
            self.assertEqual(authentication_digest(challenge, index, 8, True),
                             hashlib.sha256(challenge + SHA256_ROUND_DATA[index]).digest())
            material = challenge + SHA1_ROUND_DATA[index]
            self.assertEqual(authentication_digest(challenge, index, 2, True), _sha1_with_length(material, 0))
            self.assertNotEqual(authentication_digest(challenge, index, 2, True), hashlib.sha1(material).digest())


class AuthenticationTests(unittest.TestCase):
    def test_frames_salt_and_all_supported_modes(self):
        self.assertEqual(len(DataCodec.auth_request(3, b'\1abc')), 516)
        self.assertEqual(DataCodec.auth_request(1)[:4], b'\xff\xfe\0\0')
        self.assertEqual(DataCodec.auth_response(auth_reply(8, salt=91))[0], 8)
        for pid in (0x0336, 0x0d95):
            for algorithms in ((2, 2, 2), (8, 8, 8), (2, 8, 2)):
                link, driver = ready(pid, algorithms)
                self.assertEqual(driver.controls, [(1, 0x37ff, 0xd7aa)])
                self.assertTrue(link.auth_stop())
                self.assertEqual(driver.controls[-1], (1, 0xc800, 0x2855))
                with self.assertRaises(AuthenticationError):
                    link.read_hasp()

    def test_control_stall_is_not_authentication_success(self):
        driver = FakeDriver()
        driver.control_error = OSError('control stalled')
        link = ServiceLink(driver)
        self.assertFalse(link.auth_start())
        with self.assertRaises(AuthenticationError):
            link.read_hasp()
        with self.assertRaises(ProtocolError):
            link.authenticate()
        self.assertFalse(link.auth_stop())

    def test_rejected_or_truncated_auth_invalidates_link(self):
        for reply in (auth_reply(7), b'\0' * 11):
            driver = FakeDriver()
            driver.incoming.extend(reply)
            link = ServiceLink(driver)
            with self.assertRaises(ProtocolError):
                link.authenticate()
            before = len(driver.writes)
            with self.assertRaises(ProtocolError):
                link.authenticate()
            self.assertEqual(before, len(driver.writes))


class ServiceTests(unittest.TestCase):
    def test_commands_and_no_extra_read_for_512_byte_body(self):
        link, driver = ready()
        body = b'A' * 512
        driver.incoming.extend(service_reply(1, body, 1, 0x10))
        self.assertEqual(link.read_hasp(), body)
        self.assertEqual(driver.reads, [(12, 0, None), (512, 0, None)])
        self.assertEqual(driver.writes[0][1], bytes.fromhex('05000000100001000000000000001f0000'))
        driver.incoming.extend(service_reply(2, b'\7'))
        self.assertEqual(link.read_backup(0x2b0038), b'\7')
        self.assertEqual(driver.writes[-1][1][12:], bytes.fromhex('0306010038002b00'))

    def test_partial_bulk_reads_are_assembled(self):
        link, driver = ready()
        driver.short_read = 3
        driver.incoming.extend(service_reply(1, b'HASP', 1))
        self.assertEqual(link.read_hasp(), b'HASP')

    def test_fragment_headers_carry_remaining_length(self):
        link, driver = ready()
        first = b'A' * DataCodec.PAYLOAD_LIMIT
        driver.incoming.extend(service_reply(1, first, 1, remaining=len(first)+3))
        driver.incoming.extend(service_reply(1, b'end', 1))
        self.assertEqual(link.read_hasp(), first + b'end')
        self.assertTrue(all(size <= 0x8000 for size, _, _ in driver.reads))
        link, driver = ready()
        driver.incoming.extend(service_reply(1, first, 1, remaining=len(first)+3))
        driver.incoming.extend(service_reply(1, b'no', 1))
        with self.assertRaises(ProtocolError):
            link.read_hasp()

    def test_wrong_sequence_and_empty_body_poison_connection(self):
        for response in (service_reply(2, b'x', 1), service_reply(1, b'', 1, remaining=1)):
            link, driver = ready()
            driver.incoming.extend(response)
            with self.assertRaises(ProtocolError):
                link.read_hasp()
            previous = len(driver.writes)
            with self.assertRaises(ProtocolError):
                link.read_hasp()
            self.assertEqual(previous, len(driver.writes))

    def test_valid_rejection_advances_sequence_and_optional_terminal_status(self):
        link, driver = ready()
        driver.incoming.extend(service_reply(1, status=9))
        with self.assertRaises(CommandRejected):
            link.read_backup(0x2b0038)
        driver.incoming.extend(service_reply(2, status=1) + service_reply(3, status=9))
        self.assertFalse(link.set_terminal(True))
        self.assertEqual(driver.writes[-2][1][12:], bytes.fromhex('0000f10001'))
        self.assertEqual(driver.writes[-1][1][12:], bytes.fromhex('01061f0002'))

    def test_optional_terminal_transport_failure_is_not_suppressed(self):
        link, driver = ready()
        driver.incoming.extend(service_reply(1, status=1))
        with self.assertRaises(ProtocolError):
            link.set_terminal(True)

    def test_write_commands_and_filename_terminating_alignment(self):
        link, driver = ready()
        driver.incoming.extend(service_reply(1) + service_reply(2) + service_reply(3, status=1))
        link.write_backup(0x2b002a, b'\5')
        link.save_backup(0x2b)
        path = '/tmp_network/zve10tool-' + '0' * 32 + '-audio'
        link.write_file(path, b'tone')
        self.assertEqual(driver.writes[0][1][12:], bytes.fromhex('030602002a002b0005'))
        self.assertEqual(driver.writes[1][1][12:], bytes.fromhex('030603002b00'))
        self.assertEqual(driver.writes[2][1][12:], DataCodec.file_upload(path, b'tone'))
        for name, expected in (('abcd', 8), ('abc', 4), ('a', 4)):
            wire = DataCodec.file_upload(name, b'PAYLOAD')
            self.assertEqual(struct.unpack_from('<HH', wire), (1, expected))
            self.assertEqual(wire[4:4+expected], name.encode() + bytes(expected-len(name)))
            self.assertEqual(wire[4+expected:], b'PAYLOAD')

    def test_write_allowlists_and_normal_mode_service_rejection(self):
        link, driver = ready()
        actions = [lambda: link.read_backup(0), lambda: link.write_backup(0, b'\0'),
                   lambda: link.write_backup(0x2b0038, b'\10'),
                   lambda: link.write_backup(0x2b0038, b'\0\0'),
                   lambda: link.save_backup(0),
                   lambda: link.write_file('/system/av-cam.bin', b'x'),
                   lambda: link.write_file('/tmp_network/zve10tool-'+'0'*32+'-x', bytes(24833))]
        for action in actions:
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(driver.writes, [])
        normal, normal_driver = ready(0x0d95)
        with self.assertRaises(AuthenticationError):
            normal.read_hasp()
        self.assertEqual(normal_driver.writes, [])

    def test_terminal_timeout_is_empty_but_disconnect_propagates(self):
        link, driver = ready()
        driver.terminal.extend([TimeoutError(), b'abc', OSError('disconnected')])
        self.assertEqual(link.read_terminal(), b'')
        self.assertEqual(link.read_terminal(), b'abc')
        self.assertEqual(driver.reads[-1], (64, 1, 100))
        link.write_terminal(b'A' * 129)
        self.assertEqual([(ep, len(data)) for ep, data in driver.writes], [(1, 64), (1, 64), (1, 1)])
        with self.assertRaises(OSError):
            link.read_terminal()
        with self.assertRaises(ProtocolError):
            link.write_terminal(b'a')

    def test_response_limit_and_short_write(self):
        with self.assertRaises(ProtocolError):
            DataCodec.response_header(struct.pack('<IHHBBBB', 0xffffffff, 0x10, 1, 0, 0, 0, 1))
        link, driver = ready()
        driver.write_result = 1
        with self.assertRaises(ProtocolError):
            link.read_hasp()


if __name__ == '__main__':
    unittest.main()
