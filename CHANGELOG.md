# Changelog

## Unreleased

- Fix: `cluster_shutdown` failed with `Temporary failure in name resolution` and left the nodes up when the DNS server was one of the HA guests it had just stopped: the Telegram notice before the node shutdowns is now best-effort.
- Choose what the MCP may do: the installer explains nine permissions (`power`, `snapshots`, `config`, `replication`, `ha-rules`, `cluster-shutdown`, `commands`, `node-maintenance`, `create-lxc`), with what each needs and risks, and asks which to grant on the first run. Change them later with `--reconfigure permissions` or `--permissions LIST|all|none`. The server only exposes the matching tools, `mcp_version` lists the permissions, and what is left out is revoked (roles, SSH keys on the nodes, the root key for guests). Existing installations keep everything they had. `node_upgrade` and `node_maintenance_status` no longer appear when node maintenance is off.
- Optional LXC creation (`--create-lxc yes`, off by default), after approval in Telegram: `lxc_template_download`, `lxc_create` (unprivileged only, never overwrites a VMID, every parameter in the message) and `lxc_pair`, which makes the `guest_*` tools work in the new container; `lxc_create_options` (read) lists templates, the next free VMID and free space. The ops token gains `VM.Allocate` on the pool `mcp-created` only, `Datastore.AllocateSpace`, `Datastore.AllocateTemplate` and `SDN.Use` on the storages and bridge you choose. `keyctl`, which Proxmox reserves to `root@pam`, and pairing go through `mcp-create-ops`, the only command a new root SSH key may run on the nodes. Existing installations: re-run the installer with that option. See the README for the cost. New skill `create-lxc`.

## 0.2.0 (2026-12-24)

- Tools that need approval now tell the client that approval is expected (MCP progress notification) and wait up to one minute for approval and execution, returning the result directly. After that the call returns the action id; the request stays valid and the client checks with `action_status`. Clients need a tool timeout above 60 seconds.
- Fix: the `MCPPower` ACL on `/nodes` replaced the inherited `MCPRead`, so node reads returned HTTP 403 (`Sys.Audit`): `node_journal`, `node_updates`, task status, and with it every approved change that takes a snapshot first. The installer now grants both roles there. Re-run it, or run `pveum acl modify /nodes -user mcp@pve -role MCPRead` on a node.
- Add read tools `guest_config` (a guest's Proxmox configuration, secrets masked) and `mcp_permissions` (effective privileges of this server's read or ops token, through `/access/permissions`; no new privilege). `cluster_shutdown` now refuses early when the ops token lacks `Sys.PowerMgmt` on a node.
- Fix: the installer reaches other nodes with `HostKeyAlias=<node>`, as Proxmox VE 9 stores node host keys by name.

- Add `cluster_shutdown` and `cluster_ha_restore`, after approval in Telegram: a planned power-off of the whole cluster that saves and stops every HA resource (no migration), keeps this server's LXC running as `ignored`, shuts down every node (its own last), and after power-on puts the saved HA states back. The ops token gains `Sys.PowerMgmt` on `/nodes` (role `MCPPower`); re-run the installer to apply. See the README for the risk.

- Add Telegram-approved MCP server updates and version/status reporting. Existing installations need one manual installer re-run.

- Add `cluster_ha_rules` and approval-gated `cluster_ha_rule_set` for Proxmox VE 9 node-affinity rules. Re-run the installer to apply the new role.

