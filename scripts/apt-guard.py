#!/usr/bin/python3
"""APT DPkg::Pre-Install-Pkgs guard: refuse a pve-manager version this release does not support.

On an unsupported PVE series the native files lose the integration, so DCT ID
reservations and guest-creation checks stop working. While DCTs exist, refuse
the upgrade before APT changes anything, and also when the cluster filesystem is
not mounted and the DCTs cannot be counted. Reads the version 2 hook protocol.
"""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

OVERRIDE = 'BETTERDOCKER_ALLOW_UNSUPPORTED_PVE'
PVE_CONFIG = '/etc/pve'


def planned_pve_manager(lines):
    """Return the pve-manager version APT is about to install, or None."""
    lines = iter(lines)
    if next(lines, '').strip() != 'VERSION 2':
        return None
    for line in lines:  # configuration dump, ends with an empty line
        if not line.strip():
            break
    for line in lines:
        fields = line.split()
        if len(fields) >= 5 and fields[0] == 'pve-manager' and fields[3] != '-' and fields[4] != '**REMOVE**':
            return fields[3]
    return None


def main():
    version = planned_pve_manager(sys.stdin.read().splitlines())
    if version is None:
        return 0
    from dctlib.requirements import supported_pve
    if supported_pve('pve-manager/' + version):
        return 0
    notice = ('Dockers for PVE does not support pve-manager ' + version + '. After this upgrade its PVE integration '
              'is inactive: DCT IDs are not reserved and PVE can give a DCT\'s ID to a new VM or CT.')
    # An unmounted cluster filesystem shows no DCTs; treat the inventory as unknown.
    if os.path.ismount(PVE_CONFIG):
        from dctlib.integration import check_uninstall
        try:
            check_uninstall()
            print('WARNING: ' + notice + ' No DCTs exist on the cluster, so the upgrade continues.', file=sys.stderr)
            return 0
        except ValueError:
            pass
    else:
        notice += ' ' + PVE_CONFIG + ' is not mounted, so the DCT inventory cannot be checked.'
    if os.environ.get(OVERRIDE) == '1':
        print('WARNING: ' + notice + ' Continuing because ' + OVERRIDE + '=1.', file=sys.stderr)
        return 0
    print('ERROR: ' + notice + '\nThe upgrade was stopped before any package changed. Update Dockers for PVE to a '
          'release that supports this Proxmox VE version first. To upgrade anyway, run APT again with '
          + OVERRIDE + '=1.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:  # A guard bug must not break APT.
        print('WARNING: Dockers for PVE could not check the planned Proxmox VE version: ' + str(error), file=sys.stderr)
        sys.exit(0)
