import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from test_worker import worker, BASE
from dctlib import endpoint_network, endpoints

IDENTIFIER = 'a' * 32
INFO = dict(BASE, id=IDENTIFIER, node='pve', interface='bdaaaaaaaaaaaa', hwaddr='02:aa:aa:aa:aa:aa',
            ipv4mode='dhcp', address='', status='creating')


class NetworkTests(unittest.TestCase):
    def setUp(self):
        conflict = patch('dctlib.network_security.acquired', side_effect=lambda info, value, family: value)
        conflict.start(); self.addCleanup(conflict.stop)

    def test_incoming_dhcp_requires_matching_guest_and_target(self):
        import stat
        from types import SimpleNamespace
        from dctlib.network import dhcp_info
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve(); metadata = root / 'metadata'; metadata.mkdir()
            projects = root / 'projects'; projects.mkdir()
            token = 'b' * 32
            staged = root / 'transfers' / token / 'metadata'; staged.mkdir(parents=True)
            worker.write_json(metadata / (IDENTIFIER + '.json'), dict(INFO, vmid=100, node='source', migration=token))
            for vmid in (101, 100):
                worker.write_json(staged / (IDENTIFIER + '.json'), dict(INFO, vmid=vmid, node='pve'))
                with patch.object(worker, 'METADATA', metadata), patch.object(worker, 'ROOT', projects), \
                     patch.object(worker, 'current_node', return_value='pve'), \
                     patch('dctlib.network.os.fstat', return_value=SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600, st_size=10000)):
                    if vmid != 100:
                        with self.assertRaisesRegex(ValueError, 'ownership differs'):
                            dhcp_info(IDENTIFIER)
                    else:
                        self.assertEqual(dhcp_info(IDENTIFIER)['node'], 'pve')

    def test_dhcp_ignores_static_fields(self):
        data = worker.validate(dict(BASE, ipv4mode='dhcp', address='', cidr=''))
        self.assertEqual(data['address'], '')
        self.assertEqual(data['ipv4mode'], 'dhcp')

    def test_static_cidr_is_normalized(self):
        data = worker.validate(dict(BASE, address='192.0.2.50/24'))
        self.assertEqual(data['address'], '192.0.2.50')
        self.assertEqual(data['cidr'], '192.0.2.50/24')

    def test_wizard_vlan_tag_becomes_net0_tag(self):
        data = worker.validate(dict(BASE, address='192.0.2.50/24', tag=20))
        self.assertNotIn('tag', data)
        self.assertEqual(data['interfaces']['net0']['tag'], 20)
        self.assertEqual(data['interfaces']['net0']['bridge'], BASE['bridge'])
        self.assertEqual(data['cidr'], '192.0.2.50/24')
        self.assertNotIn('interfaces', worker.validate(dict(BASE, address='192.0.2.50/24', tag=0)))

    def test_wizard_vlan_modes_and_explicit_interfaces(self):
        for mode, tag in [('dhcp', 1), ('none', 4094)]:
            data = worker.validate(dict(BASE, ipv4mode=mode, address='', tag=tag))
            primary = data['interfaces']['net0']
            self.assertEqual((primary['tag'], primary['ipv4mode'], primary['gw']), (tag, mode, ''))
            for extra in ({'tag': 0}, {'tag': tag}, {'gw': ''}):
                with self.assertRaisesRegex(ValueError, 'network editor'):
                    worker.validate(dict(data, **extra))

    def test_wizard_gateway_goes_to_net0_for_a_tagged_static_address(self):
        data = worker.validate(dict(BASE, address='192.0.2.50/24', tag=20, gw='192.0.2.1'))
        self.assertNotIn('gw', data)
        self.assertEqual(data['interfaces']['net0']['gw'], '192.0.2.1')

    def test_wizard_gateway_is_rejected_without_a_tag_or_a_matching_subnet(self):
        static = dict(BASE, address='192.0.2.50/24')
        dhcp = dict(BASE, ipv4mode='dhcp', address='', cidr='')
        for request in (dict(static, gw='192.0.2.1'), dict(static, tag=20, gw='198.51.100.1'), dict(static, tag=20, gw=1),
                        dict(dhcp, tag=20, gw='192.0.2.1')):
            with self.assertRaises(ValueError):
                worker.validate(request)

    def test_wizard_vlan_tag_is_range_checked(self):
        for tag in (4095, -1, '20', True, 1.5):
            with self.assertRaises(ValueError):
                worker.validate(dict(BASE, address='192.0.2.50/24', tag=tag))

    def test_macvlan_has_own_mac_and_does_not_reconfigure_bridge(self):
        with patch.object(worker, 'capture', return_value='[]'), patch.object(worker, 'run') as run:
            worker.ensure_link(INFO)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(['ip', 'link', 'add', 'link', 'vmbr0', 'name', INFO['interface'],
                       'address', INFO['hwaddr'], 'type', 'macvlan', 'mode', 'bridge'], calls)
        for args in calls[1:]:
            self.assertIn(INFO['interface'], args)
            self.assertNotIn('vmbr0', args)

    def vlan_endpoint(self):
        return dict(INFO, net='net0', owner='betterdocker:' + IDENTIFIER + ':net0', tag=20)

    def test_vlan_endpoint_reuses_the_hosts_device_for_the_same_bridge_and_id(self):
        host = {'ifname': 'vlan20', 'link': 'vmbr0', 'ifalias': None, 'flags': ['UP'],
                'linkinfo': {'info_kind': 'vlan', 'info_data': {'protocol': '802.1Q', 'id': 20}}}
        with patch.object(worker, 'capture', return_value=json.dumps([host])), patch.object(worker, 'run') as run:
            parent = endpoint_network.ensure_link(self.vlan_endpoint())
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(parent, 'vlan20')
        self.assertEqual([args for args in calls if 'vlan20' in args], [
            ['ip', 'link', 'add', 'link', 'vlan20', 'name', INFO['interface'], 'address', INFO['hwaddr'], 'type', 'macvlan', 'mode', 'bridge']])

    def test_down_host_vlan_is_not_modified_or_used(self):
        host = {'ifname': 'vlan20', 'link': 'vmbr0', 'ifalias': 'admin', 'flags': ['BROADCAST', 'MULTICAST'],
                'linkinfo': {'info_kind': 'vlan', 'info_data': {'protocol': '802.1Q', 'id': 20}}}
        with patch.object(worker, 'capture', return_value=json.dumps([host])), patch.object(worker, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'vlan20 is down'):
                endpoint_network.ensure_link(self.vlan_endpoint())
            run.assert_not_called()

    def test_legacy_vlan_conflict_identifies_the_owner_and_recovery(self):
        guest = {'id': 'b' * 32, 'vmid': 102}
        vlan = {'ifname': 'bdbbbbbbbbbv0', 'link': 'vmbr0', 'ifalias': 'betterdocker:' + guest['id'] + ':net0',
                'linkinfo': {'info_kind': 'vlan', 'info_data': {'protocol': '802.1Q', 'id': 20}}}
        with patch.object(worker, 'capture', return_value=json.dumps([vlan])), patch.object(worker, 'run') as run, \
             patch.object(worker, 'summaries', return_value=[guest]):
            with self.assertRaisesRegex(ValueError, 'DCT 102.*reapply'):
                endpoint_network.ensure_link(self.vlan_endpoint())
            run.assert_not_called()

    def test_vlan_parent_survives_until_the_last_endpoint_is_removed(self):
        first, second = [dict(id=key * 32, interfaces={'net0': dict(bridge='vmbr0', tag=20, ipv4mode='none')})
                         for key in ('a', 'b')]
        a, b = [endpoints.resolved(guest)['net0'] for guest in (first, second)]
        with patch.object(worker, 'capture', return_value='[]'), patch.object(worker, 'run') as run:
            parent = endpoint_network.ensure_link(a)
        alias = next(call.args[0][-1] for call in run.call_args_list if call.args[0][3:6] == ['dev', parent, 'alias'])
        vlan = {'ifname': parent, 'ifalias': alias, 'link': 'vmbr0',
                'linkinfo': {'info_kind': 'vlan', 'info_data': {'protocol': '802.1Q', 'id': 20}}}
        children = [{'ifname': e['interface'], 'ifalias': e['owner'], 'link': parent} for e in (a, b)]
        with patch.object(worker, 'capture', return_value=json.dumps([vlan, children[0]])), patch.object(worker, 'run'):
            self.assertEqual(endpoint_network.ensure_link(b), parent)
        with patch.object(endpoint_network, 'routing'), patch.object(worker, 'capture') as capture, patch.object(worker, 'run') as run:
            capture.return_value = json.dumps([vlan, *children])
            endpoint_network.remove(first)
            run.assert_called_once_with(['ip', 'link', 'del', 'dev', a['interface']])
            capture.return_value = json.dumps([vlan, children[1]])
            endpoint_network.remove(second)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], [a['interface'], b['interface'], parent])

    def test_removal_scopes_shared_rule_priorities_to_the_endpoint_table(self):
        rules = [{'priority': priority, 'table': table} for priority in (10000, 10001) for table in (100000, 100001)]
        with patch.object(endpoint_network, 'route_table', return_value=100001), \
             patch.object(worker, 'capture', side_effect=[json.dumps(rules), '[]']), patch.object(worker, 'run') as run:
            endpoint_network.routing(self.vlan_endpoint(), remove=True)
        self.assertEqual([call.args[0] for call in run.call_args_list if 'rule' in call.args[0]], [
            ['ip', '-4', 'rule', 'del', 'priority', '10000', 'table', '100001'],
            ['ip', '-4', 'rule', 'del', 'priority', '10001', 'table', '100001']])

    def test_vlan_endpoint_creates_a_device_when_the_host_has_none(self):
        other = {'ifname': 'vlan30', 'link': 'vmbr0', 'ifalias': None,
                 'linkinfo': {'info_kind': 'vlan', 'info_data': {'protocol': '802.1Q', 'id': 30}}}
        with patch.object(worker, 'capture', return_value=json.dumps([other])), patch.object(worker, 'run') as run:
            parent = endpoint_network.ensure_link(self.vlan_endpoint())
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(['ip', 'link', 'add', 'link', 'vmbr0', 'name', parent, 'type', 'vlan', 'id', '20'], calls)

    def test_dhcp_hook_only_configures_managed_address_and_records_lease(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder)), \
             patch.object(worker, 'summaries', return_value=[INFO]), patch.object(worker, 'current_node', return_value='pve'), \
             patch.object(worker, 'check_address'), patch.object(worker, 'add_address') as add, \
             patch.object(worker, 'run') as run:
            worker.dhcp_event({'reason': 'BOUND', 'interface': INFO['interface'],
                               'new_ip_address': '192.0.2.90', 'new_dhcp_lease_time': '3600',
                               'new_routers': '192.0.2.1', 'new_domain_name_servers': '192.0.2.1'})
            add.assert_called_once_with(INFO['interface'], '192.0.2.90')
            self.assertEqual(worker.lease(INFO)['address'], '192.0.2.90')
            run.assert_not_called()  # no gateway, routes or DNS writes

    def test_hook_rejects_management_and_unmanaged_interfaces(self):
        with patch.object(worker, 'summaries', return_value=[INFO]), patch.object(worker, 'current_node', return_value='pve'):
            with self.assertRaisesRegex(ValueError, 'unmanaged'):
                worker.dhcp_event({'reason': 'BOUND', 'interface': 'vmbr0', 'new_ip_address': '192.0.2.28'})

    def test_rebinding_updates_ports_without_reinterpolating_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            worker.write_json(directory / 'compose.runtime.json', {'services': {'web': {
                'ports': [{'published': '8080', 'target': 80, 'host_ip': '192.0.2.50'}],
                'environment': {'PASSWORD': 'a$${literal}b'}}}})
            worker.rebind_runtime(directory, '192.0.2.90')
            config = json.loads((directory / 'compose.runtime.json').read_text())['services']['web']
            self.assertEqual(config['ports'][0]['host_ip'], '192.0.2.90')
            self.assertEqual(config['environment']['PASSWORD'], 'a$${literal}b')
            with self.assertRaises(ValueError):
                worker.rebind_runtime(directory, '0.0.0.0')

    def test_dhcp_address_change_preserves_exact_active_replicas(self):
        records = [dict(id='a', service='app', number='1', state='running'),
                   dict(id='b', service='app', number='2', state='exited'),
                   dict(id='c', service='peer', number='1', state='exited')]
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder)), \
             patch.object(worker, 'METADATA', Path(folder) / 'metadata'), \
             patch.object(worker, 'lease', return_value={'address': '192.0.2.91'}), \
             patch.object(worker, 'rebind_runtime') as rebind, patch.object(worker, 'ensure_link'), \
             patch.object(worker, 'start_dhcp'), patch.object(worker, 'restore_restart_policy'), \
             patch.object(worker, 'container_records', side_effect=[records, records, records]), \
             patch.object(worker, 'reconcile_network_runtime') as reconcile, patch.object(worker, 'run') as run:
            info = dict(INFO, status='partial', address='192.0.2.90')
            worker.sync_dhcp(info)
            rebind.assert_called_once_with(Path(folder) / IDENTIFIER, '192.0.2.91')
            commands = [call.args[0] for call in run.call_args_list]
            self.assertIn(['docker', 'start', 'a'], commands)
            self.assertNotIn(['docker', 'start', 'b'], commands)
            self.assertNotIn(['docker', 'start', 'c'], commands)
            reconcile.assert_called_once_with(info)
            self.assertEqual(info['address'], '192.0.2.91')

    def test_dhcp_does_not_restart_an_explicitly_stopped_project(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder)), \
             patch.object(worker, 'METADATA', Path(folder) / 'metadata'), \
             patch.object(worker, 'lease', return_value={'address': '192.0.2.91'}), \
             patch.object(worker, 'rebind_runtime'), patch.object(worker, 'ensure_link'), \
             patch.object(worker, 'start_dhcp'), patch.object(worker, 'container_records', return_value=[]), \
             patch.object(worker, 'reconcile_network_runtime'), patch.object(worker, 'run') as run:
            worker.sync_dhcp(dict(INFO, status='stopped', address='192.0.2.90'))
            self.assertFalse(any(call.args[0][:2] == ['docker', 'start'] for call in run.call_args_list))

    def test_failed_rebind_retains_exact_resume_state(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder)), \
             patch.object(worker, 'lease', return_value={'address': '192.0.2.91'}), \
             patch.object(worker, 'rebind_runtime', side_effect=OSError('Disk full')), \
             patch.object(worker, 'ensure_link'), patch.object(worker, 'start_dhcp'), \
             patch.object(worker, 'container_records', return_value=[dict(id='a', service='app', number='2', state='paused')]):
            with self.assertRaises(OSError): worker.sync_dhcp(dict(INFO, address='192.0.2.90'))
            marker = worker.ROOT / IDENTIFIER / 'network-resume.json'
            self.assertEqual(worker.read_network_resume(marker), [{'service':'app','number':'2','paused':True}])
            worker.clear_network_resume(IDENTIFIER, 'peer')
            self.assertTrue(marker.exists())
            worker.clear_network_resume(IDENTIFIER, 'app')
            self.assertFalse(marker.exists())

    def test_renewing_same_lease_does_not_recreate_instances(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder)), \
             patch.object(worker, 'lease', return_value={'address':'192.0.2.90'}), \
             patch.object(worker, 'ensure_link'), patch.object(worker, 'start_dhcp'), \
             patch.object(worker, 'run') as run:
            worker.sync_dhcp(dict(INFO, address='192.0.2.90'))
            run.assert_not_called()

    def test_invalid_mtu_is_rejected_instead_of_truncated(self):
        for value in (1500.9, '1500.9', True, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.validate(dict(BASE, mtu=value))

    def test_remove_retains_relative_bind_mount_data(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'ROOT', Path(folder) / 'projects'), \
             patch.object(worker, 'METADATA', Path(folder) / 'metadata'), \
             patch.object(worker, 'locked', tempfile.TemporaryDirectory), \
             patch.object(worker, 'detail', return_value=INFO), patch.object(worker, 'run'), patch.object(worker, 'remove_network'), patch.object(worker, 'container_records', return_value=[]):
            directory = worker.ROOT / IDENTIFIER / 'data'
            directory.mkdir(parents=True)
            (directory / 'database').write_text('valuable data')
            worker.write_json(worker.METADATA / (IDENTIFIER + '.json'), INFO)
            worker.action(IDENTIFIER, 'pve', 'delete')
            self.assertEqual((directory / 'database').read_text(), 'valuable data')
            self.assertFalse((worker.METADATA / (IDENTIFIER + '.json')).exists())
