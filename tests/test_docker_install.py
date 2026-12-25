"""Existing-engine dependency checks never invoke package or service changes."""
import os
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ComposeCompatibility(unittest.TestCase):
    def check_version(self, version, mode, engine="29.9.1", containerd="2.4.2"):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            docker = directory / 'docker'
            docker.write_text('#!/bin/sh\nif [ "$1 $2 $3" = "compose version --short" ]; then printf "%s\\n" "$BD_TEST_VERSION"; fi\n')
            docker.chmod(0o755)
            for name, output in (('dockerd', 'Docker version ' + engine + ', build fixture'), ('containerd', 'containerd containerd.io v' + containerd + ' fixture')):
                helper = directory / name
                helper.write_text("#!/bin/sh\nprintf '%s\\n' '" + output + "'\n")
                helper.chmod(0o755)
            for name in ('dockerd-rootless.sh', 'apt-get', 'systemctl'):
                helper = directory / name
                helper.write_text('#!/bin/sh\necho UNEXPECTED_HOST_CHANGE >&2\nexit 99\n')
                helper.chmod(0o755)
            result = subprocess.run(['bash', str(ROOT / 'scripts/docker-install.sh'), mode],
                env=dict(os.environ, PATH=folder + os.pathsep + os.environ['PATH'], BD_TEST_VERSION=version,
                         BETTERDOCKER_DOCKER_CONFIG=str(directory / 'daemon.json')),
                text=True, capture_output=True)
            self.assertNotIn('UNEXPECTED_HOST_CHANGE', result.stderr)
            self.assertEqual((directory / 'daemon.json').exists(), result.returncode == 0)
            return result

    def test_old_or_unknown_parser_is_rejected_before_host_changes(self):
        for mode in ('rootful', 'rootless'):
            for version in ('2.39.4', '2.40.3', '5.5.0', 'development', '5.6.0-rc.1'):
                with self.subTest(mode=mode, version=version):
                    result = self.check_version(version, mode)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('5.6.0 or newer is required', result.stderr)

    def test_supported_existing_parser_is_kept(self):
        for mode in ('rootful', 'rootless'):
            for version in ('v5.6.0', '5.6.0', '5.7.1', '6.0.0'):
                with self.subTest(mode=mode, version=version):
                    self.assertEqual(self.check_version(version, mode).returncode, 0)

    def test_unsupported_runtime_is_refused_without_host_changes(self):
        for mode in ('rootful', 'rootless'):
            for engine, containerd in [('29.9.0', '2.4.2'), ('29.9.1', '2.4.1'), ('30.0.0', '2.4.2'), ('29.9.1', '2.5.0')]:
                with self.subTest(mode=mode, engine=engine, containerd=containerd):
                    result = self.check_version('5.6.0', mode, engine, containerd)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('maintenance window', result.stderr)

    def test_package_configuration_never_invokes_apt_for_unavailable_engine(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            for name in ('docker', 'dockerd-rootless.sh'):
                helper = directory / name
                helper.write_text('#!/bin/sh\nexit 1\n')
                helper.chmod(0o755)
            helper = directory / 'apt-get'
            helper.write_text('#!/bin/sh\necho UNEXPECTED_HOST_CHANGE >&2\nexit 99\n')
            helper.chmod(0o755)
            for mode in ('rootful', 'rootless'):
                with self.subTest(mode=mode):
                    result = subprocess.run(['bash', str(ROOT / 'scripts/docker-install.sh'), mode],
                        env=dict(os.environ, PATH=folder + os.pathsep + os.environ['PATH'], BETTERDOCKER_PACKAGE_CONFIGURE='1'),
                        text=True, capture_output=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('inside dpkg', result.stderr)
                    self.assertNotIn('UNEXPECTED_HOST_CHANGE', result.stderr)


class ForwardingPolicy(unittest.TestCase):
    """Docker must not block bridged VM and CT traffic after a reboot."""

    def run_installer(self, mode, *, config=None, start='', engine='29.9.1', installed=True, compose=True, policy='ACCEPT', apt=0, units='disabled', helper=0):
        """Run the complete script with stubs and return its result, the configuration, and the host calls."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            bin_dir = root / 'bin'; bin_dir.mkdir()
            source = (ROOT / 'scripts/docker-install.sh').read_text()
            # Repository setup changes real system paths, so only its call is recorded.
            head, rest = source.split('setup_repository() {', 1)
            script = root / 'docker-install.sh'
            script.write_text(head + 'setup_repository() { echo repository >> "$BD_TEST_CALLS"; }\n' + rest.split('\n}\n', 1)[1])
            (root / 'dctlib').mkdir()
            (root / 'dctlib/requirements.py').write_text((ROOT / 'scripts/dctlib/requirements.py').read_text())
            path, calls = root / 'etc/docker/daemon.json', root / 'calls'
            calls.touch()
            if config is not None:
                path.parent.mkdir(parents=True); path.write_text(config); path.chmod(0o600)

            def stub(name, text):
                helper = bin_dir / name
                helper.write_text('#!/bin/bash\n' + text); helper.chmod(0o755)

            engine_stubs = {
                'docker': 'case "$1 $2 $3" in "compose version --short") [[ -e "$BD_TEST_COMPOSE" ]] && echo 5.6.0;; '
                          '"compose version ") [[ -e "$BD_TEST_COMPOSE" ]];; esac\n',
                'dockerd': 'echo "Docker version ' + engine + ', build fixture"\n',
                'containerd': 'echo "containerd containerd.io v2.4.2 fixture"\n',
                'dockerd-rootless.sh': 'exit 0\n'}
            pending = root / 'pending'; pending.mkdir()
            for name, text in engine_stubs.items():
                stub(name, text)
                if not installed:
                    (bin_dir / name).rename(pending / name)
            if installed and compose:
                (root / 'compose').touch()
            # The configuration present now is what a daemon started by this call would read.
            seen = 'if [[ -e "$BETTERDOCKER_DOCKER_CONFIG" ]]; then seen=configured; else seen=missing; fi\n'
            stub('apt-get', seen + 'echo "apt $seen" >> "$BD_TEST_CALLS"\n(( BD_TEST_APT )) && exit "$BD_TEST_APT"\n'
                 'for i in "$BD_TEST_PENDING"/*; do [[ -e $i ]] && mv "$i" "$BD_TEST_BIN/"; done\ntouch "$BD_TEST_COMPOSE"\n')
            stub('systemctl', seen + 'case $1 in show) echo "$BD_TEST_START";; is-active) exit 3;; is-enabled) echo "$BD_TEST_UNITS"; [[ $BD_TEST_UNITS == enabled ]];; '
                 'enable) echo "start $seen" >> "$BD_TEST_CALLS";; esac\n')
            stub('dpkg-query', 'exit 0\n')
            stub('deb-systemd-helper', 'echo "helper $DPKG_MAINTSCRIPT_PACKAGE $*" >> "$BD_TEST_CALLS"\nexit "$BD_TEST_HELPER"\n')
            stub('iptables', 'echo "iptables $*" >> "$BD_TEST_CALLS"\necho "-P FORWARD $BD_TEST_POLICY"\n'
                 '# A chain longer than a pipe buffer must not hide the policy.\n'
                 'for ((i = 0; i < 3000; i++)); do echo "-A FORWARD -i vmbr$i -o vmbr$i -j ACCEPT"; done\n')
            for name in ('bash', 'dirname', 'grep', 'head', 'sort', 'mv', 'touch'):
                (bin_dir / name).symlink_to(shutil.which(name))
            (bin_dir / 'python3').symlink_to(sys.executable)
            result = subprocess.run([shutil.which('bash'), str(script), mode], capture_output=True, text=True, env=dict(
                PATH=str(bin_dir), BETTERDOCKER_DOCKER_CONFIG=str(path), BD_TEST_CALLS=str(calls), BD_TEST_BIN=str(bin_dir),
                BD_TEST_PENDING=str(pending), BD_TEST_COMPOSE=str(root / 'compose'), BD_TEST_START=start.replace('ROOT', str(root)),
                BD_TEST_POLICY=policy, BD_TEST_APT=str(apt), BD_TEST_UNITS=units, BD_TEST_HELPER=str(helper)))
            files = {str(i.relative_to(root)): (i.read_text(), i.stat().st_mode & 0o777) for i in root.rglob('*.json')}
            self.assertEqual([i.name for i in root.rglob('.daemon.json.*')], [])
            return result, files, calls.read_text().splitlines()

    CONFIG = 'etc/docker/daemon.json'
    RECORDED = ['helper docker-ce update-state docker.service', 'helper docker-ce update-state docker.socket']

    def test_disabled_rootful_engine_stays_disabled_after_upgrades(self):
        for installed in (True, False):
            with self.subTest(installed=installed):
                result, _, calls = self.run_installer('rootless', installed=installed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[-2:], self.RECORDED)
                self.assertNotIn('rootful Docker engine is enabled', result.stdout)

    def test_enabled_rootful_engine_is_reported_but_not_changed(self):
        result, _, calls = self.run_installer('rootless', units='enabled')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rootful Docker engine is enabled', result.stdout)
        self.assertEqual(calls, ['iptables -w 5 -S FORWARD'])

    def test_unrecorded_state_does_not_stop_the_installation(self):
        result, _, _ = self.run_installer('rootless', helper=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Cannot record that docker.service is disabled', result.stderr)

    def test_fresh_installation_is_configured_before_packages(self):
        for mode in ('rootful', 'rootless'):
            with self.subTest(mode=mode):
                result, files, calls = self.run_installer(mode, installed=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls[:2], ['repository', 'apt configured'])
                self.assertEqual(json.loads(files[self.CONFIG][0]), {'ip-forward-no-drop': True})
                self.assertEqual(files[self.CONFIG][1], 0o644)

    def test_existing_engine_is_configured_without_losing_settings(self):
        for mode in ('rootful', 'rootless'):
            with self.subTest(mode=mode):
                result, files, calls = self.run_installer(mode, config='{"data-root": "/tank/docker", "dns": ["9.9.9.9"]}')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(files[self.CONFIG][0]),
                                 {'data-root': '/tank/docker', 'dns': ['9.9.9.9'], 'ip-forward-no-drop': True})
                self.assertEqual(files[self.CONFIG][1], 0o600)
                self.assertEqual(calls, ['iptables -w 5 -S FORWARD'] + (self.RECORDED if mode == 'rootless' else []))

    def test_existing_engine_without_compose_is_configured_before_start(self):
        result, files, calls = self.run_installer('rootful', compose=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[:3], ['repository', 'apt configured', 'start configured'])

    def test_unsupported_engine_is_not_configured(self):
        # Docker 27 refuses to start with an unknown configuration option.
        for mode in ('rootful', 'rootless'):
            for compose in (True, False):
                with self.subTest(mode=mode, compose=compose):
                    result, files, calls = self.run_installer(mode, engine='27.5.1', compose=compose)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn(self.CONFIG, files)
                    self.assertEqual([i for i in calls if i != 'repository'], [])

    def test_existing_engine_is_configured_before_packages_can_restart_it(self):
        for mode in ('rootful', 'rootless'):
            with self.subTest(mode=mode):
                result, files, calls = self.run_installer(mode, compose=False, apt=7)
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertEqual(calls, ['repository', 'apt configured'])
                self.assertEqual(json.loads(files[self.CONFIG][0]), {'ip-forward-no-drop': True})

    def test_explicit_setting_is_kept(self):
        for value, warning in (('true', False), ('false', True)):
            with self.subTest(value=value):
                original = '{"ip-forward-no-drop":' + value + '}'
                result, files, _ = self.run_installer('rootless', config=original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(files[self.CONFIG][0], original)
                self.assertEqual('disables ip-forward-no-drop' in result.stderr, warning)

    def test_invalid_configuration_is_reported_and_kept(self):
        for original in ('{broken', '[]'):
            with self.subTest(original=original):
                result, files, _ = self.run_installer('rootless', config=original)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('is not valid', result.stderr)
                self.assertEqual(files[self.CONFIG][0], original)

    def test_command_line_flag_is_not_repeated(self):
        # dockerd exits when an option is set both as a flag and in the file.
        for value, warning in (('', False), ('=true', False), ('=false', True)):
            with self.subTest(value=value):
                result, files, _ = self.run_installer('rootful',
                    start='{ path=/usr/bin/dockerd ; argv[]=/usr/bin/dockerd --ip-forward-no-drop' + value + ' ; }')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(self.CONFIG, files)
                self.assertEqual('disables ip-forward-no-drop' in result.stderr, warning)

    def test_custom_configuration_path_is_used(self):
        for separator in (' ', '='):
            with self.subTest(separator=separator):
                result, files, _ = self.run_installer('rootful',
                    start='{ path=/usr/bin/dockerd ; argv[]=/usr/bin/dockerd --config-file' + separator + 'ROOT/custom.json ; }')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(files['custom.json'][0]), {'ip-forward-no-drop': True})
                self.assertNotIn(self.CONFIG, files)

    def test_blocked_policy_is_reported_but_never_changed(self):
        for policy in ('ACCEPT', 'DROP'):
            with self.subTest(policy=policy):
                result, _, calls = self.run_installer('rootless', policy=policy)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('FORWARD policy is DROP' in result.stderr, policy == 'DROP')
                self.assertEqual([i for i in calls if i.startswith('iptables')], ['iptables -w 5 -S FORWARD'])


class RootlessPackages(unittest.TestCase):
    def install(self, *, existing=False, daemon_only=False, preexisting_mask=False, fail=''):
        source = (ROOT / 'scripts/docker-install.sh').read_text()
        function = source.split('install_rootless_packages() (', 1)[1].split('\n)\n', 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / 'state.json'
            state.write_text(json.dumps(dict(masked=['docker.service'] if preexisting_mask else [], enabled=True, calls=[])))
            program = '''import json,os,sys
from pathlib import Path
p=Path(os.environ['BD_TEST_STATE']);s=json.loads(p.read_text());a=sys.argv[1:];name=Path(sys.argv[0]).name;result=0
s['calls'].append([name,*a]);failure=os.environ['BD_TEST_FAIL']
if name=='apt-get':
 if os.environ['BD_TEST_EXISTING']!='1':
  assert set(s['masked'])=={'docker.service','docker.socket'}, 'Package installation can start rootful Docker'
 s['enabled']=True
 if failure=='apt':result=7
elif a[0]=='is-active':result=3
elif a[0]=='is-enabled':
 print('masked' if a[1] in s['masked'] else 'not-found');result=1
elif a[0]=='mask':
 if failure=='mask' and a[1]=='docker.socket':result=1
 else:s['masked'].append(a[1])
elif a[0]=='disable':
 if failure=='disable':result=1
 else:s['enabled']=False
elif a[0]=='unmask':s['masked']=[u for u in s['masked'] if u not in a[1:]]
else:raise AssertionError(a)
p.write_text(json.dumps(s));sys.exit(result)
'''
            for name in ('apt-get', 'systemctl'):
                helper = root / name
                helper.write_text('#!' + sys.executable + '\n' + program)
                helper.chmod(0o755)
            if existing or daemon_only:
                helper = root / ('docker' if existing else 'dockerd')
                helper.write_text('#!/bin/sh\nexit 0\n'); helper.chmod(0o755)
            result = subprocess.run(['/bin/bash', '-e', '-c', 'install_rootless_packages() (' + function + '\n)\ninstall_rootless_packages'],
                env=dict(os.environ, PATH=folder, BD_TEST_STATE=str(state), BD_TEST_FAIL=fail,
                         BD_TEST_EXISTING='1' if existing else '0'), capture_output=True, text=True)
            return result, json.loads(state.read_text())

    def test_fresh_packages_are_masked_before_apt_then_disabled(self):
        result, state = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(state['enabled'])
        self.assertEqual(state['masked'], [])
        masks = [call for call in state['calls'] if call[:2] == ['systemctl', 'mask']]
        self.assertEqual(masks, [['systemctl', 'mask', 'docker.service'], ['systemctl', 'mask', 'docker.socket']])

    def test_existing_daemon_and_units_are_not_stopped_or_disabled(self):
        result, state = self.install(existing=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(state['enabled'])
        self.assertEqual(len(state['calls']), 1)
        self.assertEqual(state['calls'][0][0], 'apt-get')

    def test_partial_binary_installation_is_refused_without_changes(self):
        result, state = self.install(daemon_only=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Existing Docker daemon has no client', result.stderr)
        self.assertEqual(state['calls'], [])

    def test_preexisting_masks_remain(self):
        result, state = self.install(preexisting_mask=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(state['masked'], ['docker.service'])
        self.assertFalse(state['enabled'])

    def test_failed_apt_disables_partial_installation_and_keeps_its_error(self):
        result, state = self.install(fail='apt')
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertFalse(state['enabled'])
        self.assertEqual(state['masked'], [])

    def test_failed_disable_preserves_masks_and_refuses_success(self):
        result, state = self.install(fail='disable')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(set(state['masked']), {'docker.service', 'docker.socket'})
        self.assertFalse(any(call[:2] == ['systemctl', 'unmask'] for call in state['calls']))

    def test_failed_mask_rolls_back_only_own_masks_without_installing(self):
        result, state = self.install(fail='mask')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(state['masked'], [])
        self.assertTrue(state['enabled'])
        self.assertFalse(any(call[0] == 'apt-get' or call[:2] == ['systemctl', 'disable'] for call in state['calls']))
