"""GUI entry point and explicit diagnostic modes for the packaged Windows app.

--self-test and --ui-self-test never enumerate USB. Only --inspect or a user
action in the normal GUI can open a camera session.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import traceback
import uuid
import wave


def write_report(path: Path, report: dict) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def offline_usb_guard():
    """Fail immediately if a diagnostic accidentally requests USB discovery."""
    import usb.core
    import libusb_package
    import camera_transport

    def denied(*args, **kwargs):
        raise AssertionError('Offline self-test attempted USB enumeration or a camera session')

    targets = [(usb.core, 'find'), (libusb_package, 'find'),
               (camera_transport, 'probe'), (camera_transport.UsbTransport, 'session')]
    originals = [(owner, name, getattr(owner, name)) for owner, name in targets]
    try:
        for owner, name, _ in originals:
            setattr(owner, name, denied)
        yield
    finally:
        for owner, name, original in originals:
            setattr(owner, name, original)


def offline_self_test() -> dict:
    import tkinter as tk
    import audio_codec
    import camera_backend
    import camera_transport
    from backup_format import parse_backup
    from service_protocol import ServiceLink
    from msc_transport import verify_camera
    from usb_pipes import UsbPipes

    with offline_usb_guard():
        interpreter = tk.Tcl()  # Tcl interpreter only; no visible Tk window.
        tcl_version = str(interpreter.call('info', 'patchlevel'))
        # Loading the bundled libusb DLL is permitted here; prepare() neither
        # probes devices nor opens a USB handle. The guard blocks both routes.
        camera_transport.prepare()
        assets = [audio_codec.prepare_demo_builtin()]
        missing_optional = []
        for name, prepare in (
                ('native-shutter.bin', audio_codec.prepare_native_builtin),
                ('c2-recorded-shutter.bin', audio_codec.prepare_recorded_builtin)):
            if audio_codec.asset_available(name):
                assets.append(prepare())
            else:
                missing_optional.append(name)
        with tempfile.TemporaryDirectory(prefix='zve10-offline-') as folder:
            source = Path(folder) / '离线测试.wav'
            with wave.open(str(source), 'wb') as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(48000)
                output.writeframes(struct.pack('<hh', 4096, -2048) * 2400)
            prepared = audio_codec.prepare_audio(source)
        with wave.open(io.BytesIO(prepared.preview_wav), 'rb') as preview:
            assert (preview.getnchannels(), preview.getsampwidth(), preview.getframerate()) == (1, 2, 24000)
            assert preview.getnframes() == 1200
        assert prepared.duration_seconds == 0.05
        assert all(header < 16 for header in prepared.data[::32])
        assert all(value is not None for value in (camera_backend.CameraService,
                   parse_backup, ServiceLink, verify_camera, UsbPipes))
        return {
            'camera_access': False, 'usb_enumeration': False, 'visible_window_created': False,
            'tcl_version': tcl_version, 'libusb_dll_loaded': True,
            'camera_dependencies_imported': True,
            'assets': [{'title': item.title, 'bytes': len(item.data), 'sha256': item.sha256}
                       for item in assets],
            'optional_assets_not_present': missing_optional,
            'synthetic_wav': {'source_rate': 48000, 'channels': 2,
                              'output_rate': 24000, 'seconds': prepared.duration_seconds,
                              'encoded_bytes': len(prepared.data)},
        }


def offline_ui_test() -> dict:
    import tkinter as tk
    import app
    import audio_codec

    class FakeService:
        def __init__(self):
            self.calls = []

        def inspect(self):
            self.calls.append('inspect')
            return {'model': 'ZV-E10（离线测试）', 'firmware': '2.02', 'trigger_ready': True,
                    'volumes': [7, 7], 'sounds': [], 'requires_restart': False,
                    'message': '离线模拟读取完成'}

        def set_volume(self, level):
            self.calls.append(('volume', level))
            return {'message': '离线模拟音量完成', 'requires_restart': False}

        def apply_audio(self, prepared, level):
            self.calls.append(('apply', prepared.sha256, level))
            return {'message': '离线模拟音效完成', 'requires_restart': True}

        def restore_native(self, level):
            raise AssertionError('Unexpected restore action in UI self-test')

    with offline_usb_guard(), tempfile.TemporaryDirectory(prefix='zve10-ui-') as folder:
        root = tk.Tk()
        root.withdraw()
        window = None
        service = FakeService()
        try:
            window = app.create_window(root=root, data_dir=Path(folder), service=service,
                                       audio_module=audio_codec)
            root.update_idletasks()
            assert root.state() == 'withdrawn'
            assert service.calls == []

            def complete(action):
                action()
                deadline = time.monotonic() + 5
                while window.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                root.update()
                if window.busy:
                    raise AssertionError('Offline GUI action did not complete')
                assert root.state() == 'withdrawn'

            complete(window._inspect)
            assert window.can_write
            window.level_var.set(3)
            complete(window._set_volume)
            # Exercise a public, original asset instead of depending on any
            # optional Sony resource or third-party microphone recording.
            demo = audio_codec.prepare_demo_builtin()
            window.path_var.set(str(audio_codec.asset_path('synthetic-demo.wav')))
            complete(window._apply)
            assert not window.can_write
            assert service.calls == ['inspect', ('volume', 3), ('apply', demo.sha256, 3)]
            return {'camera_access': False, 'usb_enumeration': False,
                    'visible_window_created': False, 'hidden_tk_window_created': True,
                    'fake_service_calls': service.calls, 'restart_state_checked': True}
        finally:
            if window is not None:
                window.closed = True
                window.worker.close()
            root.destroy()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='ZV-E10 快门声音工具')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--self-test', action='store_true', help='纯离线音频及依赖自检')
    group.add_argument('--ui-self-test', action='store_true', help='隐藏窗口和模拟相机自检')
    group.add_argument('--inspect', action='store_true', help='显式读取连接的相机状态')
    parser.add_argument('--output', type=Path, help='诊断 JSON 保存路径')
    parser.add_argument('--data-dir', type=Path, help='相机操作备份和日志目录')
    args = parser.parse_args(argv)
    diagnostic = args.self_test or args.ui_self_test or args.inspect
    if diagnostic and args.output is None:
        parser.error('诊断模式需要 --output PATH')
    if not diagnostic:
        if args.output is not None:
            parser.error('--output 仅用于诊断模式')
        import app
        if args.data_dir is None:
            app.main()
        else:
            window = app.create_window(data_dir=args.data_dir.expanduser().resolve())
            window.root.mainloop()
        return 0
    mode = 'self-test' if args.self_test else 'ui-self-test' if args.ui_self_test else 'inspect'
    report = {'schema': 'zve10-sound-tool-diagnostic/1', 'mode': mode,
              'timestamp_utc': datetime.now(timezone.utc).isoformat(),
              'python': sys.version, 'frozen': bool(getattr(sys, 'frozen', False)), 'status': 'started'}
    exit_code = 0
    try:
        if args.self_test:
            report.update(offline_self_test())
        elif args.ui_self_test:
            report.update(offline_ui_test())
        else:
            import app
            from camera_backend import CameraService
            folder = args.data_dir.expanduser().resolve() if args.data_dir else app.default_data_dir()
            messages = []
            report.update(camera_access=True, data_dir=str(folder), log=messages)
            report['result'] = CameraService(folder, log=messages.append).inspect()
        report['status'] = 'passed'
    except Exception as exc:
        report.update(status='failed', error=str(exc), traceback=traceback.format_exc())
        exit_code = 1
    write_report(args.output, report)
    if sys.stdout is not None:
        print(json.dumps({'status': report['status'], 'mode': mode, 'output': str(args.output)}, ensure_ascii=False))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
