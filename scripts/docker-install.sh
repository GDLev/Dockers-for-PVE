#!/usr/bin/env bash
# Install the host engine. Preserve existing Docker installations and daemon settings,
# except for adding ip-forward-no-drop when it is not set.
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive
MODE=${1:-rootful}
require_compose() {
    local installed
    installed=$(docker compose version --short)
    installed=${installed#v}
    if [[ ! $installed =~ ^[0-9]+\.[0-9]+\.[0-9]+([+][[:alnum:].-]+)?$ ]] || [[ $(printf '%s\n' 5.6.0 "$installed" | sort -V | head -n1) != 5.6.0 ]]; then
        echo 'Docker Compose 5.6.0 or newer is required. Upgrade the Compose plugin before installing BetterDockers; older parsers can retain stale .env values during deployment edits.' >&2
        exit 1
    fi
}

setup_repository() {
    if [[ ${BETTERDOCKER_PACKAGE_CONFIGURE:-0} == 1 ]]; then
        echo 'Package configuration cannot install Docker dependencies inside dpkg. Repair Docker and retry.' >&2
        exit 1
    fi
    local arch
    . /etc/os-release
    [[ "$ID" == debian && "$VERSION_ID" == 13 ]] || { echo 'Debian 13 required'; exit 1; }
    apt-get install -y ca-certificates curl
    install -m 0755 -d /etc/apt/keyrings
    curl --retry 5 -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    arch=$(dpkg --print-architecture)
    cat > /etc/apt/sources.list.d/docker.sources <<SOURCES
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: ${VERSION_CODENAME}
Components: stable
Architectures: ${arch}
Signed-By: /etc/apt/keyrings/docker.asc
SOURCES
    apt-get update
}

# Docker sets the filter-FORWARD policy to DROP when it enables IP forwarding.
# PVE passes bridged guest traffic through that chain, so every VM and CT on the
# node would lose its network after a reboot. Configure this in both modes: the
# first docker-ce upgrade can enable the rootful engine on a rootless node.
# Docker older than 28 does not start with this option. Call this only without an
# engine or after the version check.
keep_forwarding_policy() {
    python3 - "${BETTERDOCKER_DOCKER_CONFIG:-/etc/docker/daemon.json}" <<'PY'
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

OPTION = 'ip-forward-no-drop'
unit = subprocess.run(['systemctl', 'show', '-p', 'ExecStart', '--value', 'docker.service'], capture_output=True, text=True)
start = unit.stdout if unit.returncode == 0 else ''
flag = re.search(r'--' + OPTION + r'(?:=([^\s;]+))?(?=[\s;]|$)', start)
if flag:
    # dockerd refuses to start when a flag is repeated in its configuration file.
    if (flag[1] or 'true').lower() not in ('1', 't', 'true'):
        print('WARNING: docker.service disables ' + OPTION + '. Docker can block the network of all VMs and CTs.', file=sys.stderr)
    sys.exit(0)
custom = re.search(r'--config-file[= ]([^\s;]+)', start)
path = Path(os.path.realpath(custom[1] if custom else sys.argv[1]))
try:
    config = json.loads(path.read_text() or '{}') if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError('expected a JSON object')
except ValueError as error:
    print('WARNING: ' + str(path) + ' is not valid (' + str(error) + '). Repair it and set "' + OPTION + '": true, '
          'or Docker can block the network of all VMs and CTs.', file=sys.stderr)
    sys.exit(0)
if OPTION in config:
    if config[OPTION] is not True:
        print('WARNING: ' + str(path) + ' disables ' + OPTION + '. Docker can block the network of all VMs and CTs.', file=sys.stderr)
    sys.exit(0)
config[OPTION] = True
path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.daemon.json.')
try:
    with os.fdopen(descriptor, 'w') as output:
        output.write(json.dumps(config, indent=2) + '\n')
        output.flush()
        os.fsync(output.fileno())
    if path.exists():
        current = path.stat()
        os.chown(temporary, current.st_uid, current.st_gid)
        os.chmod(temporary, current.st_mode & 0o7777)
    else:
        os.chmod(temporary, 0o644)
    os.replace(temporary, path)
except BaseException:
    Path(temporary).unlink(missing_ok=True)
    raise
print('Set ' + OPTION + ' in ' + str(path) + '. It applies when Docker next starts.')
PY
}

# An already blocked chain may be the administrator's choice, so only report it.
report_forwarding_policy() {
    local rules
    command -v iptables >/dev/null || return 0
    # Read everything first: with pipefail, grep -q can fail the pipeline on a long chain.
    rules=$(iptables -w 5 -S FORWARD 2>/dev/null) || return 0
    if [[ $'\n'$rules$'\n' == *$'\n-P FORWARD DROP\n'* ]]; then
        echo 'WARNING: The iptables FORWARD policy is DROP, which can block the network of all VMs and CTs. If Docker set it, run: iptables -P FORWARD ACCEPT' >&2
    fi
}

# The docker-ce package cannot record the state of masked units during a new
# rootless installation, so its first upgrade would enable the rootful engine.
# Record units that are disabled now, as the package does on later upgrades.
keep_rootful_engine_disabled() {
    local unit enabled=0
    for unit in docker.service docker.socket; do
        case $(systemctl is-enabled "$unit" 2>/dev/null || true) in
            disabled)
                DPKG_MAINTSCRIPT_PACKAGE=docker-ce deb-systemd-helper update-state "$unit" ||
                    echo "WARNING: Cannot record that $unit is disabled. A Docker upgrade can enable it." >&2 ;;
            enabled) enabled=1 ;;
        esac
    done
    # Other workloads may use an enabled engine, so leave it to the administrator.
    if (( enabled )); then
        echo 'The rootful Docker engine is enabled. Rootless mode does not use it. If nothing else does, run: systemctl disable --now docker.service docker.socket'
    fi
}

