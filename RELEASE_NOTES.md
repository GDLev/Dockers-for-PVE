# Release notes

## 0.20.5 (prerelease)

- Prevent Docker from blocking the network of all VMs and CTs on the node after a reboot. The installer now sets `ip-forward-no-drop` in `/etc/docker/daemon.json` in both runtime modes and for an existing Docker Engine; previously it did so only for a new rootful installation. Rootless nodes were affected after a `docker-ce` upgrade, which can enable the unused rootful engine.
- A `docker-ce` upgrade no longer enables the unused rootful engine on rootless nodes where it is disabled. If it is already enabled, the installer reports it and leaves it running, because other workloads may use it.
- Existing nodes: install this version before the next reboot. Repair with an earlier version does not add the setting. Other settings in `daemon.json` and an explicit `ip-forward-no-drop` value are kept. If the network is already blocked, the installer reports it; run `iptables -P FORWARD ACCEPT` to restore it.

## 0.20.4 (prerelease)

- Set a VLAN tag in the DCT creation wizard, with an optional IPv4 gateway for tagged static addresses. Without a gateway, including with DHCP, replies use host routes. The API accepts `tag` and `gw` in a deployment; see `API_DOCS.md`.
- DCTs on the same bridge and VLAN tag share one managed 802.1Q device, which is removed with the last DCT that uses it. Previously, a second DCT on the same tag failed because the VLAN device already existed.
- Removing a DCT no longer deletes another DCT's routing rules that share the same priority.
- A host VLAN device that is down stops the deployment with an error naming the device. Dockers for PVE never changes its state.
- A private VLAN device created by an earlier release is reported with the DCT that holds it. Reapplying that DCT's network settings releases the device for sharing.
- Deployment edits keep the VLAN tag and gateway.

## 0.20.3 (prerelease)

- Support Proxmox VE 9.3 with pve-manager 9.3.1 or newer, alongside PVE 9.2 with pve-manager 9.2.21 or newer.
- Proxmox VE and Dockers for PVE can be upgraded in either order from 0.20.3 on. The DEB package no longer sets an upper pve-manager version, so a PVE upgrade never makes APT hold PVE back or propose removing the extension.
- Reapply the integration automatically after Proxmox VE updates on installations made with `install.sh`, through an APT hook, as DEB installations already did through package triggers. Previously, a PVE update left the integration inactive until a manual repair.
- Stop an upgrade to a Proxmox VE version this release does not support while DCTs exist, before APT changes any package. On such a version the integration would be inactive, so DCT IDs would not be reserved and PVE could give a DCT's ID to a new VM or CT. Update Dockers for PVE first, or set `BETTERDOCKER_ALLOW_UNSUPPORTED_PVE=1` to upgrade anyway. Without DCTs, the upgrade continues with a warning. If `/etc/pve` is not mounted, the DCTs cannot be counted and the upgrade stops.
- If the integration is inactive anyway, the PVE update no longer fails because of the extension, and a login notice on the node reports it until it is repaired.
- Nodes still on 0.20.2: update Dockers for PVE to 0.20.3 before upgrading PVE to 9.3, because 0.20.2 does not accept PVE 9.3. If PVE was upgraded first, run the 0.20.3 installer to restore the integration; no reinstall is needed. With the DEB package, decline any proposal to remove `proxmox-betterdockers`, install the 0.20.3 package, then finish the PVE upgrade.
- Add a PVE 9.3 native-file fixture. Every native integration applies, reapplies and removes cleanly on the 9.3.1 files.

## 0.20.2 (prerelease)

- Configure the pinned release signing key automatically on first installation. The README installation command now works without a separate trust-setup step.
- Preserve existing trust files and stop with a readable error when they are incomplete, unsafe or inconsistent.

Release signatures and artifact checksums remain mandatory. The first installer download relies on GitHub HTTPS. Manual independent key verification remains available.

## 0.20.1 (prerelease)

- Add **Migrate** to the installer for conversion between rootful and rootless Docker, with prerequisite checks, explicit confirmation and recovery commands.
- Show the migration journal before guest operations so it remains available if conversion fails.
- Use the Dockers for PVE name in the installer and document migration through its menu.

Back up and stop DCTs before migration. Guests remain stopped after conversion. This is a prerelease for small, non-critical installations.

## 0.20.0 (prerelease)

The first Dockers for Proxmox VE prerelease integrates Compose projects into PVE as DCT guests, with rootful or rootless Docker, guest permissions, resource controls, networking, storage, snapshots, PBS backup/restore and cluster operations.

This is a prerelease for small, non-critical installations. Read the [requirements and security notes](README.md) and [security model](SECURITY.md) before installation. It is not recommended for production or hostile multi-tenant workloads.