- HTTPS without exposing the server: installer `--tls-domain NAME` gets a Let's Encrypt certificate in the LXC with acme.sh (pinned 3.1.8, ECDSA P-384) through a Cloudflare DNS challenge (`--tls-cf-token-file`, `--tls-cf-zone-id`; token on stdin, never on a command line), sets `tls_cert`/`tls_key`, renews from cron and checks that the server answers over HTTPS. Client URLs printed by the installer use `https://NAME:8765/mcp` once it is on. `--tls-domain none` goes back to HTTP.
- Docs: the LXC with HA is the official installation; the node, Docker Compose, local process and manual setups moved to `docs/other-install-methods.md` (and `.es.md`).
- Plugin: the repository is a Claude Code plugin and marketplace (`.claude-plugin/`, asks for the server URL and token, token kept in the keychain) and an Agent Plugins package (`plugin.json`) for Codex and others. It ships ten workflow skills in `skills/` so agents follow assess, investigate, propose, apply, verify, report instead of improvising.
- Docs: README (English and Spanish) opens with a diagram of the read and change paths (`docs/img/flow.svg`, `docs/img/flow.es.svg`), replacing the Mermaid chart.
- Docs: the Home Assistant user must be an administrator (logs and Supervisor actions return 401 otherwise).
- Home Assistant: `ha_core_log` is replaced by `ha_log` (Core, Supervisor, host or one app), read through `/api/hassio/<source>/logs`; `/api/error_log` no longer exists in current Home Assistant (HTTP 404).
- Optional Home Assistant OS support through its REST API (installer `--homeassistant URL`, `--ha-token-file`, `--ha-vmid`): reads `ha_status`, `ha_updates`, `ha_log`; after approval in Telegram, with a Proxmox snapshot of the Home Assistant VM first, `ha_update_install` (with a Home Assistant backup where supported), `ha_app_restart`, `ha_restart`, `ha_backup`. The token cannot be scoped; see SECURITY.md.
- Fix: `storage_content` returned no guest disks, because Proxmox hides them from a token without `VM.Config.Disk` on the guest. It now reads through the ops token (still a fixed GET), which gains `Datastore.Audit` on `/storage`. Re-run the installer to apply.
- Telegram messages use HTML formatting: target, action, the exact command in a code block, reason, snapshot, expiry and client. Pressing a button updates the same message (approved/rejected/done/failed, by whom) and the result is a reply to it. The buttons are removed once a request is decided. All untrusted text is escaped.
- Every tool that needs approval takes a required `explanation` argument: the model says what the action will do, shown in Telegram as written by the model, unverified. The fixed tools also show the server's own text for what they do. Clients that called these tools without it get a validation error.
- Approval messages show the client token's name and the application name the MCP client reports. Installer `--add-client NAME` creates one more named token (e.g. for Codex); README shows the Codex configuration.
- `storage_content` (read): volumes on a storage of a node, e.g. leftover replicated disks. `replication_create` and `replication_run`, after approval in Telegram: add a replication job for a guest, or run one now. The ops token gains `VM.Replicate`; every installer run now updates the roles, so re-run it to get the privilege.
- Installer: warns instead of reporting "already configured" when a new server LXC reuses a VMID that still has a replication job from an earlier guest (the cause of "No common base snapshot"). README section on repairing that error.
- Optional node maintenance (`--node-maintenance yes`, off by default): `node_upgrade` puts one node into HA maintenance mode, waits for its HA services to migrate, runs `apt-get dist-upgrade`, reboots if a newer kernel was installed and leaves maintenance mode, after approval in Telegram. `node_maintenance_status` reads its state and log. The approval message warns when the other nodes may lack memory for the HA guests that move, and Telegram gets the outcome when the cycle ends. It runs through `mcp-node-ops`, the only command a new root SSH key may run on the nodes.

## 0.1.0 (2026-12-11)

First release.

- MCP server (Streamable HTTP, bearer token per client) for Proxmox VE 9 guests.
- Read tools that run freely: cluster, replication, tasks, node journal and updates, and inside guests services, journal, Docker, resources, pending updates and allowlisted log files, through a fixed-verb SSH dispatcher enforced by the guest.
- Impact tools that only run after approval in Telegram: restart services or containers, upgrade packages, run a command (snapshot first), shutdown or reboot, rollback, change guest configuration (rejected if it changed since the request) and resize a disk.
- Audit log, best-effort secret masking, automatic snapshot pruning, Proxmox API failover between nodes.
- `pve/install.sh`: one-line installer run from any node. Creates the API tokens and SSH identities, pairs the guests you pick (LXC through `pct`, VMs through the guest agent, host keys read from inside), and runs the server in an LXC with HA and ZFS replication, on the node, or prepares the config for Docker or a local process. Re-run to add guests, update, reconfigure Telegram or resume a failed run.
