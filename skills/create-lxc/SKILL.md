---
name: create-lxc
description: Create a new unprivileged LXC container on Proxmox through mcp-proxmox-secure and leave it ready for the guest_* tools (choose and download a template, create, start, pair), or pair one that already exists. Use when the user wants a new container, for example a Debian LXC for Docker, or wants the guest_* tools to work in an existing one.
---

# Create an LXC

Needs the `lxc_*` tools. If they are missing, LXC creation is off on that server: tell the user it is an opt-in of the installer (permission `create-lxc`, see the README for what it grants) and stop. Do not look for another way.

Each step that changes something is its own approval. Wait for its end state (`action_status`) before the next one.

1. **Node.** `cluster_status` and `list_guests`: pick a node with free memory, or ask. HA and replication depend on the node's storage.
2. **Options.** `lxc_create_options(node)`: next free VMID, downloaded and available templates, free disk space, bridge. Storage and bridge are fixed by the installer.
3. **Propose** (`propose-change`): show the user every parameter, including the ones you chose for them: node, VMID, hostname, template, cores, memory, swap, disk, address, time zone, onboot, nesting, keyctl. Ask for what matters and is missing, such as a static IP. There is no tool to delete a container: a wrong one has to be removed by a person.
4. **Template.** `lxc_template_download` if it is not on that node yet.
5. **Create.** `lxc_create`. If it fails after "created", the container exists: do not create it again; report what is missing.
6. **Pair.** `lxc_pair(vmid, access)`: `ops` if approved changes will run inside it (installing Docker needs this), `read` for diagnostics only. Debian and Ubuntu only.
7. **Verify.** `guest_config`, then `guest_resources` and `guest_services`: they must answer from inside the new container.

## A container that already exists

`lxc_pair` alone also pairs a running unprivileged container that something else created, if the server has the `pair-guests` permission (`mcp_version` lists it). Without it, or for a VM or a privileged container, a person pairs it with the installer (`--add-guests`).

## Docker

An unprivileged container needs `nesting=true` and `keyctl=true`. Say what they cost: nesting exposes the host's procfs and sysfs to the container, keyctl the kernel's keyring calls. Proxmox recommends a VM for Docker when isolation matters; mention it once and respect the user's choice.

## Address

With DHCP, recommend a reservation in the router: the pairing stores the address. If it changes, run `lxc_pair` again.
