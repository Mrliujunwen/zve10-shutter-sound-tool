"""Bounded identity query for the ZV-E10 normal mass-storage USB interface.

This implementation builds USB Bulk-Only frames directly with struct. Only the
identity queries below are available; authentication belongs to ServiceLink.
Protocol layouts were researched against existing interoperability software;
this is a new implementation, not a claim of clean-room reverse engineering.
"""
import struct
import time


class IdentityError(RuntimeError):
    """The normal interface could not be verified without changing the camera."""


_CBW = struct.Struct('<4sIIBBB16s')
_CSW = struct.Struct('<4sIIB')
_MODEL_CDB = struct.pack('<BI7x', 0x7a, 1)
_INQUIRY = 0x12
_SENSE = bytes.fromhex('030000001200')
_BUSY = (9, 0x81, 0x81)
_BUFFER = 8192


class _IdentityChannel:
    """Private, synchronous BOT channel; tag zero is valid for each idle exchange."""
    def __init__(self, pipes):
        self.pipes = pipes

    def exchange(self, cdb, *, receive=0, payload=None):
        if not 1 <= len(cdb) <= 16 or not 0 <= receive <= _BUFFER:
            raise ValueError('Identity query framing exceeds its bounds')
        if payload is not None and (receive or len(payload) > _BUFFER):
            raise ValueError('An identity exchange has exactly one data direction')
        size = receive if payload is None else len(payload)
        frame = _CBW.pack(b'USBC', 0, size, 0x80 if receive else 0, 0,
                          len(cdb), cdb.ljust(16, b'\0'))
        self.pipes.write(frame)
        response = b''
        transferred = 0
        if receive:
            response = bytes(self.pipes.read(receive))
            if len(response) > receive:
                raise IdentityError('身份查询返回的数据过长，请重新连接相机。')
            transferred = len(response)
        elif payload is not None and size:
            self.pipes.write(payload)
            transferred = size
        trailer = bytes(self.pipes.read(_CSW.size))
        if len(trailer) != _CSW.size:
            raise IdentityError('身份查询状态包不完整，请重新连接相机。')
        signature, tag, residue, status = _CSW.unpack(trailer)
        if signature != b'USBS' or tag != 0 or residue > size or status not in (0, 1, 2):
            raise IdentityError('身份查询状态包不匹配，请重新连接相机。')
        if status == 2:
            raise IdentityError('相机 USB 数据阶段异常，请重新连接相机。')
        if status == 0 and residue != size-transferred:
            raise IdentityError('身份查询的数据长度与状态不一致。')
        return response, status

    def checked(self, cdb, *, receive=0, payload=None):
        for attempt in range(6):
            response, status = self.exchange(cdb, receive=receive, payload=payload)
            if status == 0:
                return response
            sense, sense_status = self.exchange(_SENSE, receive=18)
            if sense_status or len(sense) != 18:
                raise IdentityError('相机没有返回完整的查询错误信息。')
            code = (sense[2] & 15, sense[12], sense[13])
            if cdb == _MODEL_CDB and code == _BUSY and attempt < 5:
                time.sleep(0.05)
                continue
            if code == _BUSY:
                raise IdentityError('相机仍在忙，请稍后重新读取。')
            raise IdentityError('相机拒绝身份查询（%02x/%02x/%02x）。' % code)
        raise AssertionError('Bounded retry exhausted unexpectedly')


def _read_model(reply):
    """Skip bounded opaque device data and return only the length-prefixed model."""
    if len(reply) < 16:
        raise IdentityError('型号信息头不完整。')
    declared, = struct.unpack_from('<I', reply)
    if not 9 <= declared <= len(reply)-16:
        raise IdentityError('型号信息长度不合规。')
    body = memoryview(reply)[16:16+declared]
    opaque_size, = struct.unpack_from('<I', body)
    model_size_at = 4 + opaque_size + 4
    if model_size_at >= len(body):
        raise IdentityError('型号信息字段越界。')
    model_length = body[model_size_at]
    start = model_size_at + 1
    # Following fields are five bytes of model code and four of serial data.
    # They are checked for framing only and are never returned or logged here.
    if not 1 <= model_length <= 80 or start+model_length+9 > len(body):
        raise IdentityError('型号字符串或尾部字段不完整。')
    model_bytes = bytes(body[start:start+model_length])
    if any(byte < 0x20 or byte > 0x7e for byte in model_bytes):
        raise IdentityError('型号名称包含不支持的字符。')
    return model_bytes.decode('ascii')


def verify_camera(pipes):
    """Return the model from Sony DSC PID 0D95; never authenticate or reset USB."""
    if tuple(pipes.getId()) != (0x054c, 0x0d95):
        raise IdentityError('身份查询仅接受索尼正常大容量存储接口 054C:0D95。')
    channel = _IdentityChannel(pipes)
    channel.checked(bytes(6))  # SCSI TEST UNIT READY; no data or medium changes.
    first = channel.checked(bytes([_INQUIRY, 0, 0, 0, 5, 0]), receive=5)
    if len(first) != 5:
        raise IdentityError('相机 INQUIRY 头不完整。')
    total = 5 + first[4]
    if not 32 <= total <= 255:
        raise IdentityError('相机 INQUIRY 长度不在已支持范围。')
    inquiry = channel.checked(bytes([_INQUIRY, 0, 0, 0, total, 0]), receive=total)
    if len(inquiry) < 32:
        raise IdentityError('相机厂商信息不完整。')
    vendor = inquiry[8:16].rstrip(b' \0')
    family = inquiry[16:32].rstrip(b' \0')
    if vendor != b'Sony' or family != b'DSC':
        raise IdentityError('设备不是已支持的 Sony DSC 相机。')
    # GetModelInfo: external function 1, subcommand 1, empty request data.
    request = struct.pack('<IHH8x', 0, 1, 0).ljust(_BUFFER, b'\0')
    channel.checked(_MODEL_CDB, payload=request)
    reply = channel.checked(_MODEL_CDB, receive=_BUFFER)
    return _read_model(reply)
