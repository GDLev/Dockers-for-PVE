"""PVE updates must reapply the integration, never fail because of it, and stop before an unsupported PVE while DCTs exist."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import importlib.util

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / 'scripts/apt-integration.sh'
GUARD_SPEC = importlib.util.spec_from_file_location('apt_guard', ROOT / 'scripts/apt-guard.py')
guard = importlib.util.module_from_spec(GUARD_SPEC)
GUARD_SPEC.loader.exec_module(guard)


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
        # The hook ignores the environment; test a copy with the paths substituted.
        hook = HOOK.read_text()
        for production, test in (('/var/lib/betterdocker/installer/source', source), ('/usr/local/lib/betterdocker', library),
                                 ('/usr/share/perl5/PVE/API2/BetterDocker.pm', marker), ('/run/lock/betterdocker-install.lock', folder / 'lock')):
            self.assertIn('=' + production + '\n', hook)
            hook = hook.replace('=' + production + '\n', '=' + str(test) + '\n')
        (folder / 'hook.sh').write_text(hook)
        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH'])
        result = subprocess.run(['bash', str(folder / 'hook.sh')], env=env, capture_output=True, text=True)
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

    def test_ignores_environment_overrides(self):
        source = HOOK.read_text()
        self.assertNotIn('${BETTERDOCKER_', source)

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


class AptGuardTests(unittest.TestCase):
    def protocol(self, *packages):
        return ['VERSION 2', 'APT::Architecture=amd64', 'DPkg::Pre-Install-Pkgs::=/usr/local/lib/betterdocker/apt-guard.py', '', *packages]

    def run_guard(self, lines, *, dcts, override=False, mounted=True):
        def check_uninstall():
            if dcts:
                raise ValueError('DCTs exist')
        env = {'BETTERDOCKER_ALLOW_UNSUPPORTED_PVE': '1'} if override else {}
        with mock.patch('sys.stdin') as stdin, mock.patch('dctlib.integration.check_uninstall', check_uninstall), \
                mock.patch.object(guard.os.path, 'ismount', lambda path: mounted and path == '/etc/pve'), \
                mock.patch.dict(os.environ, env, clear=False), mock.patch('sys.stderr') as stderr:
            if not override:
                os.environ.pop('BETTERDOCKER_ALLOW_UNSUPPORTED_PVE', None)
            stdin.read.return_value = '\n'.join(lines) + '\n'
            code = guard.main()
        return code, ''.join(call.args[0] for call in stderr.write.call_args_list)

    def test_parses_planned_pve_manager_version(self):
        lines = self.protocol('libc6 2.41-1 < 2.41-2 /var/cache/apt/archives/libc6.deb',
                              'pve-manager 9.3.1 < 9.4.0 /var/cache/apt/archives/pve-manager_9.4.0_amd64.deb')
        self.assertEqual(guard.planned_pve_manager(lines), '9.4.0')
        self.assertIsNone(guard.planned_pve_manager(self.protocol('pve-manager 9.3.1 > - **REMOVE**')))
        self.assertIsNone(guard.planned_pve_manager(['VERSION 3', '', 'pve-manager 9.3.1 < 9.4.0 x.deb']))

    def test_allows_supported_pve_and_unrelated_packages(self):
        for lines in (self.protocol('pve-manager 9.2.41 < 9.3.1 pve-manager_9.3.1_amd64.deb'),
                      self.protocol('vim 2:9.1-1 < 2:9.1-2 vim.deb')):
            self.assertEqual(self.run_guard(lines, dcts=True), (0, ''))

    def test_refuses_unsupported_pve_while_dcts_exist(self):
        code, error = self.run_guard(self.protocol('pve-manager 9.3.1 < 9.4.0 pve-manager_9.4.0_amd64.deb'), dcts=True)
        self.assertEqual(code, 1)
        self.assertIn('does not support pve-manager 9.4.0', error)
        self.assertIn('stopped before any package changed', error)
        code, error = self.run_guard(self.protocol('pve-manager 9.3.1 < 9.3.0 pve-manager_9.3.0_amd64.deb'), dcts=True)
        self.assertEqual(code, 1)

    def test_refuses_when_cluster_filesystem_is_not_mounted(self):
        lines = self.protocol('pve-manager 9.3.1 < 9.4.0 pve-manager_9.4.0_amd64.deb')
        code, error = self.run_guard(lines, dcts=False, mounted=False)
        self.assertEqual(code, 1)
        self.assertIn('/etc/pve is not mounted', error)
        self.assertNotIn('No DCTs exist', error)
        code, error = self.run_guard(lines, dcts=False, mounted=False, override=True)
        self.assertEqual(code, 0)
        self.assertIn('/etc/pve is not mounted', error)
        self.assertEqual(self.run_guard(self.protocol('pve-manager 9.2.41 < 9.3.1 x.deb'), dcts=True, mounted=False), (0, ''))

    def test_warns_without_dcts_or_with_override(self):
        lines = self.protocol('pve-manager 9.3.1 < 9.4.0 pve-manager_9.4.0_amd64.deb')
        for options in ({'dcts': False}, {'dcts': True, 'override': True}):
            code, error = self.run_guard(lines, **options)
            self.assertEqual(code, 0)
            self.assertIn('WARNING', error)
            self.assertIn('DCT IDs are not reserved', error)

    def test_guard_errors_never_break_apt(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(folder)])
        copy = folder / 'apt-guard.py'  # no dctlib next to it: the import fails
        copy.write_text((ROOT / 'scripts/apt-guard.py').read_text())
        result = subprocess.run(['python3', '-I', str(copy)], input='VERSION 2\n\npve-manager 9.3.1 < 9.4.0 x.deb\n',
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('could not check the planned Proxmox VE version', result.stderr)


class MotdNoticeTests(unittest.TestCase):
    def test_notice_only_while_integration_is_inactive(self):
        source = (ROOT / 'scripts/motd-integration.sh').read_text()
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(folder)])
        patch = folder / 'patch.py'
        patch.write_text('')
        patch.chmod(0o755)
        (folder / 'notice.sh').write_text(source.replace('/usr/local/lib/betterdocker/patch.py', str(patch)))
        for current, deb, repair in ((True, False, None), (False, False, '/var/lib/betterdocker/installer/source/start.sh'),
                                     (False, True, '/opt/betterdocker/start.sh')):
            bin_dir = folder / f'bin-{current}-{deb}'
            bin_dir.mkdir()
            for name, body in (('python3', f'exit {0 if current else 1}'),
                               ('dpkg-query', 'printf ' + ('installed' if deb else 'not-installed'))):
                (bin_dir / name).write_text('#!/bin/sh\n' + body + '\n')
                (bin_dir / name).chmod(0o755)
            result = subprocess.run(['sh', str(folder / 'notice.sh')], capture_output=True, text=True,
                                    env=dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ['PATH']))
            self.assertEqual(result.returncode, 0)
            self.assertEqual('integration is inactive' in result.stdout, not current)
            if repair:
                self.assertIn('run: bash ' + repair + ' repair', result.stdout)


class InstallationWiringTests(unittest.TestCase):
    def test_install_adds_hook_after_validation_and_uninstall_removes_it_first(self):
        source = (ROOT / 'start.sh').read_text()
        hook = source.index('/etc/apt/apt.conf.d/80betterdocker-integration <<')
        self.assertLess(source.index('PVE::CLI::dct->validate_method_schemas(1)'), hook)
        self.assertIn('DPkg::Post-Invoke', source)
        self.assertIn('/usr/local/lib/betterdocker/apt-integration.sh || true', source)
        self.assertIn('DPkg::Pre-Install-Pkgs { "/usr/local/lib/betterdocker/apt-guard.py"; };', source)
        self.assertIn('DPkg::Tools::Options::/usr/local/lib/betterdocker/apt-guard.py::Version "2";', source)
        # The APT configuration names the guard, so the guard is installed first and removed last.
        self.assertLess(source.index('scripts/apt-guard.py" /usr/local/lib/betterdocker/apt-guard.py'), hook)
        uninstall = source.split('        check_uninstall\n', 1)[1]
        self.assertLess(uninstall.index('rm -f /etc/apt/apt.conf.d/80betterdocker-integration'),
                        uninstall.index('scripts/patch.py" remove'))
        self.assertLess(uninstall.index('rm -f /etc/apt/apt.conf.d/80betterdocker-integration'),
                        uninstall.index('/usr/local/lib/betterdocker/apt-guard.py'))
        self.assertIn('/etc/update-motd.d/90-betterdocker', uninstall.split('scripts/patch.py" remove', 1)[0])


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
