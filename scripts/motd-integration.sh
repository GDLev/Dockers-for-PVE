#!/bin/sh
# Login notice (update-motd.d): report an inactive Dockers for PVE integration
# until it is repaired. Inactive integration leaves DCT IDs unreserved.
[ -x /usr/local/lib/betterdocker/patch.py ] || exit 0
python3 /usr/local/lib/betterdocker/patch.py status >/dev/null 2>&1 && exit 0
# DEB installations document the packaged copy; install.sh installations the cached release.
if [ "$(dpkg-query -W -f='${db:Status-Status}' proxmox-betterdockers 2>/dev/null)" = installed ]; then
    repair=/opt/betterdocker/start.sh
else
    repair=/var/lib/betterdocker/installer/source/start.sh
fi
cat <<NOTICE

WARNING: The Dockers for PVE integration is inactive on this node.
DCT containers keep running, but DCT IDs are not reserved: do not create VMs
or CTs until it is repaired. Update Dockers for PVE if this Proxmox VE version
is not supported yet, then run: bash $repair repair

NOTICE
