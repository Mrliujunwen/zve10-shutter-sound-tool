"""Run generated camera transactions in an isolated local shell filesystem.

No USB, UI, mount, or camera access occurs. Only mount/sync and an injected mv
failure are simulated; hash checks, copies, renames, traps and exit codes execute
in the real shell. Git Bash exercises POSIX behavior, not the camera's exact ash.
"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import camera_backend as backend


BASH = Path('C:/Program Files/Git/bin/bash.exe')
if not BASH.is_file():
    BASH = Path(shutil.which('bash') or '/unavailable-bash')


def sample(byte):
    return (b'\0' + bytes([byte]) * 31) * 2


@unittest.skipUnless(BASH.is_file(), 'A local Bash executable is required')
class ShellTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='zve10-shell-check-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ('device/usr/share/avsystemsound', 'device/tmp_network',
                          'device/system', 'device/proc'):
            (self.root / directory).mkdir(parents=True)
        self.before = {2: sample(2), 3: sample(3)}
        self.desired = {2: sample(4), 3: sample(5)}
        self.nonce = '1234567890abcdef' * 2
        firmware = b'isolated simulated firmware'
        (self.root / 'device/system/av-cam.bin').write_bytes(firmware)
        self.firmware_sha = backend.sha(firmware)
        self.mounts = self.root / 'device/proc/mounts'
        self.mounts.write_text('/dev/nflasha15 /usr ext2 ro,relatime 0 0\n')
        self.targets = {}
        for kind, remote in backend.TARGETS.items():
            target = self.root / 'device/usr/share/avsystemsound' / Path(remote).name
            target.write_bytes(self.before[kind])
            self.targets[kind] = target
            for label, values in (('old', self.before), ('new', self.desired)):
                self.ram(kind, label).write_bytes(values[kind])

    def ram(self, kind, label):
        return self.root / f'device/tmp_network/zve10tool-{self.nonce}-{label}{kind}'

    def script(self, *, fail_mv=0, fail_ro=False):
        transaction = backend.resource_transaction(self.nonce, self.before, self.desired)
        transaction = transaction.replace('/bin/busybox sha256sum', 'zt_sha256sum')
        for remote, local in ((backend.DIRECTORY, './device/usr/share/avsystemsound/'),
                              ('/tmp_network/', './device/tmp_network/'),
                              ('/system/av-cam.bin', './device/system/av-cam.bin'),
                              ('/proc/mounts', './device/proc/mounts')):
            transaction = transaction.replace(remote, local)
        transaction = transaction.replace(backend.FIRMWARE, self.firmware_sha)
        # Never call the host mount/sync, even if the generated transaction changes.
        prefix = f'''zt_mv_count=0
zt_fail_mv={fail_mv}
zt_fail_ro={int(fail_ro)}
zt_sha256sum() {{
  zt_sim_sum=$(command sha256sum -b "$1") || return
  printf '%s  %s\\n' "${{zt_sim_sum%% *}}" "$1"
}}
mount() {{
  case "$2" in
    remount,rw) zt_sim_mode=rw ;;
    remount,ro) test "$zt_fail_ro" = 0 || return 1; zt_sim_mode=ro ;;
    *) return 99 ;;
  esac
  printf '/dev/nflasha15 /usr ext2 %s,relatime 0 0\\n' "$zt_sim_mode" > ./device/proc/mounts
}}
sync() {{ :; }}
mv() {{
  zt_mv_count=$((zt_mv_count + 1))
  test "$zt_mv_count" != "$zt_fail_mv" || return 1
  command mv "$@"
}}
'''
        return prefix + transaction

    def run_script(self, **kwargs):
        script = self.script(**kwargs)
        syntax = subprocess.run([str(BASH), '--noprofile', '--norc', '-n'], input=script,
                                text=True, capture_output=True, cwd=self.root, timeout=10)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        return subprocess.run([str(BASH), '--noprofile', '--norc', '-s'], input=script,
                              text=True, capture_output=True, cwd=self.root, timeout=15)

    def assert_files(self, expected):
        for kind, data in expected.items():
            self.assertEqual(self.targets[kind].read_bytes(), data)
        self.assertFalse(list((self.root / 'device/usr/share/avsystemsound').glob('.zve10tool-*')))

    def test_commit_verifies_both_files_and_restores_readonly(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('ZVETOOL_COMMIT_OK', result.stdout)
        self.assertNotIn('ZVETOOL_ROLLBACK_OK', result.stdout)
        self.assert_files(self.desired)
        self.assertIn(' ext2 ro,', self.mounts.read_text())

    def test_second_rename_failure_restores_pair_and_preserves_failure_code(self):
        result = self.run_script(fail_mv=2)
        self.assertEqual(result.returncode, 78, result.stdout + result.stderr)
        self.assertIn('ZVETOOL_ROLLBACK_OK', result.stdout)
        self.assertNotIn('ZVETOOL_COMMIT_OK', result.stdout)
        self.assert_files(self.before)
        self.assertIn(' ext2 ro,', self.mounts.read_text())

    def test_readonly_failure_never_claims_commit_or_rollback(self):
        result = self.run_script(fail_ro=True)
        self.assertIn(result.returncode, (91, 92), result.stdout + result.stderr)
        self.assertIn('ZVETOOL_REVIEW_REQUIRED', result.stdout)
        self.assertNotIn('ZVETOOL_COMMIT_OK', result.stdout)
        self.assertNotIn('ZVETOOL_ROLLBACK_OK', result.stdout)
        self.assert_files(self.desired)
        self.assertIn(' ext2 rw,', self.mounts.read_text())

    def test_invalid_uploaded_bytes_leave_originals_and_readonly_unchanged(self):
        self.ram(3, 'new').write_bytes(sample(8))
        result = self.run_script()
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
        self.assertNotIn('ZVETOOL_COMMIT_OK', result.stdout)
        self.assert_files(self.before)
        self.assertIn(' ext2 ro,', self.mounts.read_text())

    def test_preimage_mismatch_does_not_overwrite_unexpected_file(self):
        changed = sample(9)
        self.targets[2].write_bytes(changed)
        result = self.run_script()
        self.assertEqual(result.returncode, 71, result.stdout + result.stderr)
        self.assertNotIn('ZVETOOL_COMMIT_OK', result.stdout)
        self.assert_files({2: changed, 3: self.before[3]})
        self.assertIn(' ext2 ro,', self.mounts.read_text())


if __name__ == '__main__':
    unittest.main()
