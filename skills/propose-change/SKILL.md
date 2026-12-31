---
name: propose-change
description: Turn findings into one concrete change proposal for a Proxmox guest or Home Assistant through mcp-proxmox-secure, with evidence, impact and rollback, and agree it with the user before requesting approval.
---

# Propose a change

A proposal is shown to the user in the chat before anything is requested. The Telegram approval is the second gate, not the first.

## Choose the change

1. **Fix the cause, not the symptom**, when the cause is known. If only a stopgap is possible now (a restart), say so and name the real fix.
2. **Smallest change that fixes it.** One service, one container, one setting.
3. **Narrowest tool**, in this order:
   - Fixed tools: `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_power`, `guest_rollback`, `guest_configure`, `guest_resize_disk`, `replication_create`, `replication_run`, `ha_update_install`, `ha_app_restart`, `ha_restart`, `ha_backup`, `node_upgrade`, `lxc_template_download`, `lxc_create`, `lxc_pair`.
   - `guest_run_command` only when no fixed tool fits.
   - `node_run_command`, if it exists, only for what lives on the Proxmox host itself. It is root on the hypervisor, with no snapshot: the same rules as below, plus a written way back in the proposal and in `explanation`. Never use it to reach inside a guest (`pct exec`, `qm guest exec`) or to do what a permission that is off would do.
4. **For `guest_run_command`**: one purpose per command; idempotent where possible (safe to run twice); back up a file before editing it (`cp -a f f.bak-$(date +%F)`); end with a check that prints the result (`systemctl status ... --no-pager --lines=5`, `getcap`, `cat` of the line you changed). No secrets in the text. No `curl | sh`. No interactive commands.

## Write the proposal

Show the user, in their language:

- **What**: the exact tool and arguments, or the exact command.
- **Why**: the evidence from investigation (the log line, the metric, the version).
- **Impact**: what goes down and for how long, and what depends on it.
- **Rollback**: the automatic snapshot (if the guest takes one), the `.bak` file, or the previous version; or "no rollback" if there is none.
- **Alternatives**, if there is a real choice (e.g. restart now vs. fix the config first).

If the user already asked for exactly this change, a short proposal is enough and you can continue to `apply-change`. Otherwise wait for their go-ahead.

## explanation and reason

Every approval tool takes both. The approver reads them on a phone.

- `explanation` (what it does): plain words, what runs, what it interrupts, what it does not touch. Example: "Restarts the nginx service in LXC 103. Websites behind it are down for about 2 seconds. Configuration is not changed."
- `reason` (why): the evidence. Example: "nginx returns 502 since 14:10; journal shows worker crashes after the config reload."

Never claim more than the command does, and never understate risk. For a fixed tool the server shows its own description too; a mismatch with yours will be noticed.
