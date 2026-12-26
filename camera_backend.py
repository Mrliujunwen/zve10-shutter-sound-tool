"""Verified sound/volume transactions for this patched ZV-E10 2.02.

Never writes main firmware, arbitrary camera paths, partitions, or RAM. Backups
and audit reports remain outside the executable. Success means saved/verified;
the GUI explicitly requires a physical restart before the new sound is live.
"""
import contextlib
import ctypes
import hashlib
import io
import json
from pathlib import Path
import re
import threading
import time
import uuid
from camera_transport import CameraError, UsbTransport

from trigger_patch import FIRMWARE, ORIGINAL_FW

FOCUS_SHA = 'f1c4189b27a8658d7fa1c827ffe267a3816ccc63db4affe4d08c02fef94a6e1e'
NATIVE_SHA = '957ae8939f66bff6fdc1810cf854dbed51306d34cf6c8838e944bb5ed78be3fd'
DIRECTORY = '/usr/share/avsystemsound/'
TARGETS = {2: DIRECTORY+'Dslr_Emnt_Shutter_Sha.bin', 3: DIRECTORY+'Dslr_Emnt_10FPS_Kasha.bin'}
UNITS = (0x2b0038, 0x2b002a)
LOCAL_LOCK = threading.Lock()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def valid_audio(data):
    if not data or len(data) > 24832 or len(data) % 64:
        raise CameraError('音效长度不合规，需要完整的短音效数据。')
    if any(h >> 4 not in (0, 1) or (h & 15) > 8 for h in data[::32]):
        raise CameraError('音效包含不支持的编码块。')


def parse_settings(blob):
    from backup_format import parse_backup
    result = parse_backup(blob)
    for unit in UNITS:
        p = result[unit]
        if p.attr != 8 or len(p.data) != 1 or p.data[0] > 7:
            raise CameraError('固件的音量属性与已验证版本不一致。')
    if result[0x2b0093].data != b'\0':
        raise CameraError('相机音量控制模式与已验证配置不一致。')
    return result


def compare_settings(before, after, levels):
    if set(before) != set(after):
        raise CameraError('相机设置项目发生意外变化。')
    expected = dict(zip(UNITS, levels))
    for unit, old in before.items():
        new = after[unit]
        data = bytes([expected[unit]]) if unit in expected else old.data
        if old.attr != new.attr or old.resetData != new.resetData or new.data != data:
            raise CameraError('检测到非预期的相机设置变化：' + hex(unit))


@contextlib.contextmanager
def exclusive():
    if not LOCAL_LOCK.acquire(blocking=False):
        raise CameraError('已有相机操作正在进行，请等待完成。')
    handle = None
    acquired = False
    kernel = None
    try:
        if hasattr(ctypes, 'WinDLL'):
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
            kernel.CreateMutexW.restype = ctypes.c_void_p
            kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel.CreateMutexW(None, False, 'Local\\ZVE10SoundToolCameraLock')
            if not handle:
                raise CameraError('无法创建相机操作锁。')
            acquired = kernel.WaitForSingleObject(handle, 0) in (0, 0x80)
            if not acquired:
                raise CameraError('另一个工具窗口正在使用相机。')
        yield
    finally:
        if handle:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
        LOCAL_LOCK.release()


def mount_mode(device):
    mounts = device.command('cat /proc/mounts')
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] == '/usr':
            if fields[0] != '/dev/nflasha15' or fields[2] != 'ext2':
                break
            if 'ro' in fields[3].split(','):
                return 'ro'
            if 'rw' in fields[3].split(','):
                return 'rw'
    raise CameraError('相机文件系统与已验证布局不同。')


def hash_guard(path, expected):
    return f'test "$(/bin/busybox sha256sum {path})" = "{expected}  {path}"'