install_rootless_packages() (
    masked=()
    installing=0
    cleanup() {
        local status=$?
        trap - EXIT
        set +e
        if (( installing )) && ! systemctl disable docker.service docker.socket; then
            echo 'Cannot disable the newly installed rootful Docker units; keeping them masked.' >&2
            exit 1
        fi
        if (( ${#masked[@]} )); then
            systemctl unmask "${masked[@]}" || status=1
        fi
        exit "$status"
    }
    if ! command -v docker >/dev/null; then
        if command -v dockerd >/dev/null || systemctl is-active --quiet docker.service docker.socket; then
            echo 'Existing Docker daemon has no client. Repair its binaries before installing rootless support.' >&2
            exit 1
        fi
        trap cleanup EXIT
        # Persistent masks also prevent a host-root daemon starting after a
        # power loss during apt. Remove only masks created by this invocation.
        for unit in docker.service docker.socket; do
            if [[ $(systemctl is-enabled "$unit" 2>/dev/null || true) != masked* ]]; then
                systemctl mask "$unit" || exit $?
                masked+=("$unit")
            fi
        done
        installing=1
    fi
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras docker-compose-plugin || exit $?
)

if [[ "$MODE" == rootless ]]; then
    if ! command -v dockerd-rootless.sh >/dev/null || ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
        setup_repository
        if command -v docker >/dev/null && ! dpkg-query -W docker-ce >/dev/null 2>&1; then
            echo 'Existing Docker distribution lacks rootless support. Install compatible rootless binaries explicitly.' >&2
            exit 1
        fi
        # The packages can start the rootful engine, so configure it first.
        if command -v docker >/dev/null; then
            python3 "$(dirname -- "${BASH_SOURCE[0]}")/dctlib/requirements.py" binaries
        fi
        keep_forwarding_policy
        install_rootless_packages
    fi
    require_compose
    python3 "$(dirname -- "${BASH_SOURCE[0]}")/dctlib/requirements.py" binaries
    keep_forwarding_policy
    report_forwarding_policy
    keep_rootful_engine_disabled
    echo 'Using rootless Docker binaries; the installer configures the dedicated user service.'
    exit 0
fi
[[ "$MODE" == rootful ]] || { echo 'Choose rootful or rootless' >&2; exit 2; }
if command -v docker >/dev/null && docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    require_compose
    python3 "$(dirname -- "${BASH_SOURCE[0]}")/dctlib/requirements.py" binaries
    keep_forwarding_policy
    report_forwarding_policy
    echo 'Using the existing Docker Engine and Compose.'
    exit 0
fi
setup_repository
if command -v docker >/dev/null; then
    python3 "$(dirname -- "${BASH_SOURCE[0]}")/dctlib/requirements.py" binaries
    keep_forwarding_policy
    # Do not replace an existing engine with a different package distribution.
    apt-get install -y docker-compose-plugin
else
    # Installing docker-ce starts the engine.
    keep_forwarding_policy
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker
docker info >/dev/null
docker compose version
require_compose
python3 "$(dirname -- "${BASH_SOURCE[0]}")/dctlib/requirements.py" binaries
report_forwarding_policy
