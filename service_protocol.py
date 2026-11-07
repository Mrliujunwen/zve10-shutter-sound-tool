"""Narrow ZV-E10 service protocol implementation using only the standard library.

Wire formats were studied in Sony-PMCA-RE. This is a new implementation, not
a clean-room protocol discovery. No firmware, memory or calibration API is
provided. Public writes are limited to the application's sound/volume workflow.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import struct
import time

from service_auth_data import SHA1_ROUND_DATA, SHA256_ROUND_DATA


class ProtocolError(IOError):
    """A transfer or its framing cannot be trusted; reconnect before retrying."""


class AuthenticationError(ProtocolError):
    pass


class CommandRejected(RuntimeError):
    """The device returned a valid packet with an unsuccessful status."""


@dataclass(frozen=True)
class PacketHeader:
    remaining: int
    function: int
    sequence: int
    status: int = 0


class DataCodec:
    """Pure encoders/decoders: no I/O, padding side effects or camera state."""

    HEADER_BYTES = 12
    AUTH_BYTES = 516
    PAYLOAD_LIMIT = 0x100000
    RESPONSE_LIMIT = 32 * 1024 * 1024

    @staticmethod
    def request_header(function: int, sequence: int, remaining: int) -> bytes:
        if not 0 <= function <= 0xffff or not 1 <= sequence <= 0xffff:
            raise ValueError('Invalid service function/sequence')
        if not 0 <= remaining <= DataCodec.RESPONSE_LIMIT:
            raise ValueError('Service payload is outside the bounded range')
        return struct.pack('<IHHBBBB', remaining, function, sequence, 0, 0, 0, 0)

    @staticmethod
    def response_header(raw: bytes) -> PacketHeader:
        if len(raw) != DataCodec.HEADER_BYTES:
            raise ProtocolError('Incomplete service response header')
        length, function, sequence, _version, _micon, _offset, status = struct.unpack('<IHHBBBB', raw)
        if length > DataCodec.RESPONSE_LIMIT:
            raise ProtocolError('Service response exceeds the bounded limit')
        return PacketHeader(length, function, sequence, status)

    @staticmethod
    def command(group: int, operation: int, data: bytes = b'') -> bytes:
        return struct.pack('<HH', group, operation) + data

    @staticmethod
    def file_upload(path: str, data: bytes) -> bytes:
        encoded = path.encode('latin1')
        if b'\0' in encoded:
            raise ValueError('A camera filename cannot contain NUL')
        # The length includes a terminator and alignment; aligned names gain
        # four bytes, not zero. Content starts immediately after that padding.
        padded = encoded + bytes(4 - len(encoded) % 4)
        if len(padded) > 0xffff:
            raise ValueError('Camera filename is too long')
        return struct.pack('<HH', 1, len(padded)) + padded + data

    @staticmethod
    def auth_request(operation: int, data: bytes = b'') -> bytes:
        if not 0 <= operation <= 0xffff or len(data) > 512:
            raise ValueError('Invalid authentication frame')
        return struct.pack('>HH', operation ^ 0xffff, 0) + data.ljust(512, b'\0')

    @staticmethod
    def auth_response(raw: bytes) -> tuple[int, bytes]:
        if len(raw) != DataCodec.AUTH_BYTES:
            raise ProtocolError('Incomplete authentication response')
        complemented, salt = struct.unpack_from('>HH', raw)
        return (complemented ^ 0xffff) - salt, raw[4:]


def _rotate32(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (32 - shift))) & 0xffffffff


def _sha1_with_length(data: bytes, encoded_bits: int) -> bytes:
    """SHA-1 compression with an explicit final length field (FIPS 180-4).

    The camera's legacy challenge uses the ordinary block padding positions,
    but stores a truncated length. hashlib cannot express this nonstandard
    padding. A 16-word circular message schedule keeps the implementation small.
    """
    tail = b'\x80' + bytes((55 - len(data)) % 64) + encoded_bits.to_bytes(8, 'big')
    padded = data + tail
    state = [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0]
    round_constants = (0x5a827999, 0x6ed9eba1, 0x8f1bbcdc, 0xca62c1d6)
    for offset in range(0, len(padded), 64):
        schedule = list(struct.unpack_from('>16I', padded, offset))
        a, b, c, d, e = state
        for step in range(80):
            slot = step & 15
            if step >= 16:
                schedule[slot] = _rotate32(schedule[(step - 3) & 15] ^
                    schedule[(step - 8) & 15] ^ schedule[(step - 14) & 15] ^ schedule[slot], 1)
            phase = step // 20
            if phase == 0:
                mixture = (b & c) | ((~b) & d)
            elif phase == 2:
                mixture = (b & c) | (c & d) | (d & b)
            else:
                mixture = b ^ c ^ d
            next_a = (_rotate32(a, 5) + mixture + e +
                      round_constants[phase] + schedule[slot]) & 0xffffffff
            e, d, c, b, a = d, c, _rotate32(b, 30), a, next_a
        state = [(old + new) & 0xffffffff for old, new in zip(state, (a, b, c, d, e))]
    return struct.pack('>5I', *state)


def authentication_digest(challenge: bytes, round_index: int, algorithm: int, service_mode: bool) -> bytes:
    """Construct one challenge answer; this does not perform authentication."""
    if len(challenge) != 512 or round_index not in (0, 1, 2) or algorithm not in (2, 8):
        raise ValueError('Unsupported challenge')
    material = challenge[:4]
    if service_mode:
        rounds = SHA1_ROUND_DATA if algorithm == 2 else SHA256_ROUND_DATA
        material = challenge + rounds[round_index]
    if algorithm == 8:
        return hashlib.sha256(material).digest()
    return _sha1_with_length(material, (len(material) & 31) * 8)


def _is_timeout(error: OSError) -> bool:
    return (isinstance(error, TimeoutError) or
            getattr(error, 'backend_error_code', None) == -7 or
            getattr(error, 'errno', None) in (60, 110, 10060))


class ServiceLink:
    """A single authenticated connection. The caller owns and disposes the USB handle.

    ``driver`` supplies read(length, ep=0, timeout=None), write(data, ep=0),
    getId(), and vendor_request_out(request, value, index, data=b''). No USB
    enumeration occurs here. A malformed/partial transfer invalidates this link.
    """

    VOLUME_UNITS = frozenset((0x2b0038, 0x2b002a))

    def __init__(self, driver):
        identity = tuple(driver.getId())
        if identity not in ((0x054c, 0x0d95), (0x054c, 0x0336)):
            raise ValueError('Unsupported camera service identity')
        self._driver = driver
        self._service_mode = identity[1] == 0x0336
        self._sequence = 1
        self._authenticated = False
        self._broken = False

    def _usable(self, service: bool = False) -> None:
        if self._broken:
            raise ProtocolError('Connection framing was lost; reconnect the camera')
        if service and (not self._service_mode or not self._authenticated):
            raise AuthenticationError('An authenticated 0336 service connection is required')

    def _write(self, data: bytes, ep: int = 0) -> None:
        result = self._driver.write(data, ep=ep)
        if result is not None and result != len(data):
            raise ProtocolError('Incomplete USB write')

    def _exact(self, length: int, deadline: float) -> bytes:
        result = bytearray()
        while len(result) < length:
            if time.monotonic() >= deadline:
                raise ProtocolError('Service response deadline expired')
            requested = min(length - len(result), 0x8000)
            part = bytes(self._driver.read(requested))
            if not part or len(part) > requested:
                raise ProtocolError('Empty or oversized service transfer')
            result.extend(part)
        return bytes(result)

    def auth_start(self) -> bool:
        self._usable()
        self._authenticated = False
        try:
            self._driver.vendor_request_out(1, 0x37ff, 0xd7aa)
            return True
        except OSError:
            # Some camera modes stall the control transfer even though the
            # bulk challenge endpoint is ready. Only authenticate establishes
            # success; a failed control alone is never reported as auth success.
            return False

    def auth_stop(self) -> bool:
        self._authenticated = False
        try:
            self._driver.vendor_request_out(1, 0xc800, 0x2855)
            return True
        except OSError:
            return False

    def authenticate(self) -> None:
        self._usable()
        self._authenticated = False
        deadline = time.monotonic() + 45

        def exchange(operation: int, content: bytes = b'') -> tuple[int, bytes]:
            self._write(DataCodec.auth_request(operation, content))
            return DataCodec.auth_response(self._exact(DataCodec.AUTH_BYTES, deadline))

        try:
            for index in range(3):
                algorithm, challenge = exchange(1)
                if algorithm not in (2, 8):
                    raise AuthenticationError('Camera rejected the authentication challenge')
                digest = authentication_digest(challenge, index, algorithm, self._service_mode)
                code, _ = exchange(3, b'\x01' + digest)
                if code != 4:
                    raise AuthenticationError('Camera rejected the challenge answer')
            code, result = exchange(5)
            if code != 6 or result[0] != 1:
                raise AuthenticationError('Camera did not complete authentication')
        except Exception:
            self._broken = True
            raise
        self._authenticated = True

    def _exchange(self, function: int, payload: bytes) -> tuple[int, bytes]:
        self._usable(service=True)
        if not payload or len(payload) > DataCodec.RESPONSE_LIMIT:
            raise ValueError('Invalid request size')
        if self._sequence > 0xffff:
            raise ProtocolError('Sequence range exhausted; reconnect before continuing')
        deadline = time.monotonic() + 45
        output = bytearray()
        expected_remaining = None
        response_status = None
        try:
            for offset in range(0, len(payload), DataCodec.PAYLOAD_LIMIT):
                header = DataCodec.request_header(function, self._sequence, len(payload) - offset)
                self._write(header + payload[offset:offset + DataCodec.PAYLOAD_LIMIT])
            while True:
                header = DataCodec.response_header(self._exact(DataCodec.HEADER_BYTES, deadline))
                if header.sequence != self._sequence:
                    raise ProtocolError('Unexpected response sequence')
                if expected_remaining is not None and header.remaining != expected_remaining:
                    raise ProtocolError('Inconsistent fragmented response length')
                if response_status is not None and header.status != response_status:
                    raise ProtocolError('Inconsistent fragmented response status')
                response_status = header.status
                count = min(header.remaining, DataCodec.PAYLOAD_LIMIT)
                output.extend(self._exact(count, deadline))
                expected_remaining = header.remaining - count
                if expected_remaining == 0:
                    break
        except Exception:
            self._broken = True
            raise
        self._sequence += 1
        return response_status, bytes(output)

    def _command(self, function: int, group: int, operation: int, data: bytes,
                 success: int) -> bytes:
        status, content = self._exchange(function, DataCodec.command(group, operation, data))
        if status != success:
            raise CommandRejected(f'Camera rejected command {function:04x}/{group:04x}/{operation:04x}: {status}')
        return content

    def read_hasp(self) -> bytes:
        return self._command(0x10, 0, 0x1f, b'\0', 1)

    def set_terminal(self, enabled: bool) -> bool:
        if type(enabled) is not bool:
            raise ValueError('Terminal state must be boolean')
        self._command(0x10, 0, 0xf1, bytes((int(enabled),)), 1)
        try:
            self._command(0x40, 0x601, 0x1f, bytes((2 if enabled else 0,)), 0)
        except CommandRejected:
            # The product command is sufficient on devices that acknowledge
            # but do not support the optional secondary terminal command.
            return False
        return True

    def read_terminal(self) -> bytes:
        self._usable(service=True)
        try:
            result = bytes(self._driver.read(64, ep=1, timeout=100))
        except OSError as error:
            if _is_timeout(error):
                return b''
            self._broken = True
            raise
        if len(result) > 64:
            self._broken = True
            raise ProtocolError('Oversized terminal response')
        return result

    def write_terminal(self, data: bytes) -> None:
        self._usable(service=True)
        if not isinstance(data, bytes) or len(data) > 1024 * 1024:
            raise ValueError('Terminal write is outside the bounded range')
        try:
            for offset in range(0, len(data), 64):
                self._write(data[offset:offset + 64], ep=1)
        except Exception:
            self._broken = True
            raise

    def read_backup(self, unit: int) -> bytes:
        if type(unit) is not int or unit not in self.VOLUME_UNITS:
            raise ValueError('Only shutter volume properties may be read')
        return self._command(0x40, 0x603, 1, struct.pack('<I', unit), 0)

    def write_backup(self, unit: int, value: bytes) -> None:
        if (type(unit) is not int or unit not in self.VOLUME_UNITS or
                not isinstance(value, bytes) or len(value) != 1 or value[0] > 7):
            raise ValueError('Only shutter volume values 0..7 may be written')
        self._command(0x40, 0x603, 2, struct.pack('<I', unit) + value, 0)

    def save_backup(self, subsystem: int) -> None:
        if type(subsystem) is not int or subsystem != 0x2b:
            raise ValueError('Only the audio settings subsystem may be saved')
        self._command(0x40, 0x603, 3, struct.pack('<H', subsystem), 0)

    def write_file(self, path: str, data: bytes) -> None:
        if not isinstance(path, str) or not re.fullmatch(r'/tmp_network/zve10tool-[0-9a-f]{32}-[a-z0-9]+', path):
            raise ValueError('Only unique application-owned RAM paths may be written')
        if not isinstance(data, bytes) or not 0 < len(data) <= 24832:
            raise ValueError('Audio upload exceeds the bounded size')
        status, _ = self._exchange(0xff01, DataCodec.file_upload(path, data))
        if status != 1:
            raise CommandRejected(f'Camera rejected audio upload: {status}')
