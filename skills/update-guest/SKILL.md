---
name: update-guest
description: Update software inside a Proxmox LXC or VM through mcp-proxmox-secure, both apt packages and manually installed binaries (tarballs in /usr/local/bin), checking release notes, capabilities and units so the update does not silently break the service.
---

# Update a guest

Follow `operating-workflow`. This skill adds what is specific to updates.

## Assess

1. `guest_updates`: what apt would upgrade. It reflects the last package list refresh; the upgrade itself refreshes again.
2. `guest_services`: what runs here, to spot software that is not from apt (binaries in `/usr/local/bin`, `/opt`, Docker images).
3. `guest_resources`: free disk (upgrades need room; so does the snapshot) and memory.
4. Note major version jumps (e.g. 2.x to 3.x). Read the upstream release notes for breaking changes before proposing; tell the user what you found and where.

## apt packages

- Use `guest_upgrade_packages`. It keeps your changed config files and prints `REBOOT REQUIRED` when needed.
- One guest at a time. Verify (`verify-change`) before the next one.
- Kernel or libc updates in a VM may need a reboot; LXC share the node's kernel.

## Manually installed binaries

No fixed tool covers these; each step is a `guest_run_command` with approval. Before replacing a binary:

1. **Find how it runs**: `systemctl cat <unit>` (user, `ExecStart`, flags, drop-ins), and its config file path.
2. **Capabilities and permissions**: `getcap <binary>` and the owner. A new file loses file capabilities (`setcap`) and may get another owner. Prefer `AmbientCapabilities=` in a systemd drop-in (`/etc/systemd/system/<unit>.d/*.conf`) over `setcap`, so the next update does not break it again.
3. **Config compatibility**: check the release notes for renamed flags or config keys; validate the config with the new binary if it has a check command (e.g. `promtool check config`).

Then, in one command where possible: download to a temporary path, verify the checksum, keep the old binary as `<binary>.bak-<old-version>`, install the new one with the same owner and mode, restore capabilities if needed, restart the unit and print its status and version.

After the update, `verify-change` must include the service's own health: its metrics endpoint, its probes, its logs. A service can be `active` and still failing at its job (e.g. an exporter that runs but cannot send ICMP).

## Docker images

`guest_restart_container` restarts the same image; it does not update. Pulling a new image is a `guest_run_command` (`docker compose pull && docker compose up -d` in the right directory). Read the image's changelog first and note the current image digest for rollback.
