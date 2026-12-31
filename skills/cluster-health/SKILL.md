---
name: cluster-health
description: Check the health of the Proxmox cluster itself through mcp-proxmox-secure (quorum, nodes, HA, replication, storage, recent task failures, node updates), plan node maintenance one node at a time, and grow a ZFS pool that sits on LVM.
---

# Cluster health

Read-only unless the user asks for maintenance. Report findings ranked by impact.

## Checklist

1. `cluster_status`: quorum, nodes online. Lost quorum or a node offline comes first.
2. `list_guests`: guests stopped that should run, guests on an unexpected node after a failover.
3. `replication_status`: failed jobs, last sync time, error text. A job failing with "No common base snapshot" usually means the guest was recreated while the job survived; check `storage_content` on the target node for an old volume before proposing to recreate the job (`replication_create`) or to run it (`replication_run`).
4. `node_storage` per node: storages close to full, ZFS pools that are not ONLINE or have errors, unassigned space in LVM volume groups. Then `storage_content` on each storage that matters: unexpected volumes, orphaned disks of destroyed guests. Report; deleting is not something these tools do.
5. `recent_tasks` with errors: failed backups, migrations, starts. `task_log` for the details.
6. `node_updates` per node: pending updates on the hypervisors.
7. `node_journal` when a node shows problems. What only a shell can show (sensors, SMART) needs `node_run_command`, if it exists, and an approval each time: join the reads you need in one command.

## Growing a ZFS pool

Only when `node_zfs_grow` exists, and the user wants more space in a pool that sits on an LVM volume.

1. `node_storage`: the pool is ONLINE, its device is an LVM volume and the volume group has unassigned space.
2. Tell the user it cannot be undone: a pool never shrinks, and that space is lost to LVM (thin pools, other volumes). Agree on the size; do not take everything by default. Deleting what is not needed may be enough.
3. `node_zfs_grow`. If it fails saying the volume already grew, do not request it again: give the user the command from the result.
4. `node_storage` again: the pool shows the new size and is ONLINE.

## Node maintenance

Only when the server has node maintenance installed (`node_upgrade`, `node_maintenance_status`).

1. One node at a time. Never start a second node while the first is in maintenance or needs a reboot.
2. Before: the other nodes are online, quorum holds, and the remaining nodes have room (memory) for the HA guests that will move. `node_upgrade` warns about memory; read that warning to the user.
3. `node_upgrade` with `explanation` and `reason`. Then `node_maintenance_status` until it finishes. It reports whether a reboot is needed.
4. After: `cluster_status`, `replication_status` and `list_guests` again before the next node.
