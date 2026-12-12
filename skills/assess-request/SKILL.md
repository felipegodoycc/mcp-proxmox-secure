---
name: assess-request
description: First step for any Proxmox or Home Assistant request through mcp-proxmox-secure. Identify the guest, decide whether the request is read-only or needs a change, and weigh risk and impact before touching anything.
---

# Assess the request

Do this before any other tool call beyond the reads listed here. Keep it short: a few reads and a plan of two to five lines.

## 1. Pin down the target

- `list_guests` maps names to VMIDs, nodes and states. Never guess a VMID from a name; confirm it. If two guests could match, ask.
- `cluster_status` if the request involves nodes, quorum or HA.
- For Home Assistant OS, use the `ha_*` tools (when present) instead of SSH to its VM.

## 2. Classify

| The user wants | Class | You may |
| --- | --- | --- |
| To know something (status, why, what is pending) | Read-only | Investigate and answer. No actions. |
| A specific fix they named ("restart nginx in 103") | Change, scoped | Investigate briefly to confirm it fits, then propose that change. |
| Something fixed, without saying how | Change, open | Investigate fully, then propose the smallest fix and wait for their choice if there are options. |
| Maintenance (updates, cleanup) | Change, planned | Read what is pending, then propose a plan, one guest at a time. |

## 3. Weigh impact before proposing a change

Read, do not assume:

- **What depends on it.** A database, MQTT broker, DNS server or reverse proxy takes other services down with it. Say which.
- **State of the guest.** `guest_resources`: free disk (a full disk breaks upgrades and snapshots), memory headroom (an upgrade or restart on a guest near its limit can trigger the OOM killer).
- **Rollback.** `guest_snapshots`: does the guest take automatic snapshots before changes? If not, say there is no rollback beyond the change itself.
- **HA and replication.** A restart of a guest in HA, or a change during replication, can surprise. `replication_status` when the guest is replicated.
- **Timing.** Restarts and upgrades interrupt users. Mention it if the service is in use (e.g. home automation, DNS).

## 4. Write the plan

Tell the user, in two to five lines: target, what you will read, and, if a change is likely, what kind and its impact. For read-only requests, skip the plan and go straight to `read-logs` or `debug-service`.
