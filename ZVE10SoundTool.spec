# Single-file Windows GUI build. Explicit data allowlist excludes camera backups,
# settings snapshots, full firmware images, research dumps and test results.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

project = Path(SPECPATH)
usb_data, usb_binaries, usb_imports = collect_all('libusb_package')

datas = [(str(project / 'assets' / name), 'assets') for name in (
    'native-shutter.bin', 'c2-recorded-shutter.bin', 'synthetic-demo.wav', 'source_manifest.json')
    if (project / 'assets' / name).is_file()]
datas += [(str(project / 'licenses'), 'licenses'), (str(project / 'README.md'), '.')]
datas += [(str(project / name), '.') for name in ('LICENSE', 'NOTICE.md') if (project / name).is_file()]
datas += usb_data
hiddenimports = [
    'app', 'audio_codec', 'camera_backend', 'camera_transport',
    'tkinter', 'tkinter.ttk', 'tkinter.filedialog', 'tkinter.scrolledtext',
    'winsound', 'usb.core', 'usb.util', 'usb.backend.libusb1',
    'usb_pipes', 'service_protocol', 'msc_transport', 'backup_format',
] + usb_imports

a = Analysis(
    [str(project / 'launcher.py')], pathex=[str(project)],
    binaries=usb_binaries, datas=datas,
    hiddenimports=hiddenimports, hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['pmca', 'Cryptodome', 'Crypto', 'numpy', 'scipy', 'matplotlib', 'pytest', 'IPython'],
    noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name='ZVE10SoundTool', debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False, disable_windowed_traceback=False,
    argv_emulation=False, target_arch=None, codesign_identity=None, entitlements_file=None,
)
