---
name: apply-change
description: Request an agreed change through mcp-proxmox-secure, have the user approve it in Telegram, and track it to its end state with action_status. Use only after propose-change.
---

# Apply a change

## Before requesting

- The change was proposed and the user agreed (or asked for exactly this).
- Pre-flight reads are fresh: the guest is running (`list_guests`), has disk space for a snapshot and the change (`guest_resources`), and nothing else is in progress on it (`recent_tasks`).
- If the guest does not take automatic snapshots and the change is risky, offer `guest_snapshot` first. It runs immediately, so only with the user's OK.

## Request

1. Call the tool with `explanation` and `reason` (see `propose-change`).
2. Tell the user right away: the action id, that it is waiting for approval in Telegram, and how long it stays valid.
3. The server takes the snapshot (when configured) and runs the change only after approval.

## Track

- Check `action_status` with the id: once after telling the user, then only when they say they decided, or at growing intervals. Do not poll in a tight loop.
- End states:

| Status | Do |
| --- | --- |
| `done` | Read the output, then go to `verify-change`. |
| `failed` | Read the output. Do not retry blindly: go back to `debug-service` with the new evidence. |
| `rejected` | Stop. Ask the user what they want instead. Do not request it again. |
| `expired` | Tell the user it expired. Request again only if they ask. |
| `pending` / `running` | Wait. |

- The result is also posted in Telegram as a reply to the approval message.

## Never

- Request several changes at once or chain the next one before verifying this one.
- Split a rejected command into smaller ones to get it through.
- Use `guest_run_command` to do what a rejected fixed tool would have done.
