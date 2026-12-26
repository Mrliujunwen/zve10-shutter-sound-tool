"""Verify or create the on-camera original program backup on ZV-E10 2.02."""
import base64
import struct

from camera_transport import CameraError
from trigger_patch import ORIGINAL_FW, SIZE


_BACKUP = '/log/.soundlab-avcam-original.bin'
_PROGRAM = '/system/av-cam.bin'
_RESERVE = 8 * 1024 * 1024


def _read_pair(device, start, count):
    # Read-only access to the boot sector and one FAT on this exact /log layout.
    if (start, count) not in ((0, 1), (1, 125)):
        raise ValueError('Unexpected log metadata range')
    cmd = (f'/bin/busybox dd if=/dev/nflasha11 bs=512 skip={start} count={count} '
           'status=none | /bin/busybox base64')
    copies = []
    for _ in range(2):
        text = device.marked(cmd)
        block = base64.b64decode(''.join(text.split()), validate=True)
        if len(block) != count * 512:
            raise CameraError('日志分区容量信息读取不完整。')
        copies.append(block)
    if copies[0] != copies[1]:
        raise CameraError('日志分区容量信息发生变化。')
    return copies[0]


def _check_capacity(device):
    # Do not derive arbitrary device ranges from untrusted header fields.
    boot = _read_pair(device, 0, 1)
    fields = struct.unpack_from('<HBHBHHBH', boot, 11)
    total, = struct.unpack_from('<I', boot, 32)
    if (fields != (512, 32, 1, 1, 512, 0, 0xf8, 125) or total != 1024000
            or boot[54:62] != b'FAT16   ' or boot[510:] != b'\x55\xaa'):
        raise CameraError('日志分区布局与已验证的 FAT16 不一致。')
    fat = _read_pair(device, 1, 125)
    if fat[:4] != b'\xf8\xff\xff\xff':
        raise CameraError('日志分区分配表异常。')
    # 1 reserved sector, 125 FAT sectors, 512 directory entries of 32 bytes.
    clusters = (total - 1 - 125 - 32) // 32
    free = struct.unpack_from(f'<{clusters}H', fat, 4).count(0) * 32 * 512
    if free < SIZE + _RESERVE:
        raise CameraError('日志分区空间不足，无法创建程序备份并保留 8 MiB 余量。')


def _check_file(path):
    return (f'test ! -L {path} && test -f {path} && '
            f'test "$(/bin/busybox wc -c < {path})" -eq {SIZE} && '
            f'test "$(/bin/busybox sha256sum {path})" = "{ORIGINAL_FW}  {path}"')


def _create():
    # FAT cannot hard-link a stage file. Use an exclusive, non-clobbering
    # descriptor instead. Cleanup only unlinks the same inode still held open.
    return f'''(
grep -q '^/dev/nflasha11 /log vfat rw[, ]' /proc/mounts || exit 70
test ! -L /log && test ! -L /system || exit 71
{_check_file(_PROGRAM)} || exit 72
# Check descriptor identity support before creating anything on /log.
exec 3< {_PROGRAM}
test {_PROGRAM} -ef /proc/self/fd/3 || exit 75
exec 3<&-
test ! -e {_BACKUP} && test ! -L {_BACKUP} || exit 73
set -C || exit 74
exec 3> {_BACKUP}
cleanup() {{
  rc=$?
  trap - 0
  if test "$rc" != 0 && test ! -L {_BACKUP} && test {_BACKUP} -ef /proc/self/fd/3; then
    rm -f {_BACKUP} && sync || rc=79
  fi
  exec 3>&-
  exit "$rc"
}}
trap cleanup 0
test {_BACKUP} -ef /proc/self/fd/3 || exit 75
/bin/busybox cat {_PROGRAM} >&3 || exit 76
sync || exit 77
{_check_file(_BACKUP)} || exit 78
exit 0
)'''


def ensure_program_backup(device, operation: str) -> None:
    """Require a verified original. Create it only during initial installation.

    Caller already verified mounts and saved the complete local program copy.
    Existing backups, even interrupted or unknown copies, are never overwritten.
    """
    if operation not in ('install', 'restore'):
        raise ValueError('Expected install or restore')
    status = device.marked(
        f'if test -L {_BACKUP}; then echo invalid; '
        f'elif test -f {_BACKUP}; then echo present; '
        f'elif test -e {_BACKUP}; then echo invalid; else echo missing; fi')
    if status == 'missing' and operation == 'install':
        device.command('sync')
        _check_capacity(device)
        device.command(_create())
    elif status != 'present':
        raise CameraError('相机缺少有效的原始程序备份，已停止操作。')
    device.command(f'test ! -L /log && {_check_file(_BACKUP)}')
    if device.sha(_BACKUP) != ORIGINAL_FW:
        raise CameraError('相机原始程序备份校验失败。')
