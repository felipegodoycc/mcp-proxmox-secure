---
name: debug-service
description: Find the root cause of a failing or misbehaving service in a Proxmox guest or Home Assistant through mcp-proxmox-secure, using reads only and a hypothesis-driven loop. Use before proposing any fix.
---

# Debug a service

Debugging uses read tools only. No action is requested here; the fix goes to `propose-change`.

## Loop

1. **State the symptom** precisely: what fails, since when, all the time or intermittently.
2. **Collect the baseline**: `guest_services` with the unit, `guest_resources`, and `guest_docker` if it runs in Docker.
3. **Form at most three hypotheses**, ranked by likelihood, each with the read that would confirm or rule it out.
4. **Test the most likely one** with that read (see `read-logs`). Update the list. Repeat.
5. **Stop** when one hypothesis has direct evidence (an error line, a metric, a version change), or when reads cannot go further. Then say what is known, what is not, and what read or command would settle it.

Do not restart a service "to see if it helps". A restart destroys evidence and hides the cause; propose it only as a fix with a reason, or as a stopgap the user chooses knowingly.

## Common causes and the read that shows them

| Symptom | Check | Evidence |
| --- | --- | --- |
| Service inactive or failed | `guest_services` unit, `guest_journal` unit `err` | exit code, last error, `start-limit-hit` |
| Restart loop | `guest_journal` unit, 200 lines | the same error each start |
| Killed suddenly | `guest_journal` without unit, `priority="err"` | `Out of memory: Killed process` |
| Slow or timing out | `guest_resources` | load, memory, swap, top processes |
| Disk errors, cannot write | `guest_resources` | a filesystem at 100% |
| Port not answering | `guest_resources` | the port missing from listening ports |
| Broke after an update | `guest_updates`, `recent_tasks`, journal around the update | new version, changed config, missing capability or permission |
| Container unhealthy | `guest_docker`, then its logs | exit code, healthcheck errors |
| Works as root, fails as service user | journal | `Permission denied`, `Operation not permitted` (capabilities, file owner) |
| Home Assistant integration failing | `ha_log` core with `contains` the integration name | the integration's error and its target host |

## When reads are not enough

Some evidence needs a command the fixed reads do not offer (a config file, `ls -l`, `getcap`, `curl` to a local port). That is a `guest_run_command`, which needs approval. Propose it as a read-only diagnostic: say it changes nothing, give the exact command, and keep it free of secrets. Do not read credential files unless the user asked.
