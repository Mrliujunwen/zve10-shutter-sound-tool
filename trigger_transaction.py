"""Change only the verified ZV-E10 2.02 shutter sound selector.

The caller owns the exclusive device session, backups, mount checks, journal
and subsequent boot refresh. An in-place write is not power-loss atomic.
"""
from hashlib import sha256
import sys
import uuid

from camera_transport import CameraError
from trigger_patch import FIRMWARE, OFFSET, ORIGINAL_FW, PATCHED_BYTES, STOCK_BYTES


PROGRAM = '/system/av-cam.bin'
ORIGINAL_COPY = '/log/.soundlab-avcam-original.bin'
# Full image digests with only one byte of the selector changed (02 23, 03 3b).
_PARTIAL = (
    '776dbea4b6a50667b7a0ebc1707669e564e55067faa60950c794f410e4cf18d7',
    'ccad99cbb9c23bc012f9325bccd8428d004351b2a3fa431e768c8c9dd7db69e4',
)


def _writer(offset):
    """Advance one shared descriptor, checking actual bytes read before writing."""
    blocks, tail = divmod(offset, 4096)
    return f'''zt_write() (
    test -f "$1" && test ! -L "$1" || exit 1
    exec 3<> "$1" || exit 1
    zt_blocks=$(/bin/busybox dd bs=4096 count={blocks} status=none <&3 | /bin/busybox wc -c)
    test "$zt_blocks" -eq {blocks * 4096} || exit 1
    zt_tail=$(/bin/busybox dd bs=1 count={tail} status=none <&3 | /bin/busybox wc -c)
    test "$zt_tail" -eq {tail} || exit 1
    /bin/busybox dd if="$2" bs=2 count=1 status=none >&3
)'''


_CHECK = '''zt_check() {
    zt_actual=''
    test -f "$1" && test ! -L "$1" || return 1
    zt_actual=$(/bin/busybox sha256sum "$1") || return 1
    test "$zt_actual" = "$2  $1"
}'''


def apply_selector(device, operation: str) -> None:
    """Install or restore the selector after the caller has verified its backups."""
    if operation == 'install':
        initial, final = ORIGINAL_FW, FIRMWARE
        old, new = STOCK_BYTES, PATCHED_BYTES
    elif operation == 'restore':
        initial, final = FIRMWARE, ORIGINAL_FW
        old, new = PATCHED_BYTES, STOCK_BYTES
    else:
        raise ValueError('操作仅支持 install 或 restore。')

    prefix = '/tmp_network/zve10tool-' + uuid.uuid4().hex
    source, inverse, scratch = (prefix + '-' + label for label in ('next', 'prev', 'probe'))
    device.command(
        'grep -q "^[^ ]* /tmp_network tmpfs rw[, ]" /proc/mounts && '
        f'test ! -e {source} && test ! -e {inverse} && test ! -e {scratch} && '
        f'test ! -L {source} && test ! -L {inverse} && test ! -L {scratch}')
    trial = 4096 + OFFSET % 4096
    sample = bytes(range(256)) * 32
    before = sample[:trial] + old + sample[trial + 2:]
    after = sample[:trial] + new + sample[trial + 2:]
    try:
        device.put_temp(source, new)
        device.put_temp(inverse, old)
        device.put_temp(scratch, before)
        for patch, expected in ((source, after), (inverse, before)):
            device.command(f'(\n{_writer(trial)}\nzt_write {scratch} {patch}\n)')
            if device.read_file(scratch, len(sample)) != expected:
                raise CameraError('内存中的双向快门指令写入测试失败，未修改拍照程序。')

        # Recheck everything on the device, then classify any interrupted
        # write by full digest. Never overwrite a different or unknown image.
        device.command(f'''(
{_CHECK}
{_writer(OFFSET)}
zt_check {source} {sha256(new).hexdigest()} || exit 70
zt_check {inverse} {sha256(old).hexdigest()} || exit 71
zt_check {ORIGINAL_COPY} {ORIGINAL_FW} || exit 72
zt_check {PROGRAM} {initial} || exit 73
zt_rc=0
zt_write {PROGRAM} {source} || zt_rc=74
sync || zt_rc=75
if zt_check {PROGRAM} {final}; then exit "$zt_rc"; fi
case "$zt_actual" in
    "{_PARTIAL[0]}  {PROGRAM}") zt_partial={_PARTIAL[0]} ;;
    "{_PARTIAL[1]}  {PROGRAM}") zt_partial={_PARTIAL[1]} ;;
    *) exit 76 ;;
esac
zt_check {inverse} {sha256(old).hexdigest()} || exit 77
zt_check {PROGRAM} "$zt_partial" || exit 76
zt_write {PROGRAM} {inverse} || exit 78
sync || exit 79
zt_check {PROGRAM} {initial} || exit 80
printf '\\nZVETOOL_SELECTOR_ROLLED_BACK\\n'
exit 81
)''')
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            device.command(f'rm -f {source} {inverse} {scratch}')
        except Exception:
            if not failed:
                raise
