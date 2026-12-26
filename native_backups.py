"""Preserve the two factory sounds before first installing the shutter trigger.

An interrupted run may leave one valid backup. Retrying only fills missing
slots. Each copy is verified before publication and never replaces a file.
The caller owns the camera session and the application-wide lock.
"""
import camera_backend as _camera

__all__ = ['ensure_native_backups']

_SIZE = 1216
_BACKUPS = {k: _camera.DIRECTORY + f'.soundlab-kind{k}-original.bin' for k in (2, 3)}


def _transaction():
    # BusyBox link takes exactly two names and fails if the destination exists,
    # even if a symlink or directory appeared after the initial checks.
    return f'''(
src2={_camera.TARGETS[2]}
src3={_camera.TARGETS[3]}
dst2={_BACKUPS[2]}
dst3={_BACKUPS[3]}
dir={_camera.DIRECTORY.rstrip('/')}
stage=''
native() {{
  test ! -L "$1" && test -f "$1" &&
  test "$(/bin/busybox wc -c < "$1")" -eq {_SIZE} &&
  test "$(/bin/busybox sha256sum "$1")" = "{_camera.NATIVE_SHA}  $1"
}}
missing() {{ test ! -L "$1" && test ! -e "$1"; }}
readonly_usr() {{ grep -q '^/dev/nflasha15 /usr ext2 ro[, ]' /proc/mounts; }}
finish() {{
  rc=$?
  trap - 0
  if test -n "$stage"; then rm -f "$stage" || rc=89; fi
  sync || rc=90
  mount -o remount,ro /usr || rc=91
  readonly_usr || rc=92
  exit "$rc"
}}
preserve() {{
  if ! missing "$2"; then native "$2"; return; fi
  native "$1" || return 1
  stage=$(/bin/busybox mktemp "$dir/.zve10tool-native-XXXXXX") || return 1
  cat "$1" > "$stage" && native "$stage" || return 1
  /bin/busybox link "$stage" "$2" || return 1
  rm -f "$stage" || return 1
  stage=''
  native "$2"
}}
readonly_usr || exit 60
test ! -L /system/av-cam.bin && {_camera.hash_guard('/system/av-cam.bin', _camera.ORIGINAL_FW)} || exit 61
for parent in /usr /usr/share "$dir"; do
  test ! -L "$parent" && test -d "$parent" || exit 62
done
native "$src2" && native "$src3" || exit 63
missing "$dst2" || native "$dst2" || exit 64
missing "$dst3" || native "$dst3" || exit 65
if missing "$dst2" || missing "$dst3"; then
  trap finish 0
  mount -o remount,rw /usr || exit 66
  grep -q '^/dev/nflasha15 /usr ext2 rw[, ]' /proc/mounts || exit 67
  preserve "$src2" "$dst2" || exit 68
  preserve "$src3" "$dst3" || exit 69
fi
native "$src2" && native "$src3" && native "$dst2" && native "$dst3" || exit 70
exit 0
)'''


def ensure_native_backups(device):
    """Check or create original sounds on stock 2.02, raising on uncertainty."""
    if _camera.mount_mode(device) != 'ro':
        raise _camera.CameraError('备份前音效分区必须为只读。')
    try:
        device.command(_transaction())
    finally:
        # The shell trap is the primary cleanup. Retry if its remount failed,
        # but never turn an incomplete transaction into a reported success.
        if _camera.mount_mode(device) != 'ro':
            device.command('sync; mount -o remount,ro /usr')
            if _camera.mount_mode(device) != 'ro':
                raise _camera.CameraError('备份后音效分区未恢复只读。')
            raise _camera.CameraError('音效分区已补救恢复只读，请重新检查原厂备份。')
    for path in _BACKUPS.values():
        data = device.read_file(path, _SIZE)
        if len(data) != _SIZE or _camera.sha(data) != _camera.NATIVE_SHA:
            raise _camera.CameraError('原厂音效备份读回校验失败。')
