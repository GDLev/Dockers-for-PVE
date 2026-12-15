#!/bin/sh
# Login notice (update-motd.d): report an inactive Dockers for PVE integration
# until it is repaired. Inactive integration leaves DCT IDs unreserved.
[ -x /usr/local/lib/betterdocker/patch.py ] || exit 0
python3 /usr/local/lib/betterdocker/patch.py status >/dev/null 2>&1 && exit 0
cat <<'NOTICE'

WARNING: The Dockers for PVE integration is inactive on this node.
DCT containers keep running, but DCT IDs are not reserved: do not create VMs
or CTs until it is repaired. Update Dockers for PVE if this Proxmox VE version
is not supported yet, then run: bash /var/lib/betterdocker/installer/source/start.sh repair

NOTICE
