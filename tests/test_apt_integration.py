"""PVE updates must reapply the integration, never fail because of it, and never be blocked by the package."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / 'scripts/apt-integration.sh'


class AptIntegrationHookTests(unittest.TestCase):
    def run_hook(self, *, installed=True, cached=True, deb=False, locked=False, current=False, supported=True, repair_ok=True):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(folder)])
        bin_dir, library, source, log = folder / 'bin', folder / 'lib', folder / 'source', folder / 'calls.log'
        for path in (bin_dir, library, source / 'scripts/dctlib'):
            path.mkdir(parents=True)
        marker = folder / 'BetterDocker.pm'
        if installed:
            marker.write_text('')

        def script(path, body):
            path.write_text('#!/bin/bash\n' + body + '\n')
            path.chmod(0o755)

        script(bin_dir / 'dpkg-query', 'echo -n ' + ('installed' if deb else 'not-installed'))
        script(bin_dir / 'flock', 'exit ' + ('1' if locked else '0'))
        script(bin_dir / 'python3', f'echo "python3 $*" >> {log}; case "$1" in\n'
               f'  */patch.py) exit {0 if current else 1} ;;\n'
               f'  */requirements.py) exit {0 if supported else 1} ;;\n'
               'esac; exit 0')
        if cached:
            script(source / 'start.sh', f'echo "start.sh $* configure=$BETTERDOCKER_PACKAGE_CONFIGURE" >> {log}; exit {0 if repair_ok else 1}')
        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
                   BETTERDOCKER_CACHED_SOURCE=str(source), BETTERDOCKER_LIBRARY=str(library),
                   BETTERDOCKER_INSTALLED_MARKER=str(marker), BETTERDOCKER_INSTALL_LOCK=str(folder / 'lock'))
        result = subprocess.run(['bash', str(HOOK)], env=env, capture_output=True, text=True)
        return result, (log.read_text() if log.exists() else '')

    def test_repairs_after_pve_update_replaced_native_files(self):
        result, calls = self.run_hook()
        self.assertEqual(result.returncode, 0)
        self.assertIn('start.sh repair configure=1', calls)

    def test_skips_when_integration_is_current(self):
        result, calls = self.run_hook(current=True)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('start.sh', calls)

    def test_skips_when_not_installed_or_no_cached_release(self):
        for options in ({'installed': False}, {'cached': False}):
            result, calls = self.run_hook(**options)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(calls, '')

    def test_leaves_deb_installations_to_dpkg_triggers(self):
        result, calls = self.run_hook(deb=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, '')

    def test_skips_while_installer_holds_the_lock(self):
        result, calls = self.run_hook(locked=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, '')

    def test_unsupported_pve_warns_without_failing_apt(self):
        result, calls = self.run_hook(supported=False)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('start.sh', calls)
        self.assertIn('does not support this Proxmox VE version', result.stderr)
        self.assertIn('do not create VMs or CTs', result.stderr)

    def test_failed_repair_warns_without_failing_apt(self):
        result, calls = self.run_hook(repair_ok=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn('start.sh repair', calls)
        self.assertIn('start.sh repair', result.stderr)


class InstallationWiringTests(unittest.TestCase):
    def test_install_adds_hook_after_validation_and_uninstall_removes_it_first(self):
        source = (ROOT / 'start.sh').read_text()
        hook = source.index('/etc/apt/apt.conf.d/80betterdocker-integration <<')
        self.assertLess(source.index('PVE::CLI::dct->validate_method_schemas(1)'), hook)
        self.assertIn('DPkg::Post-Invoke', source)
        self.assertIn('/usr/local/lib/betterdocker/apt-integration.sh || true', source)
        uninstall = source.split('        check_uninstall\n', 1)[1]
        self.assertLess(uninstall.index('rm -f /etc/apt/apt.conf.d/80betterdocker-integration'),
                        uninstall.index('scripts/patch.py" remove'))


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.source = (ROOT / 'packaging/build-deb.sh').read_text()

    def test_pve_manager_has_no_upper_bound(self):
        depends = self.source.split('Depends: ', 1)[1].split('\n', 1)[0]
        pve = [part.strip() for part in depends.split(',') if part.strip().startswith('pve-manager')]
        self.assertEqual(pve, ['pve-manager (>= 9.2.21)'])

    def test_trigger_never_fails_the_pve_update(self):
        postinst = self.source.split("<<'POSTINST'\n", 1)[1].split('\nPOSTINST', 1)[0]
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(folder)])
        for supported, repair in ((False, True), (True, False), (True, True)):
            bin_dir = folder / f'bin-{supported}-{repair}'
            bin_dir.mkdir()
            for name, code in (('python3', 0 if supported else 1), ('bash', 0 if repair else 1)):
                (bin_dir / name).write_text(f'#!/bin/sh\nexit {code}\n')
                (bin_dir / name).chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + '/usr/bin:/bin')
            result = subprocess.run(['/bin/sh', '-c', postinst, 'postinst', 'triggered', '/usr/share/pve-manager'],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(bool(result.stderr), not (supported and repair))


if __name__ == '__main__':
    unittest.main()
