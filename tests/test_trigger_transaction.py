"""Exercise the selector scripts on synthetic files in an isolated local shell."""
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trigger_transaction as tx
from camera_transport import CameraError


BASH = Path('C:/Program Files/Git/bin/bash.exe')
if not BASH.is_file():
    BASH = Path(shutil.which('bash') or '/unavailable-bash')


def digest(data):
    return sha256(data).hexdigest()


class LocalDevice:
    def __init__(self, root):
        self.root = root
        for name in ('tmp_network', 'system', 'log', 'proc'):
            (root / name).mkdir()
        (root / 'proc/mounts').write_text('tmpfs /tmp_network tmpfs rw,relatime 0 0\n')
        self.fault = None
        self.started = False

    def path(self, name):
        return self.root / name.lstrip('/')

    def put_temp(self, name, data):
        with self.path(name).open('xb') as f:
            f.write(data)

    def read_file(self, name, limit):
        data = self.path(name).read_bytes()
        if self.fault == 'badtrial':
            return b'!'
        return data

    def command(self, script):
        live = 'zt_check()' in script
        if live:
            self.started = True
            if self.fault in ('next', 'prev'):
                next((self.root / 'tmp_network').glob('*-' + self.fault)).write_bytes(b'!')
        for directory in ('tmp_network', 'system', 'log', 'proc'):
            script = script.replace('/' + directory + '/', './' + directory + '/')
        script = script.replace('/bin/busybox ', '')
        # Normalize Git Bash's binary-mode marker and inject short writes.
        prefix = f'''fault={self.fault}
sync() {{ :; }}
sha256sum() {{
    s=$(command sha256sum -b "$1") || return 1
    printf '%s  %s\\n' "${{s%% *}}" "$1"
}}
dd() {{
    case "$1" in
        if=*-next)
            if test "{int(live)}" = 1; then
                case "$fault" in
                    partial) command dd "$1" bs=1 count=1 status=none; return 1 ;;
                    unknown) printf '!!'; return 1 ;;
                esac
            fi ;;
        bs=4096)
            if test "{int(live)}:$fault" = 1:shortread; then
                command dd bs=1 count=1 status=none
                return 0
            fi ;;
    esac
    command dd "$@"
}}
'''
        proc = subprocess.run([str(BASH), '--noprofile', '--norc', '-s'], cwd=self.root,
                              input=prefix + script, text=True, capture_output=True, timeout=15)
        if proc.returncode:
            raise CameraError(f'rc={proc.returncode} {proc.stdout} {proc.stderr}')
        return proc.stdout


@unittest.skipUnless(BASH.is_file(), 'A local Bash executable is required')
class SelectorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.device = LocalDevice(Path(temp.name))
        self.program = self.device.path(tx.PROGRAM)
        self.backup = self.device.path(tx.ORIGINAL_COPY)
        offset = 8192 + 488

        def image(pair):
            return bytes(offset) + pair + bytes(137)

        self.stock = image(tx.STOCK_BYTES)
        self.changed = image(tx.PATCHED_BYTES)
        self.unknown = image(b'!!')
        self.program.write_bytes(self.stock)
        self.backup.write_bytes(self.stock)
        override = patch.multiple(tx, OFFSET=offset, ORIGINAL_FW=digest(self.stock),
                                  FIRMWARE=digest(self.changed),
                                  _PARTIAL=(digest(image(b'\x02\x23')), digest(image(b'\x03\x3b'))))
        override.start()
        self.addCleanup(override.stop)

    def tearDown(self):
        self.assertEqual(list((self.device.root / 'tmp_network').iterdir()), [])

    def test_install_and_restore_are_exact(self):
        tx.apply_selector(self.device, 'install')
        self.assertEqual(self.program.read_bytes(), self.changed)
        tx.apply_selector(self.device, 'restore')
        self.assertEqual(self.program.read_bytes(), self.stock)
        self.assertEqual(self.backup.read_bytes(), self.stock)

    def test_partial_write_rolls_back_both_directions_and_reports_failure(self):
        self.device.fault = 'partial'
        for operation, initial in (('install', self.stock), ('restore', self.changed)):
            with self.subTest(operation=operation):
                self.program.write_bytes(initial)
                with self.assertRaisesRegex(CameraError, 'ZVETOOL_SELECTOR_ROLLED_BACK'):
                    tx.apply_selector(self.device, operation)
                self.assertEqual(self.program.read_bytes(), initial)

    def test_unknown_result_never_overwritten(self):
        self.device.fault = 'unknown'
        with self.assertRaisesRegex(CameraError, 'rc=76'):
            tx.apply_selector(self.device, 'install')
        self.assertEqual(self.program.read_bytes(), self.unknown)

    def test_short_read_aborts_before_writing(self):
        self.device.fault = 'shortread'
        with self.assertRaisesRegex(CameraError, 'rc=76'):
            tx.apply_selector(self.device, 'install')
        self.assertEqual(self.program.read_bytes(), self.stock)

    def test_preflight_failure_skips_program(self):
        self.device.fault = 'badtrial'
        with self.assertRaises(CameraError):
            tx.apply_selector(self.device, 'install')
        self.assertFalse(self.device.started)
        self.assertEqual(self.program.read_bytes(), self.stock)

    def test_unexpected_state_stops_before_mutation(self):
        for fault, code in (('next', 70), ('prev', 71), ('backup', 72), ('program', 73)):
            with self.subTest(fault=fault):
                self.device.fault = fault
                self.backup.write_bytes(self.unknown if fault == 'backup' else self.stock)
                preimage = self.unknown if fault == 'program' else self.stock
                self.program.write_bytes(preimage)
                with self.assertRaisesRegex(CameraError, f'rc={code}'):
                    tx.apply_selector(self.device, 'install')
                self.assertEqual(self.program.read_bytes(), preimage)

    def test_unknown_operation_refused_before_io(self):
        with self.assertRaises(ValueError):
            tx.apply_selector(None, 'upgrade')


if __name__ == '__main__':
    unittest.main()
