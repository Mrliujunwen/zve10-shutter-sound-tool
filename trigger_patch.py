"""Offline sound selector change for a local first-generation ZV-E10 2.02 av-cam.bin.

Only the two complete program versions below are supported. The CLI defaults
to verification in memory. It never opens a USB connection or edits its input.
"""
import argparse
from hashlib import sha256
import os
from pathlib import Path


ORIGINAL_FW = 'bc6cba98c1ce5ef9c7692b9701ed855c25958d285a646ef90dc3fdf398f5c4fa'
FIRMWARE = 'eef8b4fbd65ab83775a2a5e08b0c18ca718f30acc12278d9870521309c6e4e53'
SIZE = 17_289_388
OFFSET = 0x33A1E8
STOCK_BYTES = b'\x02\x3b'
PATCHED_BYTES = b'\x03\x23'


def transform(data: bytes, operation: str) -> bytes:
    """Return a fully verified new program image or fail without modifying data."""
    if operation == 'install':
        source, destination = ORIGINAL_FW, FIRMWARE
        before, after = STOCK_BYTES, PATCHED_BYTES
    elif operation == 'restore':
        source, destination = FIRMWARE, ORIGINAL_FW
        before, after = PATCHED_BYTES, STOCK_BYTES
    else:
        raise ValueError('操作仅支持 install 或 restore。')

    if not isinstance(data, bytes) or len(data) != SIZE:
        raise ValueError(f'需要长度为 {SIZE} 字节的 av-cam.bin。')
    if sha256(data).hexdigest() != source:
        raise ValueError('输入文件 SHA-256 与此操作要求的版本不一致。请核对文件和操作方向。')
    if data[OFFSET:OFFSET + 2] != before:
        raise ValueError('快门声音选择指令与已验证版本不一致。')

    image = bytearray(data)
    image[OFFSET:OFFSET + 2] = after
    if len(image) != SIZE or sha256(image).hexdigest() != destination:
        raise ValueError('输出文件校验失败。')
    return bytes(image)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='离线校验第一代 ZV-E10 2.02 的快门声音补丁。只操作电脑上的文件，不连接相机。')
    parser.add_argument('operation', choices=('install', 'restore'),
                        help='install 将原版转为补丁版，restore 将补丁版转为原版。')
    parser.add_argument('source', type=Path, help='从本人相机备份的 av-cam.bin 文件')
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--check-only', action='store_true', help='仅在内存中校验转换结果（默认）')
    options.add_argument('--output', type=Path, help='另存到新文件，拒绝覆盖已有文件')
    args = parser.parse_args(argv)
    try:
        if not args.source.is_file():
            raise ValueError('请输入本地普通文件路径。')
        with args.source.open('rb') as src:
            result = transform(src.read(SIZE + 1), args.operation)
        if args.output is not None:
            with args.output.open('x+b') as dst:
                dst.write(result)
                dst.flush()
                os.fsync(dst.fileno())
                dst.seek(0)
                if dst.read(SIZE + 1) != result:
                    raise OSError('写入后读回不一致，请勿使用此输出文件。')
            print(f'已另存并校验本地文件 {args.output}')
        else:
            print('离线校验通过，未输出文件。')
        print('输出 SHA-256', sha256(result).hexdigest())
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
