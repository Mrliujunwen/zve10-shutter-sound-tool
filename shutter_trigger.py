"""Explicit, experimental camera-side install/restore for ZV-E10 2.02.

The default action checks the selected direction and saves a local backup.
Audio and level changes remain separate operations in the sound manager.
"""
import argparse
import os
from pathlib import Path
import sys

import camera_backend as cam
import trigger_patch as patch
from native_backups import ensure_native_backups
from trigger_backup import ensure_program_backup
from trigger_transaction import apply_selector, ORIGINAL_COPY, PROGRAM


def _layout(device):
    mounts = [line.split() for line in device.command('cat /proc/mounts').splitlines()]
    for path, source, fs, mode in (
            ('/system', '/dev/nflasha3', 'vfat', 'rw'),
            ('/log', '/dev/nflasha11', 'vfat', 'rw'),
            ('/usr', '/dev/nflasha15', 'ext2', 'ro'),
            ('/tmp_network', None, 'tmpfs', 'rw')):
        rows = [r for r in mounts if len(r) >= 4 and r[1] == path]
        if (len(rows) != 1 or (source and rows[0][0] != source) or
                rows[0][2] != fs or rows[0][3].split(',')[0] != mode):
            raise cam.CameraError(f'挂载状态不符合预期，已停止操作 {path}')
    if (device.marked('cat /sys/power/image_dev') != '*wbi4' or
            device.marked('cat /sys/power/image_mode') != '2' or
            device.marked('cat /proc/ssboot/state') != 'idle'):
        raise cam.CameraError('启动状态不符合要求。若上一操作提示重启，请先完成冷启动。')


def _local_backup(device, folder, operation):
    data = device.read_file(PROGRAM, patch.SIZE)
    result = patch.transform(data, operation)
    path = folder / 'av-cam-before.bin'
    with path.open('xb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if path.read_bytes() != data:
        raise cam.CameraError('电脑端拍照程序备份读回不一致。')
    return cam.sha(result)


def _verify(device, program_hash, settings_hash):
    _layout(device)
    if device.sha(PROGRAM) != program_hash or device.sha(ORIGINAL_COPY) != cam.ORIGINAL_FW:
        raise cam.CameraError('拍照程序或机内原件的校验值不符。')
    if any(device.sha(path) != cam.NATIVE_SHA for path in cam.TARGETS.values()):
        raise cam.CameraError('快门音效发生变化。')
    if device.sha(cam.DIRECTORY + 'Dslr_Emnt_FocusLock.bin') != cam.FOCUS_SHA:
        raise cam.CameraError('对焦音效发生变化。')
    if device.sha('/setting/Backup.bin') != settings_hash or device.get_volumes() != [0, 0]:
        raise cam.CameraError('相机设置或音量发生变化。')


def run(service: cam.CameraService, operation: str, *, commit: bool = False) -> dict:
    if operation not in ('install', 'restore') or type(commit) is not bool:
        raise ValueError('操作仅支持 install 或 restore，commit 必须为布尔值。')
    expected = cam.ORIGINAL_FW if operation == 'install' else cam.FIRMWARE
    with cam.exclusive():
        folder, report, record = service._journal('trigger_' + operation)
        report.update(commit=commit, report_dir=str(folder), program_write_attempted=False)
        try:
            with service.transport.session(service.log) as device:
                _layout(device)
                _, audio, levels, firmware = service._state(
                    device, folder, report, record, repair_mount=False)
                if firmware != expected:
                    raise cam.CameraError('当前程序与操作方向不符。请检查补丁是否已安装。')
                if levels != [0, 0] or any(len(v) != 1216 or cam.sha(v) != cam.NATIVE_SHA
                                            for v in audio.values()):
                    raise cam.CameraError('要求两份原厂快门音效且两项音量均为 0。卸载前请先在界面中恢复原厂音并设为 0，再冷启动。')
                if operation == 'restore' and device.sha(ORIGINAL_COPY) != cam.ORIGINAL_FW:
                    raise cam.CameraError('卸载要求相机内保留有效的原始拍照程序备份。')
                service.log('正在完整备份拍照程序并离线校验，请保持相机连接…')
                destination = _local_backup(device, folder, operation)
                record('local_program_verified', output_sha256=destination)
                if commit:
                    _layout(device)
                    service.log('正在核对机内原始程序与音效备份…')
                    ensure_program_backup(device, operation)
                    if operation == 'install':
                        ensure_native_backups(device)
                    settings = report['before']['settings_sha256']
                    _verify(device, expected, settings)
                    report['program_write_attempted'] = True
                    record('selector_transaction_started')
                    service.log('正在切换快门声音触发指令，请勿断电…')
                    apply_selector(device, operation)
                    _verify(device, destination, settings)
                    record('program_verified', firmware_sha256=destination)
                    record('snapshot_refresh_started')
                    cam.refresh_snapshot(device, folder)
                    record('snapshot_refresh_verified')
            report['status'] = 'saved_verified_restart_required' if commit else 'check_passed'
            record('service_exit_completed')
            return report
        except Exception as exc:
            report['status'] = 'failed_review_report'
            record('error', error=repr(exc))
            warning = '程序写入结果需要复核，请勿盲目重试或断电。\n' if report['program_write_attempted'] else ''
            raise cam.CameraError(f'{warning}{exc}\n备份与日志保存在 {folder}') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='第一代 ZV-E10 2.02 电子快门声音触发补丁。默认连接相机预检并备份到电脑。')
    parser.add_argument('operation', choices=('install', 'restore'), help='install 安装，restore 卸载')
    parser.add_argument('--commit', action='store_true',
                        help='实际修改拍照程序。断电或中断可能导致相机无法启动。')
    args = parser.parse_args(argv)
    home = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
    try:
        result = run(cam.CameraService(home / 'ZVE10SoundTool', print), args.operation, commit=args.commit)
    except (OSError, cam.CameraError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print('备份与日志保存在', result['report_dir'])
    if args.commit:
        print('拍照程序已写入并校验。关机，等屏幕熄灭，拔 USB，取出电池约 10 秒后装回开机。')
        if args.operation == 'install':
            print('当前快门音量为 0。重连后用图形界面选择声音和音量并写入，再按提示冷启动试听。')
    else:
        print('版本与本地转换预检通过，未修改机内文件。机内备份、容量及写入测试在提交时检查。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
