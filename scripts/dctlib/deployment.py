"""Compose validation, deployment and recreation."""
from .secure_io import read_json, read_text
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import runtime as node_runtime


from .operation_capacity import bounded


def validate(data):
    if not isinstance(data, dict):
        raise ValueError('Deployment must be an object')
    allowed = {'name', 'mode', 'compose', 'image', 'ports', 'environment', 'bridge', 'address', 'ipv4mode', 'cidr', 'hwaddr', 'mtu', 'vmid', 'firewall', 'interfaces', 'resources', 'data_disk', 'tag', 'gw'}
    if set(data) - allowed:
        raise ValueError('Unknown deployment setting')
    if 'interfaces' in data and ('tag' in data or 'gw' in data):
        raise ValueError('Set the VLAN tag and gateway in the network editor')
    tag = data.get('tag', 0)
    if isinstance(tag, bool) or not isinstance(tag, int) or not 0 <= tag <= 4094:
        raise ValueError('VLAN tag must be an integer between 1 and 4094, or 0 for no tag')
    gateway = data.get('gw', '')
    if not isinstance(gateway, str):
        raise ValueError('Gateway must be text')
    if gateway and not tag:
        raise ValueError('A gateway needs a VLAN tag; untagged deployments use the host route')
    data = {key: value for key, value in data.items() if key not in ('tag', 'gw')}
    if tag:
        net0 = {key: data[key] for key in ('bridge', 'ipv4mode', 'cidr', 'hwaddr', 'mtu', 'firewall') if key in data}
        net0.setdefault('ipv4mode', 'static')
        if net0['ipv4mode'] == 'static':
            net0['cidr'] = data.get('cidr') or data.get('address', '')
        net0.update(tag=tag, gw=gateway)
        data['interfaces'] = {'net0': net0}
    if 'interfaces' in data:
        from .endpoints import validate as validate_interfaces
        data = dict(data, interfaces=validate_interfaces(data['interfaces']))
        data.update({key: data['interfaces']['net0'][key] for key in worker.NETWORK_KEYS})
        data['address'] = data['cidr']
    vmid = data.get('vmid')
    if vmid not in (None, '') and (isinstance(vmid, bool) or not isinstance(vmid, int) or not 100 <= vmid <= 999999999):
        raise ValueError('DCT ID must be an integer between 100 and 999999999')
    name = data.get('name', '')
    if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}', name):
        raise ValueError('Name must contain 1–63 letters, numbers, dots, underscores or hyphens')
    mode = data.get('mode', 'compose')
    if mode not in ('compose', 'image'):
        raise ValueError('Choose Docker Compose or Docker image')
    resources = data.get('resources', {})
    if not isinstance(resources, dict) or len(resources) > 128:
        raise ValueError('Invalid initial service resources')
    for service, changes in resources.items():
        if not isinstance(service, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,128}', service) or not isinstance(changes, dict) or set(changes) - {'cpus', 'cpuunits', 'memory', 'swap', 'disk'}:
            raise ValueError('Invalid initial service resources')
        # Validate swap together with inherited memory after parsing Compose.
        worker.validate_settings(dict(changes, memory=changes.get('memory', 1)))
    if 'data_disk' in data:
        disk = data['data_disk']
        if not isinstance(disk, dict) or set(disk) - {'storage', 'size_mib', 'target'}:
            raise ValueError('Invalid initial data disk')
        if not isinstance(disk.get('storage'), str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', disk['storage']):
            raise ValueError('Select a PVE storage')
        if type(disk.get('size_mib')) is not int or not 256 <= disk['size_mib'] <= 1048576:
            raise ValueError('Data disk must be between 256 and 1048576 MiB')
        if mode == 'image':
            if not isinstance(disk.get('target', '/data'), str):
                raise ValueError('Invalid application mount point')
            from .disks import validate as validate_disk
            validate_disk(dict(disk, target=disk.get('target', '/data')))
        elif 'target' in disk:
            raise ValueError('Compose data disk uses the mounts defined in YAML')
    if mode == 'compose':
        yaml = data.get('compose', '')
        if not isinstance(yaml, str) or not yaml.strip() or len(yaml.encode()) > 240000:
            raise ValueError('Compose YAML is empty or too large')
    else:
        image = data.get('image', '')
        if not isinstance(image, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._/:@-]{0,254}', image):
            raise ValueError('Invalid Docker image')
        worker.parse_ports(data.get('ports', ''))
    environment = data.get('environment', '')
    if not isinstance(environment, str) or len(environment.encode()) > 16000:
        raise ValueError('.env contents must be text (maximum 16 KB)')
    bridge = data.get('bridge', '')
    if not isinstance(bridge, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', bridge):
        raise ValueError('Select a Linux bridge')
    ipv4mode = data.get('ipv4mode', 'static')
    if ipv4mode not in ('static', 'dhcp', 'none'):
        raise ValueError('Choose static IPv4 or DHCP')
    address, cidr = '', ''
    if ipv4mode == 'static':
        interface = ipaddress.IPv4Interface(data.get('cidr') or data.get('address', ''))
        address, cidr = str(interface.ip), str(interface)
        if interface.ip.is_multicast or interface.ip.is_unspecified or interface.ip.is_loopback or interface.ip.is_link_local:
            raise ValueError('Choose a usable LAN IPv4 address')
    if not isinstance(data.get('hwaddr', ''), str):
        raise ValueError('MAC address must be text')
    hwaddr = data.get('hwaddr', '').strip().lower()
    if hwaddr and (not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', hwaddr) or
                   int(hwaddr[:2], 16) & 1 or hwaddr == '00:00:00:00:00:00'):
        raise ValueError('MAC address must be a valid unicast Ethernet address')
    raw_mtu = data.get('mtu')
    if isinstance(raw_mtu, bool):
        raise ValueError('Invalid MTU')
    if raw_mtu not in (None, '') and not re.fullmatch(r'[0-9]+', str(raw_mtu)):
        raise ValueError('Invalid MTU')
    mtu = int(raw_mtu) if raw_mtu not in (None, '') else 0
    if mtu and not 576 <= mtu <= 9216:
        raise ValueError('MTU must be between 576 and 9216')
    if data.get('firewall', 0) not in (0, 1, False, True):
        raise ValueError('Firewall must be 0 or 1')
    if ipv4mode == 'none' and 'interfaces' not in data:
        data = dict(data, interfaces={'net0': {'bridge': bridge, 'ipv4mode': 'none', 'cidr': '', 'hwaddr': hwaddr, 'mtu': mtu, 'firewall': int(data.get('firewall', 0))}})
    return dict(data, mode=mode, environment=environment, address=address, cidr=cidr,
                ipv4mode=ipv4mode, hwaddr=hwaddr, mtu=mtu, firewall=int(data.get('firewall', 0)))


def parse_ports(text):
    if not isinstance(text, str):
        raise ValueError('Ports must be text: one published:container[/tcp|udp] mapping per line')
    ports = []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r'\s*(\d+):(\d+)(?:/(tcp|udp))?\s*', line)
        if not match:
            raise ValueError('Invalid port mapping; use 8080:80 or 5353:53/udp')
        published, target = map(int, match.group(1, 2))
        if not 1 <= published <= 65535 or not 1 <= target <= 65535:
            raise ValueError('Port numbers must be between 1 and 65535')
        ports.append({'published': str(published), 'target': target, 'protocol': match[3] or 'tcp'})
    return ports


def image_compose(data):
    config = {'services': {'app': {
        'image': data['image'], 'restart': 'unless-stopped',
        'ports': worker.parse_ports(data.get('ports', '')), 'env_file': ['.env'],
    }}}
    if data.get('data_disk'):
        config['volumes'] = {'data': {}}
        config['services']['app']['volumes'] = [{'type': 'volume', 'source': 'data', 'target': data['data_disk'].get('target', '/data')}]
    return json.dumps(config)


def bind_ports(config, address, identifier, endpoints=None):
    """Normalize Compose's actual service ports; internal networks/volumes stay as supplied."""
    services = config.get('services')
    if not isinstance(services, dict) or not services:
        raise ValueError('Compose must define at least one service')
    published = set()
    for name, service in services.items():
        if service.get('network_mode'):
            raise ValueError(f'{name}: network_mode is incompatible with a dedicated project IP')
        if service.get('build'):
            raise ValueError(f'{name}: build contexts are not uploaded; use an image')
        if service.get('profiles'):
            raise ValueError(f'{name}: profiles are not supported; supply the services to deploy')
        for port in service.get('ports', []):
            if not isinstance(port, dict):
                raise ValueError('Compose returned an unsupported port format')
            port['host_ip'] = address
            if not port.get('published'):
                raise ValueError(f'{name}: specify a published port (for example 8080:80)')
            protocol = port.get('protocol', 'tcp')
            # Docker validates individual values and ranges when parsing Compose.
            selector = name + ':' + str(port['published']) + '/' + protocol
            network = next((key for key, value in (endpoints or {}).items() if selector in value.get('ports', '').split(',')), 'net0')
            binding = (network, str(port['published']), protocol)
            if binding in published:
                raise ValueError('Two services publish the same port on the project IP')
            published.add(binding)
        labels = service.get('labels') or {}
        labels = {key: value for key, value in labels.items() if not key.startswith('betterdocker.')}
        labels['betterdocker.id'] = identifier
        labels['betterdocker.preserved-bytes'] = '0'
        service['labels'] = labels
    return config


def compose_base(directory, identifier, filename='compose.runtime.json'):
    command = ['docker', 'compose', '--project-name', 'bd-' + identifier,
               '--project-directory', str(directory), '--env-file', str(directory / '.env'),
               '-f', str(directory / filename)]
    if (directory / 'ha.json').exists():
        runtime = read_json(directory / 'compose.runtime.json')
        override = directory / '.ha-compose.json'
        worker.write_json(override, {'services': {name: {'restart': 'no'} for name in runtime['services']}})
        os.chmod(override, 0o600)
        command.extend(['-f', str(override)])
    return command


def escape_literals(value):
    """Canonical Compose values must survive another interpolation pass."""
    if isinstance(value, str):
        return value.replace('$', '$$')
    if isinstance(value, list):
        return [escape_literals(item) for item in value]
    if isinstance(value, dict):
        return {key: escape_literals(item) for key, item in value.items()}
    return value


def compose_values(value):
    """Compose config output escapes dollars for reuse as another Compose file."""
    if isinstance(value, str):
        return value.replace('$$', '$')
    if isinstance(value, list):
        return [compose_values(item) for item in value]
    if isinstance(value, dict):
        return {key: compose_values(item) for key, item in value.items()}
    return value


@bounded
def prepare(data, identifier, directory, project_directory=None, use_images=True, settings=None):
    project_directory = project_directory or directory
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    source = data['compose'] if data['mode'] == 'compose' else worker.image_compose(data)
    from .security_errors import remember_environment
    remember_environment(data.get('environment', ''))
    if not worker.trusted_management():
        worker.validate_delegated_source(source, identifier, project_directory)
    (directory / 'compose.source.yaml').write_text(source)
    (directory / '.env').write_text(data.get('environment', ''))
    for name in ('compose.source.yaml', '.env'):
        os.chmod(directory / name, 0o600)
    command = worker.compose_base(directory, identifier, 'compose.source.yaml') + ['config', '--no-env-resolution', '--format', 'json']
    # Use the permanent project directory even when validating an edit in staging.
    command[command.index('--project-directory') + 1] = str(project_directory)
    # Canonical config may contain passwords; never send it to the task log.
    try:
        if worker.trusted_management():
            config = compose_values(json.loads(worker.capture(command)))
        else:
            from .parsing import parse
            config = compose_values(parse(source, data.get('environment', ''), project_directory, True, identifier))
    except subprocess.CalledProcessError as error:
        locations = sorted(set(re.findall(r'line [0-9]+', error.stderr or '')))
        location = ' (' + ', '.join(locations) + ')' if locations else ''
        raise ValueError('Invalid Compose configuration' + location + '. Check YAML, .env and referenced files.') from None
    if worker.trusted_management():
        features = set()
        for service in config.get('services', {}).values():
            if service.get('privileged'): features.add('privileged container')
            if any(str(service.get(k, '')).split(':')[0] in ('host', 'service', 'container') for k in ('pid', 'ipc', 'uts', 'network_mode')): features.add('shared namespace')
            from .hardening import CAPS, capabilities
            if capabilities(service.get('cap_add') or []) - CAPS: features.add('elevated capabilities')
            if service.get('runtime'): features.add('custom runtime')
            if any(o.startswith(('seccomp:', 'seccomp=', 'apparmor:unconfined', 'apparmor=unconfined')) for o in service.get('security_opt') or []): features.add('custom security profile')
            for mount in service.get('volumes') or []:
                if mount.get('type') == 'bind' and not Path(mount['source']).is_relative_to(worker.ROOT / identifier): features.add('host bind mount')
        if features:
            import sys
            print('Node administrator features: ' + ', '.join(sorted(features)), file=sys.stderr)
    for service in config.get('services', {}).values():
        remember_environment(service.get('environment'))
    config = worker.bind_ports(config, data['address'], identifier, data['interfaces']) if 'interfaces' in data else worker.bind_ports(config, data['address'], identifier)
    if 'interfaces' in data and all(endpoint['ipv4mode'] != 'dhcp' and endpoint.get('ipv6mode') not in ('auto', 'dhcp') for endpoint in data['interfaces'].values()):
        from .endpoints import bind_runtime
        config = bind_runtime(config, dict(data, id=identifier))
    worker.apply_log_defaults(config)
    creating = not (project_directory / 'request.json').exists()
    worker.project_limits.apply_defaults(config, project_directory, creating=creating)
    if node_runtime.load().rootless:
        from .network_security import rootless_resources
        rootless_resources(config)
        for service in config['services'].values():
            for mount in service.get('volumes', []):
                if mount.get('type') == 'bind':
                    worker.safe_bind(mount.get('source', ''), identifier)
    from . import hardening
    policy = hardening.mode(project_directory, creating=not (project_directory / 'request.json').exists())
    if policy == 'hardened':
        hardening.defaults(config)
    selected_settings = dict(worker.load_settings(project_directory) if settings is None else settings)
    for name, changes in data.get('resources', {}).items():
        if name not in config['services']:
            raise ValueError('Unknown Compose service: ' + name)
        if changes.get('disk') and not worker.rootfs_quota_support()['supported']:
            raise ValueError('Writable-layer quotas are not supported by this runtime')
        selected_settings[name] = worker.validate_settings({**worker.service_values(config['services'][name]), **selected_settings.get(name, {}), **changes})
    worker.apply_settings(config, selected_settings)
    if data.get('data_disk'):
        writable = [mount for service in config['services'].values() for mount in service.get('volumes', [])
                    if not mount.get('read_only') and mount.get('type') != 'tmpfs']
        if not writable:
            raise ValueError('A data disk requires a writable named volume or project directory')
        for mount in writable:
            source = mount.get('source', '')
            if mount.get('type') == 'volume':
                definition = config.get('volumes', {}).get(source, {})
                if not source or definition.get('external') or definition.get('driver_opts') or definition.get('driver', 'local') != 'local' or definition.get('name', 'bd-' + identifier + '_' + source) != 'bd-' + identifier + '_' + source:
                    raise ValueError('A data disk requires private local named volumes')
            elif mount.get('type') != 'bind' or not Path(source).is_relative_to(project_directory) or Path(source) == project_directory:
                raise ValueError('A data disk requires private project data directories')
    from .images import overrides
    if use_images:
        overrides(config, project_directory)
    worker.apply_storage(config, identifier)
    from . import hardening
    policy = hardening.mode(project_directory, creating=not (project_directory / 'request.json').exists())
    hardening.apply(config, node_runtime.load(), policy)
    if not worker.trusted_management() or policy == 'hardened':
        worker.validate_delegated_config(config, identifier)
    worker.project_limits.check_directory(project_directory, config, creating=creating)
    # config's result is already interpolated. Escape literal dollars before a second Compose read.
    node_runtime.check_resources(config)
    worker.write_json(directory / 'compose.runtime.json', escape_literals(config))
    os.chmod(directory / 'compose.runtime.json', 0o600)
    return config


@bounded
def create(data, node, identifier=None, hookscript=None, start=True):
    if node != worker.current_node():
        raise ValueError('The request was sent to the wrong node')
    if hookscript:
        if os.environ.get('BETTERDOCKER_TASK_USER', 'root@pam') != 'root@pam':
            raise ValueError('Changing the hookscript is only allowed for root@pam')
        worker.pve_hook(hookscript)
    identifier = worker.project_id(identifier) if identifier else uuid.uuid4().hex
    with worker.locked(identifier):
        if (worker.METADATA / (identifier + ".json")).exists() or (worker.ROOT / identifier).exists():
            raise ValueError("Project ID already exists")
        vmid = next((vmid for vmid, entry in worker.reserved_ids().items() if entry['id'] == identifier), None)
        if vmid is None:
            raise ValueError('DCT ID must be reserved through the Proxmox API before deployment')
        if any((worker.PVE_NODES / host.name / kind / f'{vmid}.conf').exists()
               for host in worker.PVE_NODES.iterdir() for kind in ('qemu-server', 'lxc')):
            raise ValueError(f'Guest ID {vmid} is already in use by VM or LXC')
        if 'interfaces' in data:
            from .endpoints import assign_macs
            data = dict(data, interfaces=assign_macs(data['interfaces'], identifier))
            data['hwaddr'] = data['interfaces']['net0']['hwaddr']
        worker.network_preflight(data)
        directory = worker.ROOT / identifier
        try:
            from . import hardening
            policy = hardening.mode(directory, creating=True)
            if policy == 'hardened':
                hardening.available(node_runtime.load())
            worker.project_limits.initialize(directory)
            worker.write_json(directory / hardening.FILE, {'mode': policy})
            config = worker.prepare(dict(data, address=data.get('address') or '0.0.0.0'), identifier, directory)
            if data.get('resources'):
                worker.write_json(directory / 'settings.json', {name: worker.service_values(config['services'][name]) for name in data['resources']})
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        (directory / 'snapshot-restored.json').unlink(missing_ok=True)
        worker.write_json(directory / 'request.json', {key: value for key, value in data.items() if key != 'resources'})
        info = {'id': identifier, 'vmid': vmid, 'node': node, 'name': data['name'], 'bridge': data['bridge'],
                'address': data['address'], 'status': 'creating', 'created': int(time.time()),
                'expected': sum(service.get('deploy', {}).get('replicas', 1) for service in config['services'].values()),
                'ipv4mode': data.get('ipv4mode', 'static'), 'cidr': data.get('cidr', ''),
                'interface': 'bd' + identifier[:12], 'mtu': data.get('mtu', 0), 'firewall': data.get('firewall', 0),
                'hwaddr': data.get('hwaddr') or '02:' + ':'.join(identifier[i:i+2] for i in range(0, 10, 2))}
        if 'interfaces' in data:
            info['interfaces'] = data['interfaces']
        info['runtime_mode'] = node_runtime.load().mode
        info['security_policy'] = policy
        from .authorization import remember_owner
        remember_owner(identifier)
        if hookscript:
            info['hookscript'] = hookscript
        worker.write_json(worker.METADATA / (identifier + '.json'), info)
        try:
            worker.ensure_address(info)
            worker.write_json(worker.METADATA / (identifier + '.json'), info)
            worker.rebind_runtime(directory, info['address'])
            worker.write_json(worker.METADATA / (identifier + '.json'), info)
            if start and not data.get('data_disk'):
                worker.guest_hook(info, 'pre-start')
                worker.expect_guest_hook(info, 'post-start')
                worker.prepare_firewall(info)
                worker.run(worker.compose_base(directory, identifier) + ['up', '-d'], timeout=1800)
                worker.finish_network_start(info)
                worker.guest_hook(info, 'post-start')
            else:
                worker.run(worker.compose_base(directory, identifier) + ['up', '--no-start'], timeout=1800)
            worker.sync_guest_runtime_state(info)
            worker.refresh(node)
        except Exception:
            info['status'] = 'error'
            worker.write_json(worker.METADATA / (identifier + '.json'), info)
            print(f'Project {identifier} retained for diagnosis; open its Docker screen.', file=sys.stderr)
            raise
    if data.get('data_disk'):
        try:
            worker.project_storage_limit(identifier, node, data['data_disk']['size_mib'], storage=data['data_disk']['storage'])
            if start:
                worker.action(identifier, node, 'start')
        except Exception:
            info['status'] = 'error'
            worker.write_json(worker.METADATA / (identifier + '.json'), info)
            raise
    print(f"Created {data['name']} at {info['address']}")


@bounded
def update(identifier, node, data, digest=None):
    with worker.locked(identifier):
        existing = worker.detail(identifier, node)
        worker.assert_configuration_digest(identifier, node, digest)
        if data.get('vmid') and data['vmid'] != existing.get('vmid'):
            raise ValueError('DCT ID cannot be changed during deployment edits')
        previous = existing['deployment']
        if data.get('resources'):
            raise ValueError('Use Resources to edit existing service limits')
        if previous.get('data_disk'):
            if 'data_disk' in data and data['data_disk'] != previous['data_disk']:
                raise ValueError('Use Resources to edit the managed data disk')
            data['data_disk'] = previous['data_disk']
        elif 'data_disk' in data:
            raise ValueError('Use Resources to add a managed data disk')
        if 'interfaces' in previous:
            if 'interfaces' in data and data['interfaces'] != previous['interfaces']:
                raise ValueError('Use the network editor to change interfaces')
            data['interfaces'] = previous['interfaces']
        for key in ('bridge', 'name', 'ipv4mode', 'hwaddr', 'mtu', 'firewall'):
            default = 'static' if key == 'ipv4mode' else 0 if key in ('mtu', 'firewall') else ''
            if data.get(key, default) != previous.get(key, default):
                raise ValueError('Network settings cannot be changed during redeployment')
        for key in ('bridge', 'name'):
            if data[key] != existing[key]:
                raise ValueError('Project name, bridge and IP cannot be changed during redeployment')
        if data.get('ipv4mode', 'static') == 'static' and data['address'] != existing['address']:
            raise ValueError('The project IP cannot be changed during redeployment')
        worker.require_stopped(worker.container_records(identifier))
        directory = worker.ROOT / identifier
        if worker.load_pending(directory) or worker.load_pending_network(directory):
            raise ValueError('Apply or revert pending changes before editing deployment')
        with tempfile.TemporaryDirectory(prefix='betterdocker-update-', dir=worker.ROOT) as folder:
            staging = Path(folder)
            config = worker.prepare(dict(data, address=existing.get('address') or '0.0.0.0'), identifier, staging, project_directory=directory, use_images=False)
            worker.check_protected_layout(existing, read_json(directory / 'compose.runtime.json'),
                                   read_json(staging / 'compose.runtime.json'))
            resolving = read_json(staging / 'compose.runtime.json')
            for service in resolving['services'].values():
                for entry in service.get('env_file') or []:
                    if isinstance(entry, dict) and Path(entry.get('path', '')).name == '.env':
                        entry['path'] = str(staging / '.env')
            worker.write_json(staging / '.resolve-compose.json', resolving)
            command = worker.compose_base(staging, identifier, '.resolve-compose.json') + ['config', '--format', 'json']
            command[command.index('--project-directory') + 1] = str(directory)
            resolved = compose_values(json.loads(worker.capture(command)))
            from .deployment_edit import apply
            apply(existing, data, config, resolved, staging)
        worker.refresh(node)


def restore(node):
    from .recovery import DockerUnavailable
    with worker.locked():
        deferred = set()
        for info in worker.summaries():
            if info['node'] == node and info.get('id'):
                try:
                    worker.recover_storage_transaction(info['id'])
                except DockerUnavailable as error:
                    deferred.add(info['id'])
                    print(f"DCT {info['id']} recovery deferred: {error}", file=sys.stderr)
        for path in worker.ROOT.glob('*/storage.json'):
            metadata = worker.METADATA / (path.parent.name + '.json')
            if path.parent.name not in deferred and metadata.exists() and read_json(metadata)['node'] == node:
                worker.storage_mount(path.parent.name)
        for info in worker.summaries():
            if info['node'] == node:
                if info.get('id') in deferred:
                    continue
                # A fenced node can boot with stale cluster metadata. The HA
                # agent owns bringing its endpoint back, just as it owns Start.
                if info.get('ha_recovery') or (info.get('id') and (worker.ROOT / info['id'] / 'ha.json').exists()):
                    continue
                try:
                    if info.get('id') and worker.recover_network_transaction(info['id'], node):
                        info = read_json(worker.METADATA / (info['id'] + '.json'))
                except DockerUnavailable as error:
                    print(f"DCT {info['id']} recovery deferred: {error}", file=sys.stderr)
                    continue
                worker.ensure_address(info, wait=False)


@bounded
def preview(data, identifier=None, resources_only=False):
    identifier = worker.project_id(identifier) if identifier else uuid.uuid4().hex
    if resources_only:
        data = {key: value for key, value in data.items() if key not in ('interfaces', 'cidr', 'hwaddr', 'mtu', 'firewall')}
        # Keep published ports unresolved, as in ordinary DHCP preflight; no address is allocated.
        data.update(bridge='vmbr0', ipv4mode='dhcp', address='')
    with tempfile.TemporaryDirectory(prefix='betterdocker-preview-') as folder:
        config = worker.prepare(dict(worker.validate(data), address=data.get('address') or '0.0.0.0'), identifier,
                         Path(folder), project_directory=worker.ROOT / identifier)
        # Deliberately return only a plan, never expanded env values or secrets.
        quota = worker.rootfs_quota_support()
        return [{'service': name, 'image': service.get('image', ''),
                 'replicas': service.get('deploy', {}).get('replicas', 1),
                 'resources': {key: value for key, value in worker.service_values(service).items() if key in ('cpus', 'cpuunits', 'memory', 'swap', 'disk')},
                 'resource_defaults': [key for key, specified in (
                     ('cpus', any(key in service for key in ('cpus', 'cpu_quota', 'cpu_period')) or 'cpus' in service.get('deploy', {}).get('resources', {}).get('limits', {})),
                     ('memory', 'mem_limit' in service or 'memory' in service.get('deploy', {}).get('resources', {}).get('limits', {})),
                     ('swap', 'memswap_limit' in service or 'mem_limit' in service or 'memory' in service.get('deploy', {}).get('resources', {}).get('limits', {})),
                 ) if not specified],
                 'rootfs_quota': bool(quota['supported']),
                 'ports': service.get('ports', []),
                 'mounts': [{'type': m.get('type'), 'target': m.get('target'),
                             'read_only': m.get('read_only', False)} for m in service.get('volumes', [])]}
                for name, service in config['services'].items()]


def reset_settings(identifier, node, service, digest=None):
    with worker.locked(identifier):
        info = worker.detail(identifier, node)
        worker.assert_configuration_digest(identifier, node, digest)
        directory = worker.ROOT / identifier
        settings = worker.load_settings(directory)
        if service not in settings:
            if service in worker.load_pending(directory):
                worker.require_stopped([c for c in worker.container_records(identifier) if c['service'] == service])
                pending = worker.load_pending(directory)
                pending.pop(service, None)
                worker.save_pending(directory, pending)
            return
        original = read_text(directory / 'compose.runtime.json')
        settings.pop(service)
        worker.require_stopped([c for c in worker.container_records(identifier) if c['service'] == service])
        with tempfile.TemporaryDirectory(prefix='betterdocker-reset-', dir=worker.ROOT) as folder:
            staging = Path(folder)
            worker.prepare(dict(info['deployment'], address=info.get('address') or '0.0.0.0'), identifier, staging, directory, settings=settings)
            candidate = read_json(staging / 'compose.runtime.json')
            worker.check_protected_layout(info, json.loads(original), candidate)
        # Only the selected service returns to Compose defaults.
        config = json.loads(original)
        config['services'][service] = candidate['services'][service]
        pending = worker.load_pending(directory)
        pending.pop(service, None)
        if any(c['service'] == service for c in worker.container_records(identifier)):
            from .service_recreate import replace
            replace(info, service, config, settings, pending)
        else:
            worker.write_json(directory / 'compose.runtime.json', config)
            try:
                worker.run(worker.compose_base(directory, identifier) + ['up', '--no-start', '--no-deps', service], timeout=1800)
            except Exception:
                (directory / 'compose.runtime.json').write_text(original)
                raise
            worker.write_json(directory / 'settings.json', settings)
            worker.save_pending(directory, pending)
        worker.refresh(node)


# Projects exports these operations, so bind it after defining them.
from . import projects as worker
