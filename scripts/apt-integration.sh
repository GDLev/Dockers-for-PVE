#!/bin/bash
# Run by APT after each dpkg run (DPkg::Post-Invoke). Proxmox VE updates replace
# the native files that Dockers for PVE extends. Reapply the integration from the
# verified cached release, as dpkg triggers do for DEB installations.
# This hook never makes an APT run fail.
set -u

source=${BETTERDOCKER_CACHED_SOURCE:-/var/lib/betterdocker/installer/source}
library=${BETTERDOCKER_LIBRARY:-/usr/local/lib/betterdocker}
marker=${BETTERDOCKER_INSTALLED_MARKER:-/usr/share/perl5/PVE/API2/BetterDocker.pm}
lock=${BETTERDOCKER_INSTALL_LOCK:-/run/lock/betterdocker-install.lock}

# Not installed, already uninstalled, or no verified release cached.
[[ -f $marker && -f $source/start.sh ]] || exit 0
# DEB installations reapply through dpkg triggers.
[[ $(dpkg-query -W -f='${db:Status-Status}' proxmox-betterdockers 2>/dev/null) == installed ]] && exit 0
# The installer runs APT itself and applies the integration when it finishes.
flock -n "$lock" true 2>/dev/null || exit 0
# Nothing to do unless an update replaced an extended native file.
python3 "$library/patch.py" status >/dev/null 2>&1 && exit 0

if ! python3 "$source/scripts/dctlib/requirements.py" host >/dev/null 2>&1; then
    echo 'WARNING: Dockers for PVE does not support this Proxmox VE version yet. Its PVE integration stays inactive and DCT containers keep running. DCT IDs are not reserved while inactive: do not create VMs or CTs until Dockers for PVE is updated and repaired.' >&2
    exit 0
fi
echo 'Dockers for PVE: reapplying the PVE integration after the Proxmox VE update.'
# Repair never installs packages; package-configure mode also keeps Docker setup from calling APT.
if ! BETTERDOCKER_PACKAGE_CONFIGURE=1 bash "$source/start.sh" repair </dev/null; then
    echo "WARNING: Reapplying Dockers for PVE after the Proxmox VE update failed. Run: bash $source/start.sh repair" >&2
fi
exit 0
