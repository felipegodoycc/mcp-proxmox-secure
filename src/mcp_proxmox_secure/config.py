"""Configuration, read from one TOML file (see config.example.toml)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def _secret(path: str) -> str:
    value = Path(path).read_text().strip()
    if not value:
        raise ValueError(f"secret file {path} is empty")
    return value


# node maintenance, growing storage, node commands, LXC creation, pairing and Home Assistant: permissions granted by
# their own sections
PERMISSIONS = frozenset({"power", "snapshots", "config", "replication", "ha-rules", "cluster-shutdown", "commands"})


@dataclass(frozen=True)
class Guest:
    vmid: int
    host: str | None = None  # SSH address; without it only the PVE API tools work
    snapshot_before_changes: bool = True


@dataclass(frozen=True)
class Create:
    """LXC creation: where new containers may go, and the root key pinned to mcp-create-ops on every node."""

    ssh_key: str
    storage: str
    template_storage: str
    bridge: str
    hosts: dict[str, str]  # node name -> SSH address


@dataclass(frozen=True)
class Config:
    # server
    listen_host: str
    listen_port: int
    tls_cert: str | None
    tls_key: str | None
    clients: dict[str, str]  # client name -> sha256 hex of its bearer token
    audit_log: Path
    state_db: Path
    # proxmox
    pve_urls: list[str]
    pve_verify: str | bool
    pve_read_token: str
    pve_ops_token: str
    # ssh
    ssh_read_key: str
    ssh_ops_key: str
    ssh_known_hosts: str
    ssh_timeout: int
    # approvals
    telegram_bot_token: str
    telegram_chat_id: int
    telegram_approvers: frozenset[int]
    approval_ttl_minutes: int
    snapshot_retention_days: int
    guests: dict[int, Guest] = field(default_factory=dict)
    permissions: frozenset[str] = PERMISSIONS
    # node maintenance (optional): root key pinned to mcp-node-ops on every node, node name -> SSH address
    ssh_node_key: str | None = None
    nodes: dict[str, str] = field(default_factory=dict)
    grow_hosts: dict[str, str] = field(default_factory=dict)  # growing ZFS pools (optional), with the same key
    # commands on the nodes (optional): an unrestricted root key on every node, node name -> SSH address
    ssh_shell_key: str | None = None
    shell_hosts: dict[str, str] = field(default_factory=dict)
    create: Create | None = None  # LXC creation (optional)
    # pairing existing containers (optional): the same root key as LXC creation, node name -> SSH address
    ssh_pair_key: str | None = None
    pair_hosts: dict[str, str] = field(default_factory=dict)
    # Home Assistant OS (optional): REST API with a long-lived token; ha_vmid gets a snapshot before changes
    ha_url: str | None = None
    ha_token: str | None = None
    ha_verify: str | bool = True
    ha_vmid: int | None = None


def load(path: str | Path) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    srv, pve, ssh, tg = raw["server"], raw["pve"], raw["ssh"], raw["telegram"]
    clients = raw.get("clients", {})
    if not clients:
        raise ValueError("[clients] needs at least one entry: name = sha256 of its token")
    for name, digest in clients.items():
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"client {name}: value must be a lowercase sha256 hex digest")
    guests = {
        int(vmid): Guest(
            vmid=int(vmid),
            host=g.get("host"),
            snapshot_before_changes=g.get("snapshot_before_changes", True),
        )
        for vmid, g in raw.get("guests", {}).items()
    }
    permissions = frozenset(raw.get("permissions", {}).get("granted", PERMISSIONS))
    if unknown := permissions - PERMISSIONS:
        raise ValueError(f"[permissions] granted: unknown {', '.join(sorted(unknown))}")
    nodes, grow, pair = raw.get("nodes", {}), raw.get("grow", {}), raw.get("pair", {})
    shell = raw.get("shell", {})
    hass = raw.get("homeassistant", {})
    approvers = frozenset(int(i) for i in tg["approver_ids"])
    if not approvers:
        raise ValueError("telegram.approver_ids must list at least one Telegram user id")
    state_db = Path(srv.get("state_db", "/var/lib/mcp-proxmox-secure/state.db"))
    return Config(
        listen_host=srv.get("host", "127.0.0.1"),
        listen_port=int(srv.get("port", 8765)),
        tls_cert=srv.get("tls_cert"),
        tls_key=srv.get("tls_key"),
        clients=clients,
        audit_log=Path(srv.get("audit_log", "/var/log/mcp-proxmox-secure/audit.jsonl")),
        state_db=state_db,
        pve_urls=[pve["url"]] if isinstance(pve["url"], str) else list(pve["url"]),
        pve_verify=pve.get("ca_bundle", True),
        pve_read_token=_secret(pve["read_token_file"]),
        pve_ops_token=_secret(pve["ops_token_file"]),
        ssh_read_key=ssh["read_key"],
        ssh_ops_key=ssh["ops_key"],
        # ssh takes several files: the installer's, and the one lxc_pair writes
        ssh_known_hosts=f"{ssh['known_hosts']} {state_db.with_name('paired-known-hosts')}",
        ssh_timeout=int(ssh.get("timeout", 60)),
        telegram_bot_token=_secret(tg["bot_token_file"]),
        telegram_chat_id=int(tg["chat_id"]),
        telegram_approvers=approvers,
        approval_ttl_minutes=int(tg.get("approval_ttl_minutes", 15)),
        snapshot_retention_days=int(raw.get("snapshots", {}).get("retention_days", 3)),
        guests=guests,
        permissions=permissions,
        ssh_node_key=nodes.get("ssh_key") or grow.get("ssh_key"),
        nodes=dict(nodes.get("hosts", {})) if nodes.get("ssh_key") else {},
        grow_hosts=dict(grow.get("hosts", {})) if grow.get("ssh_key") else {},
        ssh_shell_key=shell.get("ssh_key"),
        shell_hosts=dict(shell.get("hosts", {})) if shell.get("ssh_key") else {},
        create=Create(**raw["create"]) if "create" in raw else None,
        ssh_pair_key=pair.get("ssh_key"),
        pair_hosts=dict(pair.get("hosts", {})) if pair.get("ssh_key") else {},
        ha_url=hass.get("url"),
        ha_token=_secret(hass["token_file"]) if hass.get("url") else None,
        ha_verify=hass.get("ca_bundle", True),
        ha_vmid=int(hass["vmid"]) if hass.get("vmid") else None,
    )
