# mcp-proxmox-secure

An [MCP](https://modelcontextprotocol.io) server that lets Claude and other AI assistants **look inside your Proxmox VE guests and fix what runs there**: read logs, service status, containers and pending updates on their own, and restart services, upgrade packages or run commands **only after you approve the exact action in Telegram**, with a snapshot taken first.

Built for homelabs and small clusters where you want an assistant to do the debugging legwork, without handing it root.

## Why another Proxmox MCP

Most Proxmox MCP servers gate writes with a `confirm: true` argument. The model sets that argument itself, so nobody actually confirms anything: a log line crafted to look like an instruction can make the model ask for an action *and* confirm it. The [MCP specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) says there should be a human in the loop able to deny tool calls, and that tool annotations are only hints.

mcp-proxmox-secure moves the decision out of the model's channel:

- **Reads run freely**, but only through fixed, validated commands. The guest enforces the same allowlist, so even a stolen read key cannot change anything.
- **Changes never run in the tool call.** They are queued, sent to you on Telegram with the exact command, and run only when an allowed Telegram user presses *Approve* before the request expires. A replayed or doubled button press runs nothing.
- **A snapshot is taken before every approved change** inside a guest, so you can roll back in one step. The server deletes its own automatic snapshots after a few days.
- **Everything is audited**: one JSON line per call on the server, the Proxmox task log for API actions, and the guest's journal for every command it receives.

It works the same with interactive clients (Claude Code, Claude Desktop) and unattended agents (n8n, your own bots), because approval does not depend on the client's UI.

## How it works

```mermaid
flowchart LR
    C[MCP clients<br/>Claude Code, agents] -->|Bearer token| S[mcp-proxmox-secure<br/>level check]
    S -->|level 0: read| R[Proxmox API<br/>read token]
    S -->|level 0: read| G1[Guest: mcp-read<br/>fixed commands]
    S -->|level 2: queue| Q[(Pending actions)]
    Q --> T[Telegram<br/>Approve / Reject]
    T -->|approved| E[Executor]
    E -->|snapshot, power, rollback| O[Proxmox API<br/>ops token]
    E -->|approved command| G2[Guest: mcp-ops<br/>root]
```

Each guest gets two locked-down SSH users. Their keys are pinned in `authorized_keys` to one script each, only accepted from the MCP server's IP:

| User | Script | Can do |
| --- | --- | --- |
| `mcp-read` | `mcp-guest-read` | A fixed list of read verbs (systemd, journal, Docker, resources, apt, allowlisted log files). Anything else is refused. |
| `mcp-ops` | `mcp-guest-ops` | Any command as root. The server only uses this key after an approval. |

## Tools

| Level | Tools | Approval |
| --- | --- | --- |
| 0, read | `cluster_status`, `list_guests`, `replication_status`, `recent_tasks`, `task_log`, `node_journal`, `node_updates`, `guest_snapshots`, `guest_services`, `guest_journal`, `guest_docker`, `guest_resources`, `guest_updates`, `guest_log`, `action_status` | None |
| 1, low impact | `guest_start`, `guest_snapshot` | None, audited |
| 2, impact | `guest_restart_service`, `guest_restart_container`, `guest_upgrade_packages`, `guest_run_command`, `guest_power` (shutdown, reboot), `guest_rollback` | Telegram, snapshot first for commands |

There is deliberately no tool to delete guests, disks or storage, or to change firewall rules, permissions or cluster networking. Proxmox host maintenance (node upgrades, host services) is out of scope for now.

Output from read tools goes through best-effort secret masking (passwords, tokens, keys, credentials in URLs). Reading a configuration file with credentials needs `guest_run_command`, so it needs your approval.

## Requirements

- Proxmox VE 9 (the read role uses `VM.GuestAgent.Audit`, added in PVE 9). Written against the PVE 9 API; early release, so test it on a non-critical guest first.
- A small LXC or VM for the server, with Python 3.11+ and `openssh-client`.
- Debian or Ubuntu guests for the SSH tools (`apt` for the update tools). Other guests still get the Proxmox API tools.
- A Telegram bot (from [@BotFather](https://t.me/BotFather)) and your Telegram user id.

## Setup

### 1. Proxmox API tokens

On any node, as root:

```bash
./pve/setup-pve-token.sh
```

This creates `mcp@pve` with two privilege-separated tokens that expire after 180 days:

- `mcp@pve!read`: `Sys.Audit`, `Sys.Syslog`, `VM.Audit`, `VM.GuestAgent.Audit`, `Datastore.Audit`, `Pool.Audit` and `SDN.Audit` on `/`.
- `mcp@pve!ops`: `VM.PowerMgmt`, `VM.Snapshot` and `VM.Snapshot.Rollback` on `/vms`.

Neither token has `Sys.Modify` or console access. On older PVE versions, `node_updates` may need `Sys.Modify`. In that case it fails, and the rest keeps working.

### 2. The server

Run **one** instance per Telegram bot: two servers polling the same bot steal each other's button presses. Pick one of three ways to run it. All of them read the same `config.toml`.

#### Option A: Docker Compose

Prepare `/etc/mcp-proxmox-secure` on the Docker host as in option C (config, `secrets/`, `ssh/`, CA), but give the SSH private keys to the container's user: `chown 10001 ssh/mcp-read ssh/mcp-ops && chmod 600 ssh/mcp-read ssh/mcp-ops`. Then:

```bash
git clone https://github.com/felipegodoycc/mcp-proxmox-secure && cd mcp-proxmox-secure
docker compose up -d --build
docker compose run --rm mcp-proxmox-secure new-client-token claude-code
```

The container runs as an unprivileged user with a read-only filesystem and no capabilities. State and the audit log live in named volumes.

#### Option B: a local process

On any Linux or macOS machine with Python 3.11+ and OpenSSH, without installing anything system-wide:

```bash
uvx --from git+https://github.com/felipegodoycc/mcp-proxmox-secure mcp-proxmox-secure serve --config ./config.toml
```

Point `audit_log` and `state_db` in the config to paths your user can write, and set `host = "127.0.0.1"` if only this machine's clients use it.

#### Option C: systemd in a dedicated LXC (recommended for always-on use)

In the LXC that will run it:

```bash
apt install -y python3-venv openssh-client
python3 -m venv /opt/mcp-proxmox-secure
/opt/mcp-proxmox-secure/bin/pip install git+https://github.com/felipegodoycc/mcp-proxmox-secure
useradd --system --home-dir /var/lib/mcp-proxmox-secure mcp-proxmox-secure
install -d -m 0750 -g mcp-proxmox-secure /etc/mcp-proxmox-secure /etc/mcp-proxmox-secure/secrets /etc/mcp-proxmox-secure/ssh

# SSH identities used to reach the guests
ssh-keygen -t ed25519 -N '' -C mcp-read -f /etc/mcp-proxmox-secure/ssh/mcp-read
ssh-keygen -t ed25519 -N '' -C mcp-ops  -f /etc/mcp-proxmox-secure/ssh/mcp-ops

# Secrets: one line each, mode 0640 root:mcp-proxmox-secure
#   secrets/pve-read-token      mcp@pve!read=<secret>
#   secrets/pve-ops-token       mcp@pve!ops=<secret>
#   secrets/telegram-bot-token  <bot token>
cp /etc/pve/pve-root-ca.pem /etc/mcp-proxmox-secure/   # copy it from a node
chgrp -R mcp-proxmox-secure /etc/mcp-proxmox-secure && chmod 0640 /etc/mcp-proxmox-secure/secrets/*
# ssh refuses private keys that others can read: owned by the service user, 0600
chown mcp-proxmox-secure /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops && chmod 0600 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops

cp config.example.toml /etc/mcp-proxmox-secure/config.toml   # then edit it
/opt/mcp-proxmox-secure/bin/mcp-proxmox-secure new-client-token claude-code   # add the printed line to [clients]

cp deploy/mcp-proxmox-secure.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now mcp-proxmox-secure
```

To find your Telegram user id and the chat id, send a message to your bot and open `https://api.telegram.org/bot<token>/getUpdates`.

### 3. Each guest

Copy the `guest/` folder to the guest (for an LXC, `pct push` from the node works) and run, as root:

```bash
./install-guest.sh --from <mcp-server-ip> \
  --read-key "$(cat mcp-read.pub)" \
  --ops-key  "$(cat mcp-ops.pub)"    # leave out for read-only guests
```

Then add the guest to `[guests]` in `config.toml`. Pin its host key on the server:

```bash
ssh-keyscan <guest-ip> >> /etc/mcp-proxmox-secure/ssh/known_hosts
```

To let the assistant read a log file, add its absolute path to `/etc/mcp-guest/logs.allow` on that guest.

### 4. Connect a client

Claude Code:

```bash
claude mcp add --transport http proxmox https://<mcp-server>:8765/mcp \
  --header "Authorization: Bearer <token>"
```

Any client that speaks Streamable HTTP and can send a bearer token works the same way.

## Exposure

Keep the server on your LAN or a VPN such as Tailscale, and enable TLS (`tls_cert`, `tls_key`). claude.ai on the web and mobile cannot reach private addresses and requires OAuth for remote connectors, which this server does not implement. Use Claude Code or your own agents from inside your network.

## Security model

Read [SECURITY.md](SECURITY.md) before you deploy. In short:

- The guest, not the server, decides what the read key may do.
- The ops key is root on every guest that has it, and it lives on the server. Anyone who takes over the server can use it **without** Telegram. Treat the server like a jump host: a dedicated, minimal, patched LXC.
- The reason shown in Telegram is written by the model. Judge the command, not the story.

## Roadmap

- Short-lived SSH certificates signed only after approval, so a compromised server holds no standing root key.
- MCP elicitation as an extra confirmation step for interactive clients.
- Optional Proxmox host maintenance (node updates through maintenance mode, one node at a time).

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
shellcheck guest/* pve/*.sh
```

## License

MIT