def resource_transaction(nonce, before, desired):
    """Camera-side trap rolls back both files and returns /usr to ro.

    All new/old bytes are verified in RAM before this bounded transaction starts.
    Only constant paths and generated UUIDs enter the shell.
    """
    if not re.fullmatch('[a-f0-9]{32}', nonce) or set(before) != {2, 3} or set(desired) != {2, 3}:
        raise ValueError('Invalid internal resource transaction')
    for blob in (*before.values(), *desired.values()):
        valid_audio(blob)
    ram = lambda kind, label: f'/tmp_network/zve10tool-{nonce}-{label}{kind}'
    stage = lambda kind: DIRECTORY + f'.zve10tool-{nonce}-{kind}'
    lines = ['(', 'zt_started=0', 'zt_success=0', 'zt_rw=0', 'zt_cleanup() {',
             'zt_rc=$?', 'trap - 0', 'zt_rollback_ok=1',
             'if test "$zt_started" = 1 && test "$zt_success" != 1; then']
    for kind, target in TARGETS.items():
        lines += [f'cp {ram(kind,"old")} {stage(kind)} && chmod 644 {stage(kind)} && '
                  f'mv {stage(kind)} {target} || zt_rollback_ok=0']
    lines += ['sync']
    for kind, target in TARGETS.items():
        lines += [hash_guard(target, sha(before[kind])) + ' || zt_rollback_ok=0']
    lines += ['fi', 'if test "$zt_rw" = 1; then']
    for kind in TARGETS:
        lines += [f'rm -f {stage(kind)}']
    lines += ['sync', 'mount -o remount,ro /usr || zt_rc=91',
              'grep -q "^/dev/nflasha15 /usr ext2 ro[, ]" /proc/mounts || zt_rc=92', 'fi',
              'if test "$zt_success" = 1 && test "$zt_rc" = 0; then printf "\\nZVETOOL_COMMIT_OK\\n";',
              'elif test "$zt_started" = 1 && test "$zt_success" != 1 && test "$zt_rollback_ok" = 1 && test "$zt_rc" != 91 && test "$zt_rc" != 92; then printf "\\nZVETOOL_ROLLBACK_OK\\n";',
              'else printf "\\nZVETOOL_REVIEW_REQUIRED\\n"; fi',
              'test "$zt_rollback_ok" = 1 || zt_rc=93', 'exit "$zt_rc"', '}', 'trap zt_cleanup 0',
              hash_guard('/system/av-cam.bin', FIRMWARE) + ' || exit 70']
    for kind, target in TARGETS.items():
        lines += [hash_guard(target, sha(before[kind])) + ' || exit 71',
                  hash_guard(ram(kind, 'old'), sha(before[kind])) + ' || exit 72',
                  hash_guard(ram(kind, 'new'), sha(desired[kind])) + ' || exit 73',
                  f'test ! -e {stage(kind)} || exit 74']
    lines += ['zt_rw=1', 'mount -o remount,rw /usr || exit 75']
    for kind in TARGETS:
        lines += [f'cp {ram(kind,"new")} {stage(kind)} && chmod 644 {stage(kind)} || exit 76',
                  hash_guard(stage(kind), sha(desired[kind])) + ' || exit 77']
    lines += ['sync', 'zt_started=1']
    for kind, target in TARGETS.items():
        lines += [f'mv {stage(kind)} {target} || exit 78']
    lines += ['sync']
    for kind, target in TARGETS.items():
        lines += [hash_guard(target, sha(desired[kind])) + ' || exit 79']
    lines += ['zt_success=1', 'exit 0', ')']
    return '\n'.join(lines)


FRESHBOOT = '''(
test "$(cat /sys/power/image_dev)" = '*wbi4' || exit 70
zt_mode=$(cat /sys/power/image_mode)
case "$zt_mode" in 0|2) ;; *) exit 71 ;; esac
zt_rc=0
if test "$zt_mode" = 0; then printf '2' > /sys/power/image_mode || zt_rc=72; fi
if test "$zt_rc" = 0; then
  if test "$(cat /sys/power/image_mode)" = 2; then
    printf '1' > /sys/power/image_drop || zt_rc=73
  else zt_rc=74; fi
fi
printf '0' > /sys/power/image_mode || zt_rc=75
test "$(cat /sys/power/image_mode)" = 0 || zt_rc=76
exit "$zt_rc"
)'''


