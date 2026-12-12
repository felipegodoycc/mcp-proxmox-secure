---
name: verify-change
description: After an approved change through mcp-proxmox-secure finishes, prove it worked with fresh reads, watch for side effects, and roll back with guest_rollback when it made things worse.
---

# Verify a change

A change is not finished when the command exits 0. It is finished when the original symptom is gone and nothing else broke.

## Verify

1. **The symptom**: repeat the read that showed the problem (the same journal query, the same port, the same metric). It must now look healthy.
2. **The service**: `guest_services` with the unit is `active (running)`, and stays so: check again after a minute for services that crash on load.
3. **Fresh errors**: `guest_journal` with the unit, `priority="err"`, for the period since the change.
4. **Neighbours**: services that depend on it still work.
5. **Resources**: `guest_resources` if the change could affect memory or disk.
6. **Pending reboot**: upgrades print `REBOOT REQUIRED` when a reboot is needed. Report it; a reboot is a separate change (`guest_power` with `reboot`).

## If it made things worse

1. Say so plainly, with the evidence.
2. Choose the least invasive undo:
   - Restore the `.bak` of an edited file (`guest_run_command`, approval).
   - Reinstall the previous version of a binary or package.
   - `guest_rollback` to the automatic snapshot (`guest_snapshots` lists them, named `mcp-...`). This reverts the whole guest to that moment, including data written since: say that in `explanation`.
3. Verify the undo the same way.

## Clean up

- Automatic snapshots are deleted by the server after a few days. Manual snapshots taken with `guest_snapshot` are kept until someone deletes them: mention them in the report.
- `.bak` files stay in place; list them in the report.
