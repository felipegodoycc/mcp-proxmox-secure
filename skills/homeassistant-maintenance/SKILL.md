---
name: homeassistant-maintenance
description: Check, update and troubleshoot Home Assistant OS through the ha_* tools of mcp-proxmox-secure (status, updates, logs, update install with backup, app and core restarts). Use instead of SSH when those tools are present.
---

# Home Assistant OS maintenance

These tools exist only when the server has Home Assistant configured. If `ha_status` is not available, say so; do not SSH into the Home Assistant VM.

## Read

- `ha_status`: version, location, state.
- `ha_updates` with `available_only=true`: pending updates for Core, OS, Supervisor and apps, and whether each supports a backup before installing.
- `ha_log` with `source` `core`, `supervisor`, `host` or an app slug, `lines`, and `contains` to filter (e.g. an integration name).

## Update

1. List pending updates with `ha_updates`.
2. For Core and OS, read the release notes (the breaking changes section) and check `ha_log core` for integrations that the notes mention. Tell the user what affects them.
3. Order: apps first, then Core, then OS; Supervisor updates itself. One update per approval.
4. `ha_update_install` with the entity id. Keep `backup=true` when the update supports it. The server also takes a Proxmox snapshot of the Home Assistant VM first, when configured.
5. Core and OS updates restart Home Assistant: the connection drops and comes back. That is expected. Wait, then `ha_status` until it answers.
6. Verify: `ha_status` shows the new version, `ha_log core` has no new errors from the integrations that matter, `ha_updates` no longer lists it.

## Troubleshoot

- An integration failing: `ha_log core` with `contains` its name. Look for the target host and the error (timeouts, 401, 500). The cause is often the device, not Home Assistant.
- An app misbehaving: `ha_log` with the app slug, then `ha_app_restart` if a restart is justified.
- `ha_restart` restarts Core only; it does not reboot the VM.
- `ha_backup` makes a full or partial backup on demand; do it before risky changes that are not updates.

## Do not

- Read secrets (`secrets.yaml`, tokens) or the configuration directory through other tools.
- Restart Home Assistant to "clear" an integration error before reading its log.
