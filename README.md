<div align="center">

# mcp-proxmox-secure

**Let AI assistants debug your Proxmox guests. Changes only run after you approve them in Telegram.**

[![CI](https://github.com/felipegodoycc/mcp-proxmox-secure/actions/workflows/ci.yml/badge.svg)](https://github.com/felipegodoycc/mcp-proxmox-secure/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/felipegodoycc/mcp-proxmox-secure)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Proxmox VE](https://img.shields.io/badge/Proxmox%20VE-9-E57000?logo=proxmox&logoColor=white)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6E56CF)](https://modelcontextprotocol.io)
[![Stars](https://img.shields.io/github/stars/felipegodoycc/mcp-proxmox-secure?style=social)](https://github.com/felipegodoycc/mcp-proxmox-secure/stargazers)

**English** · [Español](README.es.md)

</div>

<p align="center"><img src="docs/img/flow.svg" alt="Flow of a read and of a change through mcp-proxmox-secure" width="100%"></p>

An [MCP](https://modelcontextprotocol.io) server that lets Claude and other AI assistants **look inside your Proxmox VE guests and fix what runs there**: read logs, service status, containers and pending updates on their own, and restart services, upgrade packages or run commands **only after you approve the exact action in Telegram**, with a snapshot taken first.

Built for homelabs and small clusters where you want an assistant to do the debugging legwork, without handing it root.

## Why another Proxmox MCP

Most Proxmox MCP servers gate writes with a `confirm: true` argument. The model sets that argument itself, so nobody actually confirms anything: a log line crafted to look like an instruction can make the model ask for an action *and* confirm it. The [MCP specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) says there should be a human in the loop able to deny tool calls, and that tool annotations are only hints.

mcp-proxmox-secure moves the decision out of the model's channel:

- **Reads run freely**, but only through fixed, validated commands. The guest enforces the same allowlist, so even a stolen read key cannot change anything.
- **Changes never run without your approval.** They are queued, sent to you on Telegram with the exact command, and run only when an allowed Telegram user presses *Approve* before the request expires. A replayed or doubled button press runs nothing. The tool call tells the client that approval is needed and waits up to one minute for the result; after that it returns the action id, the request stays valid, and the client checks with `action_status`.
- **A snapshot is taken before every approved change** inside a guest, so you can roll back in one step. The server deletes its own automatic snapshots after a few days.
- **Everything is audited**: one JSON line per call on the server, the Proxmox task log for API actions, and the guest's journal for every command it receives.

It works the same with interactive clients (Claude Code, Claude Desktop) and unattended agents (n8n, your own bots), because approval does not depend on the client's UI.

## How it works

The diagram at the top shows both paths: reads go straight to Proxmox, the guest or Home Assistant, while changes wait in a queue until you approve them in Telegram and a snapshot is taken.

Each guest gets two locked-down SSH users. Their keys are pinned in `authorized_keys` to one script each, only accepted from the MCP server's IP:

| User | Script | Can do |
| --- | --- | --- |
| `mcp-read` | `mcp-guest-read` | A fixed list of read verbs (systemd, journal, Docker, resources, apt, allowlisted log files). Anything else is refused. |
| `mcp-ops` | `mcp-guest-ops` | Any command as root. The server only uses this key after an approval. |

## Tools

| Level | Tools | Approval |
| --- | --- | --- |
| 0, read | `mcp_version`, `cluster_status`, `list_guests`, `cluster_ha_rules`, `replication_status`, `recent_tasks`, `task_log`, `node_journal`, `node_updates`, `guest_snapshots`, `guest_config`, `mcp_permissions`, `guest_services`, `guest_journal`, `guest_docker`, `guest_resources`, `guest_updates`, `guest_log`, `storage_content`, `node_storage`, `action_status` | None |
| 1, low impact | `guest_start`, `guest_snapshot` | None, audited |
| 2, impact | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command`, `guest_power` (shutdown, reboot), `guest_rollback`, `guest_configure`, `guest_resize_disk`, `replication_create`, `replication_run`, `cluster_ha_rule_set`, `mcp_update` | Telegram, snapshot first for commands |
| 3, nodes (optional) | `node_maintenance_status` (read), `node_upgrade` | Telegram for `node_upgrade`; see [Node maintenance](#node-maintenance-optional) |
| 3, node storage (optional) | `node_zfs_grow` | Telegram, not reversible; see [Growing a ZFS pool](#growing-a-zfs-pool-optional) |
| 3, node shell (optional) | `node_run_command` | Telegram, exact text, **no snapshot**; see [Commands on the nodes](#commands-on-the-nodes-optional) |
| LXC creation (optional) | `lxc_create_options` (read); `lxc_template_download`, `lxc_create`, `lxc_pair` | Telegram, except the read; see [Creating LXC containers](#creating-lxc-containers-optional) and [Pairing existing containers](#pairing-existing-containers-optional) |
| 3, whole cluster | `cluster_shutdown`, `cluster_ha_restore` | Telegram; see [Planned cluster shutdown](#planned-cluster-shutdown) |
| Home Assistant OS (optional) | `ha_status`, `ha_updates`, `ha_log` (read); `ha_update_install`, `ha_app_restart`, `ha_restart`, `ha_backup` | Telegram for changes, snapshot of the VM first; see [Home Assistant OS](#home-assistant-os-optional) |

`guest_configure` requests guest configuration changes, including CPU, memory and
network. Exact parameter values are sent to Telegram and the audit log; do not include
passwords or other secrets. The request is rejected if the configuration changes before
approval. `guest_resize_disk` requests a disk resize; the guest filesystem may need a
separate expansion. Proxmox may require additional storage or SDN permissions, and some
VM changes take effect after restart. Neither operation automatically takes a snapshot.

Which of these exist depends on [the permissions you grant](#choosing-permissions).

`node_storage` shows one node's storage: usage per Proxmox storage, LVM volume groups with their unassigned space,
LVM thin pools, and ZFS pools with size, health and devices. It uses the read token (`Sys.Audit`, which it
already has). The Proxmox API does not list plain LVM logical volumes, so neither does the tool.

Apart from the commands you approve yourself, there is deliberately no tool to delete or shrink guests, disks or storage, or to change firewall rules, permissions or cluster networking. Node upgrades are optional and off by default; shutting down every node is only for a planned power-off of the whole cluster; anything else on the hosts needs the optional `node_run_command`.

Output from read tools goes through best-effort secret masking (passwords, tokens, keys, credentials in URLs). Reading a configuration file with credentials needs `guest_run_command`, so it needs your approval.

## Updating

Existing installs need one manual installer re-run to install the updater. After Telegram approval, `mcp_update` downloads a release tag (`vX.Y.Z`) or `main` from the fixed GitHub repository, reinstalls and restarts this server; check `mcp_version` for the result. Proxmox role changes still require re-running `pve/install.sh`.

## Requirements

- Proxmox VE 9 (the read role uses `VM.GuestAgent.Audit`, added in PVE 9). Early release: try it on a non-critical guest first.
- Debian or Ubuntu guests for the SSH tools (`apt` for the update tools). Other guests still get the Proxmox API tools.
- VMs need the QEMU guest agent installed and enabled for the installer to reach them (LXC need nothing).
- A Telegram bot (from [@BotFather](https://t.me/BotFather)), the chat id where approvals are posted and your Telegram user id. To find both ids, send a message to your bot and open `https://api.telegram.org/bot<token>/getUpdates`.

## Installation

The official installation runs the server in a small LXC with HA. On any node of the cluster, as root:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- --server lxc
```

It downloads the project each time, so you always run the latest version; set `MCP_REF=<tag or commit>` before it to pin one. Use `bash -c "$(curl ...)"` and not `curl ... | bash`: the menus need your terminal. As with any script you run as root, you can read it first. A clone works too: `git clone` the repository and run `pve/install.sh` from it.

The installer, run from the node:

1. creates a small LXC for the server (Debian 13, unprivileged, 512 MB, static IP), or reuses one you name with `--ct`;
2. creates the `mcp@pve` user, the two API tokens and the SSH identities;
3. lists the cluster's running guests and lets you pick which ones to pair, and which of them may receive approved changes (the others stay read-only);
4. sets up each guest from the node, on whichever node it runs: LXC through `pct exec`, VMs through the QEMU guest agent. It reads each guest's SSH host key from inside the guest, so there is no trust-on-first-use. Each guest only accepts the MCP keys from the LXC's IP;
5. writes the configuration, asks for the Telegram bot token, chat id and your user id, copies everything into the LXC and installs the server there (virtualenv, unprivileged user, sandboxed systemd unit);
6. adds the LXC to HA and replicates its disk to another node with ZFS replication, if you agree, and prints the command to add the server to Claude Code.

The configuration lives in the LXC, not on the nodes. Run the installer again, from any node, to pair more guests: it reads the configuration back from the LXC, adds the new guests and keeps your keys, tokens and edits. It also takes flags for unattended use (`--ct 110 --ct-ip 192.168.1.70/24 --ct-gw 192.168.1.1 --guests 103,105 --ops-guests 105 --yes`); see `--help`.

### Why an LXC with HA

- **It survives a node failure.** If the LXC's node goes down, HA restarts it on another node, from the last replicated copy of its disk. The server talks to every node's API and moves on to the next one when a node does not answer, and it reaches guests over SSH by their own IP, so nothing in it is tied to one node.
- **The hypervisors stay clean.** The nodes get no extra software and keep no MCP secrets. The LXC gets no root on the nodes unless you turn on [node maintenance](#node-maintenance-optional), [growing ZFS pools](#growing-a-zfs-pool-optional), [LXC creation](#creating-lxc-containers-optional) or [pairing of existing containers](#pairing-existing-containers-optional), with keys pinned to one script each, or [commands on the nodes](#commands-on-the-nodes-optional), whose key is unrestricted: otherwise pairing, which needs root, happens only from the node you run the installer on.
- **A bug in the server stays in a container.** An unprivileged LXC is one more wall between an attacker and the cluster.

### Limits

- **Recovery is not instant.** HA first has to fence the failed node, then start the LXC elsewhere: expect a few minutes without the MCP.
- **Replication runs every 15 minutes.** An approval pressed after the last copy is lost in a failover; the action stays pending and expires. It never runs twice.
- **HA needs quorum and room.** A two-node cluster needs a QDevice, and the surviving node needs free memory for the guests HA moves to it. Without ZFS (or shared storage), HA cannot restart the LXC on another node.
- **Guests on the failed node** are down too unless they are in HA. The MCP can only tell you they are stopped.

### Run it again: more guests, updates, settings

Run the same command again, from any node. It finds the LXC it created (by its hostname, `mcp-proxmox-secure`), reads the configuration back from it and reuses the API tokens, SSH keys and the client token, so your clients stay connected. Guests already paired stay paired; the ones you pick are added. At the end it updates the server to the latest version and restarts it.

- **Only update the server**: leave every guest unmarked in the menu, or pass `--guests none`.
- **Change what the MCP may do**: add `--reconfigure permissions`; see [Choosing permissions](#choosing-permissions).
- **Change Telegram** (bot token, chat, approvers): add `--reconfigure telegram`. It shows the current values; an empty answer keeps them.
- **Edit by hand**: `pct exec <vmid> -- nano /etc/mcp-proxmox-secure/config.toml`, then `pct exec <vmid> -- systemctl restart mcp-proxmox-secure`. Re-runs keep your edits, except below the line `# --- guests (generated by install.sh) ---`, which is regenerated.
- **Lost token secrets**: if a run failed after creating the API tokens and before saving them, the next run offers to replace them (`--rotate-tokens` when unattended). Replacing them stops any other server still using the old ones.

## Other installation methods

If an LXC with HA does not fit your setup, you can install the server on a Proxmox node, run it with Docker Compose or as a local process, or do everything by hand. See [Other installation methods](docs/other-install-methods.md).

## Choosing permissions

On the first run the installer explains each permission, with what it needs and what it risks, and asks which
ones to grant: `all` (which includes [root on the nodes](#commands-on-the-nodes-optional)), `none` (read only) or a list. The server only exposes the tools of what you granted, so
the assistant does not see the others. Reading is always on.

| Permission | What for | Needs | Tools |
| --- | --- | --- | --- |
| `power` | Start, shut down and reboot guests | `VM.PowerMgmt` on `/vms` | `guest_start`, `guest_power` |
| `snapshots` | Take snapshots, roll back, and snapshot before each approved change | `VM.Snapshot`, `VM.Snapshot.Rollback` on `/vms` | `guest_snapshot`, `guest_rollback` |
| `config` | Change CPU, memory, network, options and disk size; list guest disks | `VM.Config.*` on `/vms` | `guest_configure`, `guest_resize_disk`, `storage_content` |
| `replication` | Create and run replication jobs | `VM.Replicate` on `/vms` | `replication_create`, `replication_run` |
| `ha-rules` | Decide where HA runs each guest | `Sys.Console` on `/`, not propagated | `cluster_ha_rule_set` |
| `cluster-shutdown` | Planned power-off of the whole cluster | `Sys.PowerMgmt` on `/nodes`, `Sys.Console` on `/` | `cluster_shutdown`, `cluster_ha_restore` |
| `commands` | Restart services, upgrade packages and run commands inside the guests you mark | SSH key, root in those guests | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command` |
| `node-maintenance` | Upgrade the nodes; see [Node maintenance](#node-maintenance-optional) | Root SSH key on the nodes, one script | `node_upgrade`, `node_maintenance_status` |
| `grow-storage` | Grow a ZFS pool that sits on an LVM volume; see [Growing a ZFS pool](#growing-a-zfs-pool-optional) | The same SSH key and script as `node-maintenance` | `node_zfs_grow` |
| `create-lxc` | Create containers; see [Creating LXC containers](#creating-lxc-containers-optional) | Four roles, each on one path, and a root SSH key on the nodes, one script | `lxc_*` |
| `pair-guests` | Pair containers that already exist; see [Pairing existing containers](#pairing-existing-containers-optional) | The same SSH key and script as `create-lxc` | `lxc_pair` |
| `node-commands` | Run any command as root on the nodes; see [Commands on the nodes](#commands-on-the-nodes-optional) | **Unrestricted** root SSH key on the nodes | `node_run_command` |

The last five are off by default. Home Assistant is a separate option (`--homeassistant`).

> [!WARNING]
> Without `snapshots`, approved commands and Home Assistant changes run with no automatic way back. The
> approval message says "Snapshot first: no". Automatic snapshots already taken stay until you delete them.

**Change them later**, from any node:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

It shows the current ones and asks again; `--permissions power,snapshots,commands` does it without asking.
Then reconnect your MCP clients so they see the new list of tools. Other runs keep your choice, and
installations from before this option keep everything they had.

What you leave out is revoked, not just hidden: the installer removes the Proxmox privileges and the SSH keys on
the nodes. For `commands` it deletes the server's root key; its public half stays in the
guests until you pair them again, which matters if someone copied the private one. If you grant it again, there is a new key, so pair
those guests again with `--ops-guests`, or with `lxc_pair` if it paired them.

## Proxmox permissions

This is what the tokens get with every permission granted.

`mcp@pve` gets two privilege-separated tokens that expire after 180 days:

- `mcp@pve!read`: `Sys.Audit`, `Sys.Syslog`, `VM.Audit`, `VM.GuestAgent.Audit`, `Datastore.Audit`, `Pool.Audit` and `SDN.Audit` on `/`.
- `mcp@pve!ops`: `VM.PowerMgmt`, `VM.Snapshot`, `VM.Snapshot.Rollback` and the `VM.Config.*` privileges (CPU, memory, disk, network, options, hardware type, CD-ROM, cloud-init) and `VM.Replicate` on `/vms`, used only for approved `guest_configure`, `guest_resize_disk`, `replication_create` and `replication_run` requests, plus `Datastore.Audit` (read-only) on `/storage` for `storage_content`: Proxmox lists a guest's disks only to a token that also has `VM.Config.Disk` on it, so that read goes through this token. Every installer run brings these roles up to date. Proxmox still reserves host bind mounts, raw LXC keys, `args` and hook scripts to `root@pam`. The ops token also has `Sys.Console` on `/` without propagation, only for `cluster_ha_rule_set` and the HA resource states of `cluster_shutdown` and `cluster_ha_restore`, and `Sys.PowerMgmt` on `/nodes` (role `MCPPower`), only for `cluster_shutdown`. If you turn on [LXC creation](#creating-lxc-containers-optional) it gains four more roles, each on one path.

Neither has `Sys.Modify`. `Sys.Console` does not propagate from `/`, so it does not reach a node shell (`/nodes/<node>`).

## Replication jobs

`replication_status` shows every storage replication job, `storage_content` lists the volumes on a
storage of one node (for example the replicated disks on the target), and two tools change jobs after
approval in Telegram: `replication_create` adds a job for a guest to another node (local ZFS, schedule
`*/15` by default, optional rate limit in MB/s) and `replication_run` runs an existing job now.
There is no tool to delete a job or a volume: removing a job also deletes the copy on the target.

**"No common base snapshot on volume(s)"** means the target holds a volume of that VMID with no
snapshot in common with the source disk, so the incremental sync cannot continue. The usual cause is a
guest that was destroyed and created again with the same VMID while its job (and the old copy on the
target) stayed. Proxmox's own message suggests removing that volume on the target or deleting and
re-creating the job. To repair it:

1. `replication_status` and `storage_content(target node, storage, vmid)`: see the failing job and the
   old volume on the target.
2. On a node, as root (no tool does this, on purpose): `pvesr delete <job>`, which also deletes the copy
   on the target; if the job is already gone but the volume is still listed, remove it on the target
   node with `zfs destroy -r <pool>/<volume>` after checking that the guest runs elsewhere.
3. `replication_create` for the guest and `replication_run` for the new job, then `replication_status`
   until it shows a last sync and no failures.

The installer warns when it creates a new server LXC whose VMID still has a job from an earlier guest.
To avoid the problem, destroy guests with `pct destroy <vmid> --purge` or `qm destroy <vmid> --purge`,
which also removes their replication jobs.

## Node maintenance (optional)

With `--node-maintenance yes` the installer lets the server upgrade Proxmox nodes. `node_upgrade`
(approval in Telegram) runs one cycle on one node: HA maintenance mode on, wait until its HA services
have migrated away, `apt-get dist-upgrade` keeping existing config files, a reboot only if a newer
kernel was installed (and `reboot` is true), then maintenance mode off so the services come back.
`node_maintenance_status` shows the state and log. The approval message lists the pending updates,
the HA services that will move, the running non-HA guests that a reboot stops, and the memory those
HA guests may need against what the other nodes have free (a warning, since the ZFS ARC counts as
used). The server watches the cycle for up to three hours and posts its outcome to Telegram.

- One node at a time: the node refuses to start a cycle unless the cluster is quorate, every node is
  online and no node is already in maintenance.
- HA services that cannot leave the node (for example a container with a USB device and a strict node
  affinity rule) must be listed in `allow_stay`, or the cycle gives up after 20 minutes, leaves
  maintenance mode and upgrades nothing. They are stopped while the node reboots.
- Make sure the other nodes have room for the services that move.
- The cycle runs on the node (`systemd-run`), so it continues if the server's own LXC migrates away.

How: a fourth SSH key, `mcp-node`, goes into root's `authorized_keys` on every node, pinned with
`command="/usr/local/sbin/mcp-node-ops",restrict,from="<server IP>"`. That dispatcher accepts only
`status` and `start` for this permission; it gives no shell. It is still a root key on your hypervisors held by the server:
someone who takes over the server can, without Telegram, put one node at a time through an upgrade
and reboot. Leave it off if that is not acceptable. Run the installer again with
`--node-maintenance no` to remove the key from the nodes.

## Growing a ZFS pool (optional)

Some nodes keep their ZFS pool on an LVM volume, with unassigned space left in the volume group. With the
`grow-storage` permission, `node_zfs_grow(node, pool, add_gib)` gives the pool part of that space after approval
in Telegram: on the node, `lvextend` and then `zpool online -e`. The Proxmox API has no call for this. The pool
stays online and no data moves. ZFS takes the whole volume, including space an earlier extension left unused.

> [!WARNING]
> **It cannot be undone.** A ZFS pool cannot shrink, so the space never goes back to the volume group. The
> approval message says so, with the sizes of the volume, the pool and the unassigned space before and after.

The node checks all of this when you ask and again after you approve, and otherwise changes nothing:

- the pool is `ONLINE`, and its only device is a linear LVM volume (no mirrors, separate log or cache devices,
  partitions, thin or striped volumes);
- the pool is still on the same volume (by its LVM UUID), with the size shown in the message, so an approval
  cannot grow another volume, or the same one twice;
- 5% of the volume group, and at least 1 GiB, stays unassigned. Only one pool grows at a time on a node.

It only grows: there is no way to ask for a smaller size. If `lvextend` works and ZFS does not take the space,
the action fails, says that the volume already grew and gives the command to finish by hand. ZFS adds space in
fixed blocks, so adding very little to a large pool may not show.

**What it costs.** It uses the `mcp-node` key described above. Its forced command becomes
`mcp-node-ops storage` (or `maintenance storage`), and the script on the node enforces which of the two you
granted: this permission alone cannot upgrade or reboot a node. Someone who takes over the server could, without
Telegram, give ZFS all the unassigned space but the reserve. No data is lost, but the space cannot go back to LVM.

It is off by default. To turn it on, re-run the installer and add `grow-storage` to the list it shows:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

## Commands on the nodes (optional)

Some work only exists on the hypervisor: reading its sensors, installing an exporter, editing a file in `/etc`.
With the `node-commands` permission, `node_run_command(node, command)` runs one shell command as root on a Proxmox
node, after you approve its exact text in Telegram. Commands that only read need approval too.

> [!WARNING]
> **This is the widest permission there is.** The approval is enforced by the server, not by the node: the key
> itself accepts any command. Someone who takes over the server has, without Telegram, root on every node, and
> with it every guest, disk and backup the nodes can reach. Choosing only some nodes would not help, because
> Proxmox nodes have root SSH to each other. The other permissions keep the server away from that; this one does not.

- **There is no snapshot of a node** and no automatic way back. The message says so. Ask for a command that backs
  up what it edits, and keep your own backups outside the cluster.
- A command with invisible or control characters is refused, so what you read in Telegram is what runs.
- The server waits up to 30 minutes. If the connection drops or the time runs out, the command may still be
  running on the node: the result says so.
- Every command is in the server's audit log and in the node's journal (`journalctl -t mcp-node-shell`). Root can
  erase that journal, so it is a record, not a protection.

How: one more SSH key, `mcp-shell`, in root's `authorized_keys` on every node, accepted only from the server's IP
and run through `/usr/local/sbin/mcp-node-shell`, which logs the command and executes it.

It is off by default; `--permissions all` includes it. To turn it on, re-run the installer and add
`node-commands` to the list it shows:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

Turn it off the same way when you no longer need it: the installer removes the key from the nodes and deletes the
server's copy.

## Creating LXC containers (optional)

With `--create-lxc yes` the installer lets the server create **unprivileged** LXC containers. It is off by
default because it widens what the server holds; read the cost below first. It asks for the only storage
for disks, the only storage for templates and the only bridge new containers may use
(`--create-storage`, `--create-template-storage`, `--create-bridge`). Without it the `lxc_*` tools do not
exist.

| Tool | What it does |
| --- | --- |
| `lxc_create_options` | Read: next free VMID, templates downloaded and available on a node, free disk space, bridge |
| `lxc_template_download` | After approval: the node downloads a system template from the Proxmox index, checksum verified |
| `lxc_create` | After approval: creates the container (cores, memory, swap, disk, DHCP or static IPv4, time zone, onboot, nesting, keyctl) and starts it. Every parameter is in the message |
| `lxc_pair` | After approval: installs the guest side, with `read` or `ops` access, so the `guest_*` tools work inside it |

A Debian 13 container for Docker is `lxc_create` with `nesting` and `keyctl` on (Proxmox documents keyctl
as required for Docker in an unprivileged container), then `lxc_pair` with `ops`.

- **It never overwrites a VMID.** Proxmox refuses one in use unless `force` and `restore` are sent, and the
  server never sends them.
- **No password.** The container gets no root password: use the `guest_*` tools or `pct enter <vmid>`.
- **No delete tool.** Remove an unwanted container by hand: `pct destroy <vmid> --purge`.
- **DHCP.** Pairing stores the container's address: reserve it in your router, or run `lxc_pair` again if it
  changes. Pairing is for Debian and Ubuntu, and may need internet access in the container to install `sudo`.
- Bridges managed by SDN (VNets), VLAN tags and IPv6 are not supported.

**What Proxmox requires.** [`POST /nodes/{node}/lxc`](https://pve.proxmox.com/pve-docs/api-viewer/#/nodes/{node}/lxc)
needs `VM.Allocate` on `/vms/{vmid}` or on a pool, `Datastore.AllocateSpace` on the storage and `SDN.Use` on
the bridge; the template download needs `Datastore.AllocateTemplate`. `nesting` is allowed to a token on an
unprivileged container; **`keyctl` and the other features are not: Proxmox reserves them to `root@pam`**, and an
API token never counts as that, not even one of root's. Pairing needs `pct exec`, which has no API. So
those two steps use another SSH key, `mcp-create`, in root's `authorized_keys` on every node, pinned with
`command="/usr/local/sbin/mcp-create-ops create",restrict,from="<server IP>"` to a script with two verbs, `keyctl`
and `pair`.

**What it costs.** The ops token gains, each on a single path:

| Role | Privilege | Path |
| --- | --- | --- |
| `MCPCreateCT` | `VM.Allocate`, `VM.PowerMgmt`, `VM.Config.*` (CPU, memory, disk, network, options) | `/pool/mcp-created` |
| `MCPCreateDisk` | `Datastore.AllocateSpace` | `/storage/<disks>` |
| `MCPCreateTemplate` | `Datastore.AllocateTemplate` | `/storage/<templates>` |
| `MCPCreateNet` | `SDN.Use` | `/sdn/zones/localnetwork/<bridge>` |

`VM.Allocate` also allows destroying, which is why it is on a pool and not on `/vms`: the token can only
destroy containers it created. The script also refuses any guest outside that pool (unless you grant
[`pair-guests`](#pairing-existing-containers-optional)), and the token cannot move one into it. Someone who takes over the server could, without Telegram, create containers until the
storage is full, destroy the ones in the pool, upload or replace templates and ISOs on the template
storage, and get root inside the containers of the pool. **Do not add other guests to the pool
`mcp-created`**: that gives the server the power to destroy and enter them.

**On an existing installation**, `mcp_update` is not enough, because it cannot change roles or nodes. Run
the installer once more on a node, as root:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --create-lxc yes
```

Later runs keep the choice. `--create-lxc no` removes the privileges and the key (with
`pair-guests` on, the key stays, for pairing only); the containers, their
pairing and the pool stay.

## Pairing existing containers (optional)

The installer pairs guests, from a node. With the `pair-guests` permission, `lxc_pair` also takes **any
running unprivileged container** of the cluster, for example one that another script created, after approval
in Telegram. The message says when the container was not created by this server. It is off by default and does
not need `create-lxc`.

- VMs and privileged containers are still paired with the installer (`--add-guests`), and so are guests it
  already paired. The server's own LXC is refused.
- Debian and Ubuntu only; `ops` access needs the `commands` permission.
- The API tokens gain nothing. It uses the `mcp-create` key described above: its forced command becomes
  `mcp-create-ops pair` (or `create pair`), and the script on the node enforces which of the two you granted.

**What it costs.** Without it, the key only reaches containers in the pool `mcp-created`. With it, someone who
takes over the server can, without Telegram, pair every unprivileged container of the cluster and, if
`commands` is granted, be root in all of them. Without `commands` they get the read-only diagnostics.

To turn it on, re-run the installer and add `pair-guests` to the list it shows:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- \
  --server lxc --guests none --reconfigure permissions
```

Taking it away removes the access from the key; containers already paired stay paired.

## Planned cluster shutdown

For work on the cluster's power (a new power strip, a UPS), `cluster_shutdown` powers off
every node in order, after one approval in Telegram:

1. It saves every HA resource's state to `ha-before-shutdown.json` next to `state.db`.
2. It sets every started HA resource to `stopped` and waits, up to 15 minutes, until the HA
   manager reports all of them stopped. Nothing migrates: in a cluster that mixes Intel and AMD
   nodes a live migration can crash a VM. If one does not stop in time, the nodes stay up and
   the action fails; `cluster_ha_restore` undoes the stop.
3. It sets this server's own LXC to `ignored`, so HA leaves it running long enough to send the
   shutdowns. It finds that LXC by its name, which the installer sets to the hostname
   `mcp-proxmox-secure`. The LXC needs `onboot=1` (the installer sets it); the request is
   refused without it, because the server must come back on its own.
4. It asks every online node to shut down, its own node last. Guests outside HA stop with
   their node and start again if they have `onboot=1`.

Power the nodes on by hand. Once the cluster is quorate (2 of 3 nodes), call
`cluster_ha_restore`: after approval it sets every HA resource back to its saved state
(this server's LXC included) and deletes the file. Guests start where their node-affinity
rules place them; a stopped guest moves cold, never live. Until you restore, HA guests stay
stopped. A second `cluster_shutdown` is refused while saved states exist.

If your DNS server (e.g. Pi-hole) is one of the HA guests, it stops in step 2: the node
shutdowns use the nodes' IP addresses and do not need it, but the Telegram notice may not
arrive. After power-on your clients may not resolve this server's name until DNS is back:
start the DNS guest first (`ha-manager set ct:<id> --state started`) or put the server's name
in your hosts file.

**Risk.** This is the one tool that acts on the Proxmox hosts through the API, and it breaks
the "guests only" rule on purpose. The ops token gains `Sys.PowerMgmt` on `/nodes`: anyone
holding that token, without going through Telegram, could shut down or reboot every node, and
change HA states with `Sys.Console` on `/`. The approval is enforced by this server, not by
Proxmox. Protect the token file as you would a root password. To take the capability away, run the
installer without the `cluster-shutdown` permission (see [Choosing permissions](#choosing-permissions)). If the server's LXC is not found (another
installation method, a different name), the approval message says so: in that case the server
may stop before it shuts the nodes down, and you finish by hand with `shutdown -h now` on each
node and `ha-manager set <sid> --state started` afterwards. The saved states are in the JSON
file.

## Home Assistant OS (optional)

Home Assistant OS has no SSH that a read-only user could be confined to: root on the host (port
22222) is for developers only and unsupported, and the SSH app gives the `ha` CLI, which controls the
whole Supervisor ([Home Assistant docs](https://developers.home-assistant.io/docs/operating-system/debugging/)).
So the server talks to the [REST API](https://developers.home-assistant.io/docs/api/rest/) instead,
with a long-lived access token. The Proxmox tools keep working on the VM itself (status, snapshots,
power, rollback).

Set it up:

1. In Home Assistant, create a dedicated user (e.g. `mcp`), log in as it and create a long-lived
   access token (Profile > Security). Make the user an
   administrator: without it `ha_log`, `ha_app_restart` and `ha_backup` get HTTP 401, because Home
   Assistant only lets administrators reach the Supervisor's logs and actions. Turn on "Can only log in
   from the local network" for that user.
2. Run the installer with `--homeassistant http://<ha-address>:8123`. It asks for the token (or use
   `--ha-token-file F`) and for the VMID of the Home Assistant VM (`--ha-vmid`, or `none`), which gets a
   Proxmox snapshot before each change. Later runs keep it; `--homeassistant none` removes it.

| Tool | What it does |
| --- | --- |
| `ha_status` | Version, state, safe and recovery mode |
| `ha_updates` | Every update entity: Core, Supervisor, OS, apps; installed and latest version |
| `ha_log` | Last lines of the Core, Supervisor, host or one app's log, optionally filtered (read from the Supervisor journal; needs an administrator token) |
| `ha_update_install` | After approval: `update.install` of one update entity, with a Home Assistant backup first where the entity supports it |
| `ha_app_restart` | After approval: restart one app (add-on) |
| `ha_restart` | After approval: restart Home Assistant Core |
| `ha_backup` | After approval: partial backup (settings and the apps listed) |

The list is closed: there is no tool that calls an arbitrary Home Assistant action. Core and OS
updates restart Home Assistant and drop the connection while they run; the result then says so, and
`ha_status` and `ha_updates` show the outcome a few minutes later. The tools use the current names
(`hassio.app_restart`) or the older ones (`hassio.addon_restart`), whichever your Home Assistant has.

> [!WARNING]
> Home Assistant tokens cannot be scoped: the token can do everything its user can, and it lives on
> the server. Someone who takes over the server controls Home Assistant, and through it whatever is
> connected to your home (locks, alarm, cameras), without Telegram. Leave this off if that is not
> acceptable.

## Inside each guest

To let the assistant read a log file, add its absolute path to `/etc/mcp-guest/logs.allow` on that guest. To make a guest read-only later, run the installer again for that guest without marking it for changes: its ops key is revoked.

## Connect a client

Give every client its own token, so the approval message tells you who asked. The first install
creates one named `claude-code`; create more by running the installer again with
`--add-client <name>` (for example `codex` or `n8n`). The token is shown once; running it again for
the same name replaces it.

Claude Code (`-s user` makes it available in every folder):

```bash
claude mcp add --transport http proxmox http://<mcp-server>:8765/mcp \
  --header "Authorization: Bearer <token>" -s user
```

Codex (`~/.codex/config.toml`, token in the `PROXMOX_MCP_TOKEN` environment variable):

```toml
[mcp_servers.proxmox]
url = "http://<mcp-server>:8765/mcp"
bearer_token_env_var = "PROXMOX_MCP_TOKEN"
```

Calls that need approval wait up to 60 seconds, so give any client a tool timeout above that.

Use `https://` once HTTPS is on (see [HTTPS without exposing the server](#https-without-exposing-the-server)). Any client that speaks Streamable HTTP and can send a bearer token works the same way.

### Plugin with skills (Claude Code, Codex)

The repository is also a plugin. It bundles skills that give the agent a fixed way of working instead of improvising: `operating-workflow` (assess, investigate, propose, apply, verify, report), `assess-request`, `read-logs`, `debug-service`, `propose-change`, `apply-change`, `verify-change`, and the domain skills `update-guest`, `homeassistant-maintenance`, `cluster-health` and `create-lxc`. They are in [`skills/`](skills/).

Claude Code: the plugin also connects the server, asking for its URL (with `/mcp`) and your token when you install it; the token is kept in your system keychain. If no dialog appears (installed from the shell, or an older VS Code extension), run `/plugin configure mcp-proxmox-secure@mcp-proxmox-secure` in a session. If you added the server by hand with `claude mcp add`, remove it first (`claude mcp remove proxmox -s user`) so it is not there twice.

```text
/plugin marketplace add felipegodoycc/mcp-proxmox-secure
/plugin install mcp-proxmox-secure@mcp-proxmox-secure
```

Codex and other clients that read [Agent Plugins](https://agent-plugins.org) (`plugin.json` at the root) get the skills only; connect the server as above. Codex: `codex plugin marketplace add felipegodoycc/mcp-proxmox-secure`.

### n8n

n8n has two MCP nodes, and they behave differently here
([n8n docs](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-langchain.mcpclient)):

- **MCP Client Tool**, attached to an AI Agent node: the model reads the tool schemas and fills in
  every argument, `explanation` and `reason` included. Nothing special to do.
- **MCP Client**, a regular workflow step with no agent: you pick the tool and type its parameters
  yourself. Every tool that needs approval requires `explanation` and `reason`, so a workflow that
  leaves them out fails with a validation error (workflows built before `explanation` existed
  break this way). Fill them in yourself. Telegram still labels them "written by the model,
  unverified", although here the workflow's author wrote them.

> [!WARNING]
> With the MCP Client node, the explanation is fixed text in the workflow and nothing checks that it
> matches the parameters. Judge the action and command in the approval message, not the explanation.

## Approval messages in Telegram

Each request arrives as one message with the target, the action, the exact command or changes in a
code block, what it does (for the fixed tools, a fixed text from the server), the model's
explanation of what it will do (every tool that needs approval requires an `explanation` argument;
marked as unverified), the model's reason (marked as unverified), whether a snapshot is taken first, when it
expires, the client token that asked and the name the client application reports about itself (the
token is what proves it; the application name is self-reported). Pressing a button updates that same
message (approved, rejected, done or failed, and by whom) and removes its buttons, so a decided
request cannot be pressed again; the result arrives as a reply to it. A request that expires keeps
its buttons until someone presses one, which only marks it as expired.
Everything that comes from the model, a guest or a command is escaped, so it cannot add formatting
or links.

## HTTPS without exposing the server

Some clients only accept HTTPS (NanoClaw, for one, refuses plain HTTP to anything but localhost), and a self-signed certificate breaks TLS verification in every client. The installer can get a real Let's Encrypt certificate while the server stays on your LAN, using a DNS challenge: Let's Encrypt only reads a temporary TXT record in public DNS, it never connects to the server, and no port or tunnel is opened.

You need a domain on Cloudflare, an API token with **Zone → DNS → Edit** on that zone only (the "Edit zone DNS" template; no expiry, or acme.sh cannot renew), and the zone id (its Overview page, API section). Then:

1. Point a name at the LXC in your **local** DNS (Pi-hole, router), e.g. `mcp.example.com → 192.0.2.70`. It does not need a public record; a public "DNS only" record to the private IP also works, but publishes that address.
2. Run the installer again with `--tls-domain mcp.example.com`. It asks for the token (hidden) and the zone id, or takes `--tls-cf-token-file` and `--tls-cf-zone-id`.

Inside the LXC, [acme.sh](https://github.com/acmesh-official/acme.sh) (a pinned release) issues the certificate, installs it in `/etc/mcp-proxmox-secure-tls/`, sets `tls_cert` and `tls_key`, and renews it from cron, restarting the server each time. The installer checks that `https://<name>:8765/mcp` answers. Plain HTTP stops working: change every client's URL to `https://<name>:8765/mcp`. `--tls-domain none` goes back to HTTP.

The token stays in the LXC (`/root/.acme.sh/account.conf`) for renewals: anyone with root there could edit DNS records of that zone. The name appears in public Certificate Transparency logs, as every public certificate does; that reveals the name, not access.

## Exposure

Keep the server on your LAN or a VPN such as Tailscale, and enable TLS (`tls_cert`, `tls_key`). claude.ai on the web and mobile cannot reach private addresses and requires OAuth for remote connectors, which this server does not implement. Use Claude Code or your own agents from inside your network.

## Security model

Read [SECURITY.md](SECURITY.md) before you deploy. In short:

- The guest, not the server, decides what the read key may do.
- The ops key is root on every guest that has it, and it lives on the server. Anyone who takes over the server can use it **without** Telegram. Treat the machine that runs it like a jump host: minimal, patched, not exposed. With `node-commands` on, the same goes for root on every Proxmox node.
- The reason shown in Telegram is written by the model. Judge the command, not the story.

## Roadmap

- Short-lived SSH certificates signed only after approval, so a compromised server holds no standing root key.
- MCP elicitation as an extra confirmation step for interactive clients.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
shellcheck guest/* pve/*.sh pve/mcp-*-ops   # pve/install.sh is tested with stubbed Proxmox commands in tests/
```

## License

MIT
