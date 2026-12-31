# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **Report a vulnerability** button (Security tab), not in a public issue.

## Threat model

mcp-proxmox-secure gives an AI assistant access to your infrastructure. It is designed around these assumptions:

| Threat | Mitigation | Residual risk |
| --- | --- | --- |
| The model is manipulated, for example by instructions hidden in a log it reads (prompt injection) | Changes never run without approval. A person approves the exact command in Telegram. Read tools can only run fixed commands. | You approve something harmful because the stated reason looked plausible. Read the command, not the reason. |
| A client token leaks | Tokens are stored as SHA-256 digests, compared in constant time, and identify the client in the audit log. The server should only listen on a trusted network. | Whoever holds the token can read everything the read tools expose and can queue requests, which still need approval. |
| The read SSH key leaks | The key is pinned to `mcp-guest-read` and accepted only from the server's IP (`from=` in `authorized_keys`). The guest validates every request again. | Read access to logs and status. |
| The server is compromised | Dedicated user, systemd sandboxing, secrets in files readable only by the service, no `Sys.Modify` on the Proxmox tokens. | **The ops key gives root on every guest that trusts it, without approval.** The ops token can power off guests, roll back snapshots, change guest configuration and create or run replication jobs (which fill storage on the target). Keep the server minimal and patched. Short-lived SSH certificates are on the roadmap. |
| The server is compromised, with node maintenance on | The node key is pinned to `mcp-node-ops` (for this permission only `status` and `start`, no shell) and to the server's IP. A node refuses a new cycle while another node is in maintenance or the cluster is degraded. | Without approval, an attacker can upgrade and reboot one node at a time, stopping the guests that cannot migrate. Node maintenance is off unless you enable it. |
| The server is compromised, with `grow-storage` on | The same node key; its forced command says which verbs it may run, and the node enforces it. It only grows, only an `ONLINE` pool whose single device is a linear LVM volume, and always leaves 5% of the volume group (at least 1 GiB) unassigned. | **Without approval, an attacker can give ZFS all the unassigned space of that volume group but the reserve, and that cannot be undone.** No data is lost. It is off unless you enable it. |
| The server is compromised, with `node-commands` on | The key is accepted only from the server's IP, and each command is logged in the node's journal. The Telegram approval is enforced by the server only. `--permissions all` does not include it. | **Total: without approval, an attacker is root on every node, and so controls every guest, disk and backup the nodes can reach, and can erase the logs.** It is off unless you name it. Turn it off when you do not need it. |
| The server is compromised, with LXC creation on | `VM.Allocate` is granted on the pool `mcp-created` only, never on `/vms`; storage and bridge privileges on the ones you chose. The create key is pinned to `mcp-create-ops` (`keyctl` and `pair`) and to the server's IP; it refuses privileged containers and, without `pair-guests` (next row), any guest outside the pool, and the keys it installs are fixed on the node. The token cannot add guests to the pool (no `Pool.Allocate`), and Proxmox VE 9 refuses it privileged containers (no `Sys.Modify`). | **Without approval, an attacker can create containers (filling the storage), destroy those in the pool, upload or replace templates and ISOs on the template storage, and be root inside the containers of the pool.** It is also one more root-run script on the nodes. LXC creation is off unless you enable it. |
| The server is compromised, with `pair-guests` on | The same create key; its forced command says whether it may pair outside the pool, and the node enforces it. Only unprivileged containers of that node, only the fixed MCP keys, never the server's own LXC. | **Without approval, an attacker can pair every unprivileged container of the cluster, and with `commands` granted be root in all of them.** Without `commands`, read their status and logs. It is off unless you enable it. |
| The server is compromised, with Home Assistant on | Only a closed list of Home Assistant actions is exposed, after approval, with a VM snapshot first. The token belongs to a dedicated user. | **Home Assistant tokens cannot be scoped: the token can do whatever its user can, without approval**, including everything Home Assistant controls in the home. Home Assistant is off unless you enable it. |
| Root in the server's LXC, with HTTPS on (`--tls-domain`) | The Cloudflare token is limited to Zone → DNS → Edit on one zone, optionally to your public IP; it never leaves the LXC and is not readable by the service user. | **It can edit every DNS record of that zone** (it sits in `/root/.acme.sh/account.conf` for renewals). Use a zone you can afford that for, or rotate the token. HTTPS is off unless you enable it. |
| Someone presses Approve who should not | Only listed Telegram user ids, in the configured chat, before expiry. Each action can be claimed once. | Your Telegram account becomes an approval credential: protect it with 2FA. |
| Secrets end up in model context | Best-effort masking of common secret patterns. No read tool opens configuration files. | Masking is pattern-based and can miss things. Whatever the tools return is sent to the model provider. |

## Reducing what a compromise gives

Most of the residual risks above come from a permission you can leave out: `commands` (root in the guests), `power`, `snapshots`, `config`, `replication`, `ha-rules`, `cluster-shutdown`, `node-maintenance`, `grow-storage`, `create-lxc`, `pair-guests` and `node-commands`. The installer revokes the privileges and keys behind the ones you do not grant, so a compromised server does not have them either. `Sys.Console` on `/` stays while either `ha-rules` or `cluster-shutdown` is granted. See "Choosing permissions" in the README.

## What is out of scope

- Deleting or shrinking guests, disks or storage, and changing firewall, permissions or cluster networking: no tool exists for these. A command you approve (`guest_run_command`, `node_run_command`) can do anything its text says.
- Proxmox host administration beyond the optional node upgrade cycle, the optional growth of a ZFS pool on LVM the planned whole-cluster shutdown and the optional `node_run_command` (host services, other storage changes, cluster configuration).
- Public exposure: the server has no OAuth and is not meant to face the internet.