def refresh_snapshot(device, folder):
    """Invalidate the previous image and require a new kernel acknowledgment."""
    def drop_count(label):
        output = device.command('dmesg')
        (folder/f'dmesg-{label}.txt').write_text(output, encoding='utf-8')
        return sum(bool(re.match(r'^\[.*\]\s*dropped wbi\s*$', line.strip()))
                   for line in output.splitlines())

    before = drop_count('before')
    result = device.command(FRESHBOOT)
    (folder/'snapshot-control.txt').write_text(result, encoding='utf-8')
    if drop_count('after') != before + 1 or device.marked('cat /sys/power/image_mode') != '0':
        raise CameraError('文件已保存，但重启加载准备未确认，请保留日志并重新读取状态。')


class CameraService:
    def __init__(self, data_dir, log=None, transport=None):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log = log or (lambda message: None)
        self.transport = transport or UsbTransport()

    def _journal(self, operation):
        folder = self.data_dir / 'backups' / (time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
        folder.mkdir(parents=True, exist_ok=False)
        report = {'operation': operation, 'status': 'started', 'events': [], 'restart_verified': False}
        def record(event, **details):
            report['events'].append({'event': event, **details})
            (folder/'manifest.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        record('started')
        return folder, report, record

    def _state(self, device, folder, report, record, *, repair_mount=True):
        self.log('正在核对固件、音效和当前音量…')
        firmware = device.sha('/system/av-cam.bin')
        if firmware not in (FIRMWARE, ORIGINAL_FW):
            raise CameraError('此固件不在已验证范围内；工具只支持第一代 ZV-E10 2.02。')
        if mount_mode(device) != 'ro':
            if not repair_mount:
                raise CameraError('音效分区未以只读方式挂载，请先检查设备。')
            # No audio writes here: finish a previous interrupted writable mount.
            device.command('sync && mount -o remount,ro /usr')
            if mount_mode(device) != 'ro':
                raise CameraError('无法恢复音效分区只读状态。')
            record('previous_writable_mount_restored')
        blob = device.read_file('/setting/Backup.bin')
        (folder/'settings-before.bin').write_bytes(blob)
        properties = parse_settings(blob)
        levels = [properties[unit].data[0] for unit in UNITS]
        if device.get_volumes() != levels:
            raise CameraError('当前音量和保存的音量不一致，请重启后再读取。')
        audio = {}
        for kind, path in TARGETS.items():
            audio[kind] = device.read_file(path, 24832)
            valid_audio(audio[kind])
            (folder/f'before-{kind}.bin').write_bytes(audio[kind])
        focus_sha = device.sha(DIRECTORY+'Dslr_Emnt_FocusLock.bin')
        if focus_sha != FOCUS_SHA:
            raise CameraError('对焦提示音与已验证配置不同；请先检查。')
        report['before'] = {'firmware_sha256': firmware, 'settings_sha256': sha(blob),
                            'volumes': levels, 'audio_sha256': {str(k): sha(v) for k,v in audio.items()}}
        record('preimages_backed_up')
        return properties, audio, levels, firmware

    def inspect(self):
        with exclusive():
            folder, report, record = self._journal('inspect')
            try:
                with self.transport.session(self.log) as device:
                    properties, audio, levels, firmware = self._state(device, folder, report, record)
                    mode = device.marked('cat /sys/power/image_mode')
                report['status'] = 'read_verified'
                record('complete')
                ready = firmware == FIRMWARE
                return {'model': 'ZV-E10', 'firmware': '2.02', 'trigger_ready': ready,
                        'status': '已安装电子快门声音补丁' if ready else '原厂固件，尚未安装电子快门声音补丁',
                        'volumes': levels, 'sounds': [{'name': Path(TARGETS[k]).name, 'bytes': len(v), 'sha256': sha(v)} for k,v in audio.items()],
                        'requires_restart': mode == '0', 'report_dir': str(folder),
                        'message': ('读取完成。' if ready else '原厂程序。请先阅读 README 中的触发补丁安装说明。')
                                   + ('当前有待重启加载的设置。' if mode == '0' else '')}
            except Exception as exc:
                report['status'] = 'failed'
                record('error', error=repr(exc))
                raise CameraError(str(exc) + '\n记录：' + str(folder)) from exc

    def apply_audio(self, prepared, level):
        valid_audio(prepared.data)
        if sha(prepared.data) != prepared.sha256:
            raise CameraError('已准备的音效校验失败，请重新选择文件。')
        return self._change({2: prepared.data, 3: prepared.data}, [level, level], prepared.title)

    def set_volume(self, level):
        return self._change(None, [level, level], '仅修改音量')

    def restore_native(self, level):
        return self._change(None, [level, level], '恢复相机原始音效', native_from_camera=True)

    def restore_backup(self, directory):
        folder = Path(directory)
        meta = json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
        before = meta['before']
        if before['firmware_sha256'] != FIRMWARE:
            raise CameraError('这份备份不属于受支持的补丁版本。')
        settings = (folder/'settings-before.bin').read_bytes()
        if sha(settings) != before['settings_sha256']:
            raise CameraError('备份设置文件校验失败。')
        props = parse_settings(settings)
        audio = {k: (folder/f'before-{k}.bin').read_bytes() for k in TARGETS}
        for kind, data in audio.items():
            valid_audio(data)
            if sha(data) != before['audio_sha256'][str(kind)]:
                raise CameraError('备份音效文件校验失败。')
        return self._change(audio, [props[u].data[0] for u in UNITS], '恢复备份音效和音量')

    def _change(self, desired, levels, title, native_from_camera=False):
        if len(levels) != 2 or any(type(v) is not int or not 0 <= v <= 7 for v in levels):
            raise CameraError('音量必须是 0–7 的整数。')
        if desired is not None:
            if set(desired) != {2, 3}:
                raise ValueError('Two shutter resources required')
            for data in desired.values():
                valid_audio(data)
        with exclusive():
            folder, report, record = self._journal(title)
            changed_audio = False
            changed_volume = False
            snapshot_attempted = False
            before = None
            old_audio = None
            old_levels = None
            owned = []
            try:
                with self.transport.session(self.log) as device:
                    try:
                        before, old_audio, old_levels, firmware = self._state(device, folder, report, record)
                        if firmware != FIRMWARE:
                            raise CameraError('尚未安装触发补丁，无法写入音效。请先阅读 README 的安装说明。')
                        if device.marked('cat /sys/power/image_dev') != '*wbi4' or device.marked('cat /sys/power/image_mode') not in ('0', '2'):
                            raise CameraError('相机启动状态与已验证版本不同。')
                        if device.marked('cat /proc/ssboot/state') != 'idle':
                            raise CameraError('相机正在处理启动快照，请稍后再试。')
                        mounts = device.command('cat /proc/mounts')
                        if not re.search(r'^\S+ /tmp_network tmpfs ', mounts, re.M):
                            raise CameraError('相机临时存储不符合预期。')
                        if native_from_camera:
                            desired = {}
                            for kind in TARGETS:
                                original = device.read_file(DIRECTORY+f'.soundlab-kind{kind}-original.bin', 1216)
                                if len(original) != 1216 or sha(original) != NATIVE_SHA:
                                    raise CameraError('相机的原始音效备份缺失或校验不匹配，未执行恢复。')
                                desired[kind] = original
                        desired = old_audio if desired is None else desired
                        if desired != old_audio:
                            nonce = uuid.uuid4().hex
                            for kind in TARGETS:
                                for label, data in [('old', old_audio[kind]), ('new', desired[kind])]:
                                    path = f'/tmp_network/zve10tool-{nonce}-{label}{kind}'
                                    owned.append(path)
                                    device.put_temp(path, data)
                            self.log('正在替换音效并校验…')
                            changed_audio = True  # A lost acknowledgment can follow a completed transaction.
                            record('audio_transaction_started')
                            result = device.command(resource_transaction(nonce, old_audio, desired))
                            (folder/'audio-transaction.txt').write_text(result, encoding='utf-8')
                            if '\nZVETOOL_COMMIT_OK\n' not in result.replace('\r', ''):
                                raise CameraError('音效事务缺少完成确认。')
                            if mount_mode(device) != 'ro':
                                raise CameraError('音效分区没有恢复只读。')
                        if old_levels != levels:
                            self.log('正在保存音量…')
                            changed_volume = True
                            record('volume_write_started', levels=levels)
                            device.save_volumes(levels)
                            saved = device.read_file('/setting/Backup.bin')
                            (folder/'settings-after.bin').write_bytes(saved)
                            compare_settings(before, parse_settings(saved), levels)
                        else:
                            if device.sha('/setting/Backup.bin') != report['before']['settings_sha256']:
                                raise CameraError('保存的设置发生非预期变化。')
                        if device.get_volumes() != levels:
                            raise CameraError('最终音量校验失败。')
                        for kind, path in TARGETS.items():
                            actual = device.read_file(path, 24832)
                            (folder/f'after-{kind}.bin').write_bytes(actual)
                            if actual != desired[kind]:
                                raise CameraError('最终音效校验失败。')
                        if device.sha('/system/av-cam.bin') != FIRMWARE or device.sha(DIRECTORY+'Dslr_Emnt_FocusLock.bin') != FOCUS_SHA:
                            raise CameraError('原有触发程序或对焦音效发生变化。')
                        # Always refresh, including a requested re-apply of the current file.
                        # This also resolves a previously saved but not yet reloaded setting.
                        snapshot_attempted = True
                        record('snapshot_refresh_started')
                        refresh_snapshot(device, folder)
                        report['status'] = 'saved_verified_restart_required'
                        report['after'] = {'volumes': levels, 'audio_sha256': {str(k): sha(v) for k,v in desired.items()}}
                        record('verified', firmware_unchanged=True, focus_unchanged=True)
                    except Exception as exc:
                        record('operation_error', error=repr(exc))
                        if not snapshot_attempted and (changed_audio or changed_volume):
                            rollback_errors = []
                            if changed_volume:
                                try:
                                    device.save_volumes(old_levels)
                                    compare_settings(before, parse_settings(device.read_file('/setting/Backup.bin')), old_levels)
                                except Exception as failure:
                                    rollback_errors.append('volume: '+repr(failure))
                            if changed_audio:
                                try:
                                    current = {k: device.read_file(p, 24832) for k,p in TARGETS.items()}
                                    if any(current[k] not in (old_audio[k], desired[k]) for k in TARGETS):
                                        raise CameraError('当前文件包含无法归属的外部变化，保留原状供检查。')
                                    nonce = uuid.uuid4().hex
                                    for kind in TARGETS:
                                        for label, data in [('old', current[kind]), ('new', old_audio[kind])]:
                                            path = f'/tmp_network/zve10tool-{nonce}-{label}{kind}'
                                            owned.append(path)
                                            device.put_temp(path, data)
                                    device.command(resource_transaction(nonce, current, old_audio))
                                    if any(device.sha(p) != sha(old_audio[k]) for k,p in TARGETS.items()):
                                        raise CameraError('Rollback hash differs')
                                except Exception as failure:
                                    rollback_errors.append('audio: '+repr(failure))
                            report['rollback_errors'] = rollback_errors
                            record('rollback_finished', errors=rollback_errors)
                        raise
                    finally:
                        # This runs even if a transport error prevents ordinary cleanup.
                        try:
                            if mount_mode(device) == 'rw':
                                device.command('sync && mount -o remount,ro /usr')
                                if mount_mode(device) != 'ro':
                                    raise CameraError('只读恢复未确认。')
                            if owned:
                                device.command('rm -f ' + ' '.join(owned))
                        except Exception as cleanup:
                            record('cleanup_failed', error=repr(cleanup))
                            raise
                record('service_exit_completed')
                return {'message': '已保存并校验。请关机、拔 USB、取电池约 10 秒后重新开机，再用 A 模式和静音拍摄试听。',
                        'requires_restart': True, 'report_dir': str(folder), 'volumes': levels}
            except Exception as exc:
                report['status'] = 'failed_review_report'
                record('error', error=repr(exc))
                raise CameraError((str(exc) or '相机连接中断。') + '\n已保存备份和操作记录：' + str(folder)) from exc
