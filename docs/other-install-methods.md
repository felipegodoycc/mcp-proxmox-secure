# Other installation methods

[← Back to the README](../README.md#installation) · [Español](other-install-methods.es.md)

The [official installation](../README.md#installation) puts the server in an LXC with HA. Use one of these only if that does not fit your setup.

## Alternative: on a Proxmox node

`install.sh --server node` installs the server on the node itself, in a virtualenv under `/opt/mcp-proxmox-secure`, with the same unprivileged user and systemd sandboxing. It is the simplest setup: no extra guest, and it keeps working when guests fail. But:

- **It adds software to the hypervisor.** A remote code execution bug in the server plus a local privilege escalation would give an attacker the node and, through the cluster's root SSH, the whole cluster. Keep port 8765 on your LAN or VPN, never on the internet.
- **The ops key lives on the hypervisor.** It is root on every guest you allowed changes on, and anyone who reads it can use it without Telegram.
- **It is not highly available.** If that node goes down, the MCP goes down with it.
- The only system package it may install is `python3-venv`. Do not run it in Docker on the node: Proxmox [recommends](https://pve.proxmox.com/pve-docs/chapter-pct.html) running application containers inside a VM.

## Other ways to run the server

Run **one** instance per Telegram bot: two servers polling the same bot steal each other's button presses.

### Step 1, on a node: prepare the cluster and the guests

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/felipegodoycc/mcp-proxmox-secure/main/pve/install.sh)" -- --server none --mcp-ip <IP of the machine that will run the server>
```

This does everything except installing the server (Telegram questions and client token included), and leaves the configuration in `/root/mcp-proxmox-secure-config`. `--mcp-ip` matters: each guest only accepts the MCP keys from that address.

### Step 2, manual: finish the configuration

In `/root/mcp-proxmox-secure-config`:

1. If you skipped the Telegram questions, fill in `[telegram]` in `config.toml` (`chat_id`, `approver_ids`) and write the bot token, alone on one line, to `secrets/telegram-bot-token`.
2. Copy the directory to the server machine as `/etc/mcp-proxmox-secure` (the paths in `config.toml` point there): `scp -r /root/mcp-proxmox-secure-config root@<server>:/etc/mcp-proxmox-secure`.
3. The installer printed a client token for Claude Code. For more clients, or if you lost it, create one on the server machine and paste the line it prints under `[clients]`: `mcp-proxmox-secure new-client-token claude-code` (with Docker: `docker compose run --rm mcp-proxmox-secure new-client-token claude-code`).

### Step 3a: Docker Compose

The container runs as uid 10001, with a read-only filesystem and no capabilities. It needs to read the config and own its SSH keys:

```bash
chown -R root:10001 /etc/mcp-proxmox-secure
find /etc/mcp-proxmox-secure -type d -exec chmod 0750 {} + && find /etc/mcp-proxmox-secure -type f -exec chmod 0640 {} +
chown 10001 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops
chmod 0600 /etc/mcp-proxmox-secure/ssh/mcp-read /etc/mcp-proxmox-secure/ssh/mcp-ops

git clone https://github.com/felipegodoycc/mcp-proxmox-secure && cd mcp-proxmox-secure
docker compose up -d --build
```

With node maintenance, growing storage, LXC creation or pairing of existing containers on, do the same for `ssh/mcp-node` and `ssh/mcp-create`.

State and the audit log live in named volumes.

### Step 3b: a local process

On Linux or macOS with Python 3.11+ and OpenSSH, nothing installed system-wide. Keep the config directory wherever you like, but then fix the paths in `config.toml` to match, and point `audit_log` and `state_db` to paths your user can write. The SSH private keys must be owned by your user with mode 0600.

```bash
uvx --from git+https://github.com/felipegodoycc/mcp-proxmox-secure mcp-proxmox-secure serve --config ./config.toml
```

Set `host = "127.0.0.1"` in `[server]` if only this machine's clients use it.

### Without the installer

Everything the installer does can be done by hand: `pve/setup-pve-token.sh` creates the user and tokens (it prints the secrets; save each as `mcp@pve!read=<secret>` in `secrets/pve-read-token` and `secrets/pve-ops-token`), `ssh-keygen -t ed25519` creates `ssh/mcp-read` and `ssh/mcp-ops`, `/etc/pve/pve-root-ca.pem` is the CA, and in each guest you run `guest/install-guest.sh --from <server-ip> --read-key "<mcp-read.pub>" [--ops-key "<mcp-ops.pub>"]`, then add it to `[guests]` and its host key to `ssh/known_hosts`. Start from `config.example.toml`.
