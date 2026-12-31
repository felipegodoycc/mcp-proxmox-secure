"""MCP tools for operating Proxmox VE guests.

Levels:
  0 read     - cluster state and fixed diagnostics inside guests; no approval.
  1 low      - start a stopped guest, take a snapshot; no approval, audited.
  2 impact   - restart services or containers, upgrade packages, run a command,
               shut down, reboot or roll back a guest. These run only
               after a person approves them in Telegram, and SSH actions
               take a snapshot first. mcp_update reinstalls and restarts this server.
  3 node     - upgrade one Proxmox node (HA maintenance mode, apt dist-upgrade,
               reboot if needed), after approval, through mcp-node-ops on the node.
               Also there, and optional: grow a ZFS pool that sits on an LVM volume.
               A separate option, node_run_command, runs any approved command as root on a node.
  3 cluster  - planned power-off of the whole cluster: stop every HA resource (saving
               its state), shut down all nodes; restore the saved HA states after power-on.
  lxc_*      - optional: download a template, create an unprivileged LXC in the pool
               mcp-created and pair it, each after approval. A separate option lets
               lxc_pair take any other unprivileged LXC too.
  ha_*       - optional Home Assistant OS through its REST API: reads, and a closed
               list of actions after approval with a snapshot of its VM first.
Apart from approved free commands, nothing here deletes or shrinks guests, disks or storage,
or changes firewall, permissions or cluster networking.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.routing import Mount

from . import __version__, approvals
from .approvals import Action, Store, Telegram
from .config import PERMISSIONS, Config, Guest
from .ha import HA, HAError
from .pve import PVE, PVEError
from .redact import redact
from .ssh import SSH

UPDATE_DIR = Path("/var/lib/mcp-proxmox-secure")
UPDATER = Path("/usr/local/sbin/mcp-proxmox-secure-update")

log = logging.getLogger(__name__)

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
LOW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
IMPACT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

UNIT = re.compile(r"^[A-Za-z0-9@_.:][A-Za-z0-9@_.:-]{0,127}$")
CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SNAPSHOT = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,39}$")
AUTO_SNAPSHOT_PREFIX = "mcpauto-"
CREATE_POOL = "mcp-created"  # also in pve/mcp-create-ops and pve/setup-pve-token.sh

Lines = Annotated[int, Field(ge=1, le=2000, description="How many lines, newest last (1-2000).")]
Reason = Annotated[str, Field(min_length=5, max_length=500, description="Why this is needed; shown to the approver.")]
Explanation = Annotated[
    str,
    Field(
        min_length=10,
        max_length=1000,
        description="Plain-language explanation of what this action will do, part by part, and what it changes,"
        " restarts or interrupts, for a person deciding whether to approve it. Write it in the user's language.",
    ),
]
Vmid = Annotated[int, Field(ge=100, le=999_999_999, description="Guest VMID.")]
Node = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,63}$", description="Proxmox node name.")]
HA_SID = re.compile(r"^(ct|vm):[0-9]+$")
Storage = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$", description="Proxmox storage id.")]
JobId = Annotated[str, Field(pattern=r"^[1-9][0-9]{2,8}-[0-9]{1,3}$", description="Replication job id, e.g. 108-0.")]

# The permission each tool needs; tools without one are always there. See the installer for what each grants.
TOOL_PERMISSION = {
    "guest_start": "power",
    "guest_power": "power",
    "guest_snapshot": "snapshots",
    "guest_rollback": "snapshots",
    "guest_configure": "config",
    "guest_resize_disk": "config",
    "storage_content": "config",  # without VM.Config.Disk, Proxmox silently hides guest disks from the list
    "replication_create": "replication",
    "replication_run": "replication",
    "cluster_ha_rule_set": "ha-rules",
    "cluster_shutdown": "cluster-shutdown",
    "cluster_ha_restore": "cluster-shutdown",
    "guest_restart_service": "commands",
    "guest_restart_container": "commands",
    "guest_upgrade_packages": "commands",
    "guest_run_command": "commands",
    "node_maintenance_status": "node-maintenance",
    "node_upgrade": "node-maintenance",
    "node_zfs_grow": "grow-storage",
    "node_run_command": "node-commands",
}

# The same for queued actions, by kind: one requested before a permission was taken away must not run after.
KIND_PERMISSION = {
    "power": "power",
    "rollback": "snapshots",
    "guest_config": "config",
    "disk_resize": "config",
    "replication_create": "replication",
    "replication_run": "replication",
    "cluster_ha_rule": "ha-rules",
    "cluster_shutdown": "cluster-shutdown",
    "cluster_ha_restore": "cluster-shutdown",
    "ssh": "commands",
    "node_upgrade": "node-maintenance",
    "pool_grow": "grow-storage",
    "node_ssh": "node-commands",
    "lxc_template_download": "create-lxc",
    "lxc_create": "create-lxc",
}  # lxc_pair: see Ops.pair_host

INSTRUCTIONS = """\
Operate a Proxmox VE cluster and the services inside its LXC containers and VMs.
For Home Assistant OS, when the ha_* tools are present, use them instead of SSH.
Read tools run immediately. Tools that change something (restarts, upgrades,
commands, power, rollback) require human approval in Telegram. The call waits up
to 60 seconds for approval and execution. If still pending or running, check
action_status with the returned id and do not request the action again.
Never try to work around an approval or a refusal. Prefer
reading logs and status before proposing a change. In explanation, say plainly
what the action will do and what it interrupts; in reason, why it is needed. The
approver reads both, in the user's language. Do not read secrets or configuration files with
credentials unless the user asked for it; that requires guest_run_command.
node_run_command, when present, is root on a hypervisor with no snapshot: use it only
when no other tool fits, and say in explanation how to undo what it changes.
If a tool you need does not exist, its permission may be off: mcp_version lists
them. Tell the user, who can change them with the installer; do not work around it."""


def h(value: Any) -> str:
    """Escape for Telegram HTML: model-, guest- and command-supplied text must not become markup."""
    return html.escape(str(value), quote=False)


def gib(size: int) -> str:
    return f"{size / 1024**3:.1f} GiB"


def who(approver: str) -> str:
    """'telegram:<id>:<username>' -> '@username', or the id when there is no username."""
    _, uid, name = [*approver.split(":", 2), "", ""][:3]
    return f"@{name}" if name else uid


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def client_for(authorization: str | None, clients: dict[str, str]) -> str | None:
    """Map an 'Authorization: Bearer <token>' header to the client name, comparing digests in constant time."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    digest = token_digest(authorization[7:].strip())
    match = None
    for name, expected in clients.items():
        if hmac.compare_digest(digest, expected):
            match = name
    return match


class BearerAuth:
    """ASGI middleware: every HTTP request needs a known bearer token."""

    def __init__(self, app: Any, clients: dict[str, str]) -> None:
        self.app, self.clients = app, clients

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if client_for(headers.get(b"authorization", b"").decode(errors="replace"), self.clients) is None:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"invalid or missing bearer token"}'})
                return
        await self.app(scope, receive, send)


class Audit:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        self._path = path

    def write(self, **event: Any) -> None:
        event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **event}
        with self._path.open("a") as f:
            f.write(json.dumps(event, default=str) + "\n")


class Ops:
    """Shared state and the logic behind the tools."""

    def __init__(self, cfg: Config, pve: PVE, ssh: SSH, store: Store, telegram: Telegram, audit: Audit,
                 ha: HA | None = None) -> None:  # fmt: skip
        self.cfg, self.pve, self.ssh, self.store, self.tg, self.audit = cfg, pve, ssh, store, telegram, audit
        self.ha = ha
        # Guests paired by lxc_pair. The configuration is read-only for this service, so they live next to
        # the state database; a guest the installer paired (in the configuration) wins.
        self.paired: dict[str, dict[str, str]] = {}
        self.static_guests = frozenset(cfg.guests)
        if self.paired_file.exists():
            self.paired = json.loads(self.paired_file.read_text(encoding="utf-8"))
        for vmid, g in self.paired.items():
            cfg.guests.setdefault(int(vmid), Guest(int(vmid), g["host"]))
        self.approval_wait_s, self.approval_poll_s = 60, 1  # wait for approval and execution
        self.node_poll_s, self.node_poll_max = 60, 180  # watch a node cycle for up to 3 hours
        self.ha_stop_poll_s, self.ha_stop_timeout_s = 5, 900  # cluster_shutdown: wait for HA guests to stop
        self.hostname = socket.gethostname()  # finds this server's own guest (the installer names it)
        self._watchers: set[asyncio.Task[None]] = set()
        self._messages: dict[str, int] = {}  # action id -> its Telegram approval message, for replies

    def client_app(self, ctx: Context) -> str | None:
        """Name and version the MCP client announced at initialize (self-reported, unverified)."""
        try:
            info = ctx.session.client_params.client_info
            return f"{info.name} {info.version}".strip()
        except Exception:
            return None

    def client(self, ctx: Context) -> str:
        return client_for((ctx.headers or {}).get("authorization"), self.cfg.clients) or "unknown"

    def host(self, vmid: int) -> str:
        g = self.cfg.guests.get(vmid)
        if g is None or not g.host:
            raise ToolError(f"guest {vmid} has no SSH host in the server config; only PVE API tools work for it")
        return g.host

    async def read(self, ctx: Context, tool: str, vmid: int, *words: str) -> str:
        try:
            res = await self.ssh.read(self.host(vmid), *words)
        except ValueError as e:
            raise ToolError(str(e)) from e
        self.audit.write(client=self.client(ctx), tool=tool, level=0, vmid=vmid, args=words, exit=res.exit_code)
        text = redact(res.output)
        if res.exit_code == 255:
            raise ToolError(f"SSH to guest {vmid} failed: {text.strip()}")
        if res.exit_code == 2 and "mcp-guest-read:" in text:
            raise ToolError(text.strip())
        return text if res.exit_code == 0 else f"[exit code {res.exit_code}]\n{text}"

    async def run_task(self, upid: str) -> str:
        status = await self.pve.wait_task(upid)
        return f"task {upid}: {status.get('exitstatus')}"

    async def request(self, ctx: Context, tool: str, vmid: int, kind: str, params: dict[str, Any], reason: str,
                      what: str, target: str | None = None, code: str | None = None,
                      explanation: str = "", fixed: str | None = None) -> str:  # fmt: skip
        """Queue an action and ask for approval in Telegram.

        target describes a non-guest target (a node); code is shown verbatim (a command, changes);
        explanation is the model's account of what the action does; fixed is this server's own text for it.
        """
        if target is None:
            try:
                g = await self.pve.guest(vmid)
            except PVEError as e:
                raise ToolError(str(e)) from e
            kind_name = "CT" if g["type"] == "lxc" else "VM"
            target = f"{kind_name} {vmid} · {g.get('name', '?')} · on {g['node']} ({g.get('status')})"
        snapshot = self.snapshots(kind, vmid)
        ttl = self.cfg.approval_ttl_minutes
        client = self.client(ctx)
        app = self.client_app(ctx)
        lines = [
            "🛠 <b>Approval needed</b>",
            "",
            f"<b>Target:</b> {h(target)}",
            f"<b>Action:</b> {h(what)}",
        ]
        if code:
            lines.append(f"<pre>{h(code)}</pre>")
        if fixed:
            lines += ["", "<b>What it does</b>", h(fixed)]
        if explanation:
            lines += ["", "<b>Explanation</b> <i>(written by the model, unverified)</i>", h(explanation)]
        lines += [
            "",
            "<b>Reason</b> <i>(written by the model, unverified)</i>",
            h(reason),
            "",
            f"📸 Snapshot first: {'yes' if snapshot else 'no'} · ⏳ expires in {ttl} min",
            f"👤 Token: <code>{h(client)}</code>" + (f" · app: {h(app)} <i>(self-reported)</i>" if app else ""),
        ]
        summary = "\n".join(lines)
        a = self.store.add(client, kind, vmid, params, reason, summary, ttl * 60)
        self.audit.write(client=client, tool=tool, level=2, vmid=vmid, action_id=a.id, outcome="requested",
                         params=params, reason=reason)  # fmt: skip
        try:
            await self.tg.ask(a)
        except Exception as e:
            self.store.finish(a.id, approvals.FAILED, f"could not send the approval request: {e}", approvals.PENDING)
            raise ToolError(f"could not send the approval request to Telegram: {e}") from e
        deadline = time.monotonic() + self.approval_wait_s
        try:
            await ctx.report_progress(
                0,
                message=f"Action {a.id} is waiting for human approval in Telegram. Nothing has run yet. "
                f"This call waits up to {self.approval_wait_s} s for approval and execution.",
            )
        except Exception:
            log.exception("could not report progress for action %s", a.id)

        while True:
            current = self.store.get(a.id)
            if current is None:
                raise ToolError("unknown action id")
            if current.status not in (approvals.PENDING, approvals.RUNNING):
                by = f" by {current.approver}" if current.approver else ""
                return f"Action {a.id}: {current.status}{by}\n{current.result or ''}"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self.approval_poll_s, remaining))

        state = "Approved and still running."
        if current.status == approvals.PENDING:
            state = (
                f"Still waiting for approval in Telegram. Expires in {ttl} min from the request. Nothing has run yet."
            )
        return (
            f"Action {a.id}: wait ended after {self.approval_wait_s} s. {state} "
            "This call no longer waits. Check manually with action_status. Do not request it again."
        )

    async def decide(self, action_id: str, approved: bool, approver: str, message_id: int | None = None) -> None:
        """Called by the Telegram poller for a valid button press on the approval message message_id."""
        a = self.store.get(action_id)

        async def mark(status_line: str) -> None:
            if message_id is not None and a is not None:
                await self.tg.edit(message_id, f"{a.summary}\n\n{status_line} · <code>{a.id}</code>")

        if a is None or a.status != approvals.PENDING:
            state = a.status if a else "unknown action"
            await mark(f"⌛ <b>{h(state.capitalize())}</b>, nothing ran")
            if a is None or message_id is None:
                await self.tg.notify(f"Action <code>{h(action_id)}</code>: nothing to do ({h(state)}).")
            return
        if not approved:
            if self.store.finish(a.id, approvals.REJECTED, "rejected by the approver", approvals.PENDING, approver):
                self.audit.write(tool="approval", action_id=a.id, outcome="rejected", approver=approver)
                await mark(f"🚫 <b>Rejected</b> by {h(who(approver))}")
            return
        if not self.store.claim(a.id, approver):
            await mark("⌛ <b>Already handled or expired</b>, nothing ran")
            return
        self.audit.write(tool="approval", action_id=a.id, outcome="approved", approver=approver)
        if message_id is not None:
            self._messages[a.id] = message_id
        await mark(f"▶️ <b>Approved</b> by {h(who(approver))}, running…")
        try:
            result = await self.execute(a)
            ok = not result.startswith("FAILED")
        except Exception as e:
            log.exception("action %s failed", a.id)
            result, ok = f"FAILED: {e}", False
        status = approvals.DONE if ok else approvals.FAILED
        self.store.finish(a.id, status, result, approvals.RUNNING)
        self.audit.write(tool="execute", action_id=a.id, vmid=a.vmid, outcome=status, result=result[-2000:])
        if ok:
            await mark(f"✅ <b>Done</b> · approved by {h(who(approver))}")
        else:
            await mark(f"❌ <b>Failed</b> · approved by {h(who(approver))}")
        icon, word = ("✅", "Done") if ok else ("❌", "Failed")
        await self.tg.notify(f"{icon} <b>{word}</b> <code>{a.id}</code>\n<pre>{h(result[-3500:])}</pre>", message_id)

    def node_host(self, node: str) -> str:
        if node not in self.cfg.nodes:
            raise ToolError(f"node {node} is not set up for maintenance (installer option --node-maintenance yes)")
        return self.cfg.nodes[node]

    async def node_cmd(self, node: str, *words: str, host: str | None = None) -> tuple[int, str]:
        try:
            res = await self.ssh.node(host or self.node_host(node), *words)
        except ValueError as e:
            raise ToolError(str(e)) from e
        return res.exit_code, redact(res.output)

    async def watch_node(self, node: str, action_id: str) -> None:
        """Tell Telegram how a node cycle ended. SSH fails while the node reboots: keep asking.

        shortcut: the watch lives in this process; if the server restarts mid-cycle (e.g. its LXC
        migrates off the node) nobody is told, and node_maintenance_status is the way to look.
        """
        for _ in range(self.node_poll_max):
            await asyncio.sleep(self.node_poll_s)
            try:
                code, out = await self.node_cmd(node, "status")
            except ToolError:
                continue
            state = next((line.split()[1:] for line in out.splitlines() if line.startswith("state: ")), [])
            if code == 0 and state and state[0] in ("completed", "failed"):
                self.audit.write(tool="node_upgrade", action_id=action_id, node=node, outcome=state[0])
                icon = "✅" if state[0] == "completed" else "❌"
                text = f"{icon} <b>Node {h(node)} maintenance {h(state[0])}</b>\n{h(' '.join(state[2:]))}"
                await self.tg.notify(text, self._messages.get(action_id))
                return
        await self.tg.notify(
            f"⚠️ <b>Node {h(node)} maintenance</b>: no result yet, see node_maintenance_status",
            self._messages.get(action_id),
        )

    @property
    def paired_file(self) -> Path:
        return self.cfg.state_db.with_name("paired-guests.json")

    def set_paired(self, vmid: int, host: str | None = None, hostkey: str = "") -> None:
        """Remember the address and SSH host key of a guest paired by lxc_pair; without host, forget it."""
        if host is None:
            if self.paired.pop(str(vmid), None) is None:
                return
            self.cfg.guests.pop(vmid, None)
        else:
            self.paired[str(vmid)] = {"host": host, "hostkey": hostkey}
            self.cfg.guests[vmid] = Guest(vmid, host)
        hosts = "".join(f"{g['host']} {g['hostkey']}\n" for g in self.paired.values())
        for path, text in (
            (self.cfg.state_db.with_name("paired-known-hosts"), hosts),
            (self.paired_file, json.dumps(self.paired, indent=1)),
        ):
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)

    @property
    def permissions(self) -> dict[str, bool]:
        granted = {p: p in self.cfg.permissions for p in sorted(PERMISSIONS)}
        return {
            **granted,
            "node-maintenance": bool(self.cfg.nodes),
            "grow-storage": bool(self.cfg.grow_hosts),
            "node-commands": bool(self.cfg.shell_hosts),
            "create-lxc": self.cfg.create is not None,
            "pair-guests": bool(self.cfg.pair_hosts),
        }

    @property
    def create_hosts(self) -> dict[str, str]:
        """Nodes with mcp-create-ops, for LXC creation, pairing or both."""
        return {**(self.cfg.create.hosts if self.cfg.create else {}), **self.cfg.pair_hosts}

    def pair_host(self, g: dict[str, Any]) -> str:
        """Address of the node that can pair this guest: any LXC with pair-guests, else only those we created."""
        if g["type"] != "lxc":
            raise ToolError(f"{g['vmid']} is a VM; pair it with the installer (--add-guests)")
        if not self.cfg.pair_hosts and (self.cfg.create is None or g.get("pool") != CREATE_POOL):
            raise ToolError(
                f"{g['vmid']} was not created by lxc_create and the pair-guests permission is off; "
                "pair it with the installer (--add-guests)"
            )
        if g["node"] not in self.create_hosts:
            raise ToolError(f"{g['node']} is not set up for pairing; re-run the installer")
        return self.create_hosts[g["node"]]

    async def finished(self, upid: str) -> str:
        """Wait for a Proxmox task that must succeed."""
        status = (await self.pve.wait_task(upid, 1800)).get("exitstatus") or "unknown"
        if status != "OK" and not status.startswith("WARNINGS"):
            raise PVEError(f"task {upid}: {status}")
        return status

    async def create_cmd(self, node: str, *words: str) -> str:
        res = await self.ssh.create(self.create_hosts[node], *words)
        if res.exit_code != 0:
            raise RuntimeError(f"mcp-create-ops on {node}: exit code {res.exit_code}: {redact(res.output).strip()}")
        return res.output

    async def create_lxc(self, a: Action) -> str:
        p = a.params
        node, vmid = p["node"], a.vmid
        # Proxmox itself refuses a VMID in use: "force" and "restore", the only way around it, are never sent
        status = await self.finished(await self.pve.post(f"/nodes/{node}/lxc", **p["data"]))
        lines = [f"container {vmid} created on {node} ({status})"]
        try:
            self.set_paired(vmid)  # forget an earlier guest with this VMID
            if p["keyctl"]:
                lines.append((await self.create_cmd(node, "keyctl", str(vmid))).strip())
            if p["start"]:
                await self.finished(await self.pve.post(f"/nodes/{node}/lxc/{vmid}/status/start"))
                lines.append("started; use lxc_pair so the guest_* tools work inside it")
        except Exception as e:
            lines.append(f"{e}\nThe container exists: do not create it again. A person can finish the failed step")
            if p["keyctl"]:
                lines.append(f"(keyctl, as root on {node}, if guest_config does not show it: pct set {vmid} --features"
                             f" {'nesting=1,' if 'features' in p['data'] else ''}keyctl=1)")  # fmt: skip
            return "FAILED: " + "\n".join(lines)
        return "\n".join(lines)

    async def pair_lxc(self, a: Action) -> str:
        g = await self.pve.guest(a.vmid)
        self.pair_host(g)  # the permission may have been taken away since the request
        out = await self.create_cmd(g["node"], "pair", str(a.vmid), a.params["access"])
        m = re.fullmatch(r"paired (\S+) (ssh-ed25519 [A-Za-z0-9+/=]{20,200})", (out.strip().splitlines() or [""])[-1])
        if m is None:
            return f"FAILED: unexpected answer from mcp-create-ops: {redact(out)[-500:]}"
        host = str(ipaddress.ip_address(m[1]))
        # its address comes from inside the container: never let it take over another guest's
        taken = next((g.vmid for g in self.cfg.guests.values() if g.host == host and g.vmid != a.vmid), None)
        if taken is not None or host in self.create_hosts.values():
            return f"FAILED: {host} already belongs to {f'guest {taken}' if taken else 'a node'} in this server's list"
        self.set_paired(a.vmid, host, m[2])
        return f"paired {a.vmid} at {host} (access: {a.params['access']}); the guest_* tools work now"

    async def execute(self, a: Action) -> str:
        needs = KIND_PERMISSION.get(a.kind)
        if needs and not self.permissions[needs]:
            return f"FAILED: the {needs} permission was taken away after this was requested; nothing ran"
        if a.kind == "lxc_template_download":
            p = a.params
            await self.finished(
                await self.pve.post(f"/nodes/{p['node']}/aplinfo", storage=p["storage"], template=p["template"])
            )
            return f"template {p['template']} downloaded to {p['storage']} on {p['node']}"
        if a.kind == "lxc_create":
            return await self.create_lxc(a)
        if a.kind == "lxc_pair":
            return await self.pair_lxc(a)
        if a.kind == "mcp_update":
            ref = a.params["ref"]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=UPDATE_DIR, delete=False) as tmp:
                try:
                    tmp.write(ref + "\n")
                    tmp.close()
                    os.replace(tmp.name, UPDATE_DIR / "update-request")
                finally:
                    Path(tmp.name).unlink(missing_ok=True)  # noqa: ASYNC240
            return f"update to {ref} requested; the server restarts within a few minutes; check mcp_version"
        if a.kind == "node_upgrade":
            # only starts the cycle: it runs on the node, and may move this server's own LXC away
            p = a.params
            code, out = await self.node_cmd(p["node"], "start", "yes" if p["reboot"] else "no", *p["allow_stay"])
            if code != 0:
                return f"FAILED: exit code {code}: {out}"
            task = asyncio.create_task(self.watch_node(p["node"], a.id))
            self._watchers.add(task)
            task.add_done_callback(self._watchers.discard)
            return out
        if a.kind == "pool_grow":
            p = a.params
            # the node checks everything again, and refuses if the volume or its size is not what was approved
            words = ("pool-grow", p["pool"], str(p["add_gib"]), p["lv_uuid"], str(p["lv_size"]))
            code, out = await self.node_cmd(p["node"], *words, host=self.cfg.grow_hosts[p["node"]])
            if code in (124, 255):
                out += "\nIt may have run: check node_storage before anything else."
            return out if code == 0 else f"FAILED: exit code {code}: {out}"
        if a.kind == "node_ssh":
            res = await self.ssh.shell(self.cfg.shell_hosts[a.params["node"]], a.params["command"])
            text = f"exit code {res.exit_code}\n{redact(res.output)}"
            if res.exit_code in (124, 255):
                text += "\nIt may have run, or still be running: check the node before requesting it again."
            return text if res.exit_code == 0 else f"FAILED: {text}"
        if a.kind == "cluster_shutdown":
            return await self.shutdown_cluster(a)
        if a.kind == "cluster_ha_restore":
            return await self.restore_ha()
        if a.kind == "cluster_ha_rule":
            p = a.params
            data = {k: p[k] for k in ("type", "resources", "nodes", "strict")}
            if p["digest"] is not None:
                rules = await self.pve.get("/cluster/ha/rules")
                current = next((r for r in rules if r.get("rule") == p["rule"]), None)
                if not current or current.get("digest") != p["digest"]:
                    return "FAILED: rule changed after approval was requested; submit a new request"
                await self.pve.put(f"/cluster/ha/rules/{p['rule']}", **data, digest=p["digest"])
            else:
                await self.pve.post("/cluster/ha/rules", rule=p["rule"], **data)
            return "HA rule accepted; the HA manager applies it within ~10 s and may migrate running guests."
        if a.kind == "replication_create":
            await self.pve.post("/cluster/replication", type="local", **a.params)
            return f"replication job {a.params['id']} created; it first runs at its schedule (or use replication_run)"
        if a.kind == "replication_run":
            g = await self.pve.guest(a.vmid)
            await self.pve.post(f"/nodes/{g['node']}/replication/{a.params['id']}/schedule_now")
            return f"replication job {a.params['id']} scheduled to run now; check replication_status"
        if a.kind == "ha":
            return await self.execute_ha(a)
        path = await self.pve.guest_path(a.vmid)
        if a.kind == "guest_config":
            config = await self.pve.get(f"{path}/config")
            if config.get("digest") != a.params["digest"]:
                return "FAILED: guest configuration changed after approval was requested; submit a new request"
            result = await self.pve.put(f"{path}/config", **a.params["changes"], digest=a.params["digest"])
            if isinstance(result, str) and result.startswith("UPID:"):
                status = await self.pve.wait_task(result)
                return (
                    f"task {result}: OK"
                    if status.get("exitstatus") == "OK"
                    else f"FAILED: task {result}: {status.get('exitstatus')}"
                )
            return "Configuration accepted by Proxmox; some VM changes may require a restart."
        if a.kind == "disk_resize":
            result = await self.pve.put(f"{path}/resize", **a.params)
            if isinstance(result, str) and result.startswith("UPID:"):
                status = await self.pve.wait_task(result)
                return (
                    f"task {result}: OK"
                    if status.get("exitstatus") == "OK"
                    else f"FAILED: task {result}: {status.get('exitstatus')}"
                )
            return "Disk resize accepted by Proxmox; inspect the guest filesystem separately."
        if a.kind == "power":
            return await self.run_task(await self.pve.post(f"{path}/status/{a.params['action']}"))
        if a.kind == "rollback":
            return await self.run_task(await self.pve.post(f"{path}/snapshot/{a.params['snapshot']}/rollback"))
        if a.kind != "ssh":
            raise ValueError(f"unknown action kind {a.kind}")
        lines = []
        if self.snapshots(a.kind, a.vmid):
            ok, note = await self.snapshot_first(a)
            if not ok:
                return note
            lines.append(note)
        res = await self.ssh.ops(self.host(a.vmid), a.params["command"])
        lines.append(f"exit code {res.exit_code}")
        lines.append(redact(res.output))
        text = "\n".join(lines)
        return text if res.exit_code == 0 else f"FAILED: {text}"

    def token_id(self, token: str) -> str:
        """User and token name (mcp@pve!ops) of a configured token, without its secret."""
        secret = {"read": self.cfg.pve_read_token, "ops": self.cfg.pve_ops_token}[token]
        return secret.split("=", 1)[0]

    @property
    def ha_saved(self) -> Path:
        """HA states saved by cluster_shutdown, until cluster_ha_restore puts them back."""
        return self.cfg.state_db.with_name("ha-before-shutdown.json")

    def own_sid(self, vms: list[dict[str, Any]], ha_sids: set[str]) -> tuple[str | None, dict[str, Any] | None]:
        """This server's own guest (named like its hostname) and its HA id, if it runs in the cluster."""
        mine = [v for v in vms if v.get("name") == self.hostname]
        if len(mine) != 1:
            return None, None
        sid = f"{'ct' if mine[0].get('type') == 'lxc' else 'vm'}:{mine[0]['vmid']}"
        return (sid if sid in ha_sids else None), mine[0]

    async def shutdown_cluster(self, a: Action) -> str:
        """Save HA states, stop every HA resource, then shut the nodes down, this server's node last."""
        if self.ha_saved.exists():
            return f"FAILED: {self.ha_saved} exists from an earlier shutdown; run cluster_ha_restore first"
        resources = await self.pve.get("/cluster/ha/resources")
        states = {r["sid"]: r.get("state", "started") for r in resources}
        tmp = self.ha_saved.with_suffix(".tmp")
        tmp.write_text(json.dumps(states, indent=1), encoding="utf-8")
        os.replace(tmp, self.ha_saved)
        own, own_guest = self.own_sid(await self.pve.get("/cluster/resources", type="vm"), set(states))
        lines = [f"saved the state of {len(states)} HA resources to {self.ha_saved}"]
        stop = sorted(s for s, state in states.items() if s != own and state in ("started", "enabled"))
        for sid in stop:
            await self.pve.put(f"/cluster/ha/resources/{sid}", state="stopped")
        lines.append(f"requested stop: {', '.join(stop) or 'none'}")
        deadline = time.monotonic() + self.ha_stop_timeout_s
        while True:
            status = await self.pve.get("/cluster/ha/status/current")
            services = [e for e in status if e.get("type") == "service" and e.get("sid") in stop]
            running = sorted(e["sid"] for e in services if e.get("state") != "stopped")
            if not running:
                break
            if time.monotonic() > deadline:
                lines.append(f"still not stopped after {self.ha_stop_timeout_s}s: {', '.join(running)}")
                lines.append("nodes NOT shut down; fix those guests, or run cluster_ha_restore to undo")
                return "FAILED: " + "\n".join(lines)
            await asyncio.sleep(self.ha_stop_poll_s)
        lines.append("all HA resources stopped")
        if own:
            # ignored: HA leaves this server running so it can send the node shutdowns; the node's own
            # shutdown then stops it like any guest, and onboot=1 brings it back to run cluster_ha_restore
            await self.pve.put(f"/cluster/ha/resources/{own}", state="ignored")
            lines.append(f"{own} (this server) set to ignored; it stops with its node")
        nodes = sorted(a.params["nodes"], key=lambda n: own_guest is not None and n == own_guest.get("node"))
        note = f"⏻ <b>HA stopped, shutting down nodes now:</b> {h(', '.join(nodes))}"
        try:  # DNS may be one of the guests just stopped: Telegram must not block the node shutdowns
            note += "\nAfter power-on, run <code>cluster_ha_restore</code>."
            await self.tg.notify(note, self._messages.get(a.id))
        except Exception as e:
            lines.append(f"Telegram notice not sent: {e}")
        failed = []
        for node in nodes:
            try:
                await self.pve.post(f"/nodes/{node}/status", command="shutdown")
                lines.append(f"node {node}: shutdown requested")
            except Exception as e:  # keep going: a node left running is better than half the cluster
                failed.append(node)
                lines.append(f"node {node}: shutdown FAILED: {e}")
        text = "\n".join(lines)
        return f"FAILED: {text}" if failed else text

    async def restore_ha(self) -> str:
        """Put back the HA states that cluster_shutdown saved, then forget them."""
        if not self.ha_saved.exists():
            return "FAILED: no saved HA states; nothing to restore"
        saved = json.loads(self.ha_saved.read_text(encoding="utf-8"))
        current = {r["sid"]: r.get("state", "started") for r in await self.pve.get("/cluster/ha/resources")}
        lines = []
        for sid, state in sorted(saved.items()):
            if sid not in current:
                lines.append(f"{sid}: no longer an HA resource, skipped")
            elif current[sid] != state:
                await self.pve.put(f"/cluster/ha/resources/{sid}", state=state)
                lines.append(f"{sid}: {current[sid]} -> {state}")
        self.ha_saved.unlink()
        return "\n".join(lines or ["every HA resource already had its saved state"])

    def snapshots(self, kind: str, vmid: int) -> bool:
        """Whether an approved action of this kind takes a snapshot of the guest first."""
        if "snapshots" not in self.cfg.permissions:
            return False
        if kind == "ha":
            g = self.cfg.guests.get(vmid)
            return bool(vmid) and (g is None or g.snapshot_before_changes)
        return kind == "ssh" and self.cfg.guests[vmid].snapshot_before_changes

    async def snapshot_first(self, a: Action) -> tuple[bool, str]:
        path = await self.pve.guest_path(a.vmid)
        name = AUTO_SNAPSHOT_PREFIX + a.id
        upid = await self.pve.post(f"{path}/snapshot", snapname=name, description=f"before action {a.id}")
        status = await self.pve.wait_task(upid)
        if status.get("exitstatus") != "OK":
            return False, f"FAILED: snapshot {name} failed ({status.get('exitstatus')}); nothing else ran"
        return True, f"snapshot {name} taken"

    async def execute_ha(self, a: Action) -> str:
        if self.ha is None:
            return "FAILED: Home Assistant is not configured on this server"
        lines = []
        if self.snapshots(a.kind, a.vmid):
            ok, note = await self.snapshot_first(a)
            if not ok:
                return note
            lines.append(note)
        p = a.params
        try:
            result = await self.ha.call(p["domain"], p["service"], p["data"])
        except HAError as e:
            if p.get("reconnects"):  # Core or the OS restarts as part of the action and drops the connection
                lines.append(f"connection closed while it ran ({e}); this is expected, check ha_status in a minute")
                return "\n".join(lines)
            return "FAILED: " + "\n".join([*lines, str(e)])
        lines.append(f"{p['domain']}.{p['service']}: OK")
        if result:
            lines.append(redact(json.dumps(result, default=str))[:1500])
        return "\n".join(lines)

    async def prune_snapshots(self) -> None:
        """Hourly: delete this server's own automatic snapshots older than the retention period."""
        while "snapshots" in self.cfg.permissions:
            cutoff = time.time() - self.cfg.snapshot_retention_days * 86400
            for vmid in {*self.cfg.guests, *([self.cfg.ha_vmid] if self.cfg.ha_vmid else [])}:
                try:
                    path = await self.pve.guest_path(vmid)
                    for s in await self.pve.get(f"{path}/snapshot"):
                        name = s.get("name", "")
                        if name.startswith(AUTO_SNAPSHOT_PREFIX) and s.get("snaptime", cutoff) < cutoff:
                            await self.run_task(await self.pve.delete(f"{path}/snapshot/{name}"))
                            self.audit.write(tool="prune_snapshots", vmid=vmid, snapshot=name, outcome="deleted")
                except Exception as e:
                    log.warning("snapshot pruning for %s failed: %s", vmid, e)
            await asyncio.sleep(3600)


def build(ops: Ops) -> MCPServer:
    mcp = MCPServer("mcp-proxmox-secure", instructions=INSTRUCTIONS)
    pve = ops.pve

    def dump(data: Any) -> str:
        return redact(json.dumps(data, indent=1, default=str))

    async def api(ctx: Context, tool: str, coro: Any) -> Any:
        try:
            data = await coro
        except PVEError as e:
            raise ToolError(str(e)) from e
        ops.audit.write(client=ops.client(ctx), tool=tool, level=0)
        return data

    # ---- level 0: cluster (Proxmox API, read token) ----

    @mcp.tool(annotations=READ)
    async def mcp_version() -> str:
        """This server's version, the last self-update result, and which permissions the user granted it."""
        result = UPDATE_DIR / "update-result"
        return json.dumps(
            {
                "version": __version__,
                "updater_installed": UPDATER.exists(),  # noqa: ASYNC240
                "update_result": result.read_text(encoding="utf-8") if result.exists() else None,
                "permissions": ops.permissions,
            }
        )

    @mcp.tool(annotations=IMPACT)
    async def mcp_update(
        ctx: Context,
        ref: Annotated[str, Field(pattern=r"^(v[0-9]+\.[0-9]+\.[0-9]+|main)$")],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request an approved update of this MCP server to a release tag or main."""
        if not re.fullmatch(r"(?:v[0-9]+\.[0-9]+\.[0-9]+|main)", ref):
            raise ToolError("invalid update ref")
        if not UPDATER.exists():  # noqa: ASYNC240
            raise ToolError("the self-updater is not installed on this server")
        return await ops.request(
            ctx,
            "mcp_update",
            0,
            "mcp_update",
            {"ref": ref},
            reason,
            "update this MCP server",
            target="this MCP server (mcp-proxmox-secure)",
            code=f"{__version__} -> {ref}",
            explanation=explanation,
            fixed="Downloads that release from GitHub, reinstalls and restarts this MCP server; "
            "in-flight requests are cut. Does not change Proxmox roles; re-run pve/install.sh for that.",
        )

    @mcp.tool(annotations=READ)
    async def cluster_status(ctx: Context) -> str:
        """Cluster membership, quorum (nodes and QDevice votes) and the HA manager's view of every resource."""
        status = await api(ctx, "cluster_status", pve.get("/cluster/status"))
        ha = await api(ctx, "cluster_status", pve.get("/cluster/ha/status/current"))
        return dump({"cluster": status, "ha": ha})

    @mcp.tool(annotations=READ)
    async def list_guests(ctx: Context) -> str:
        """All VMs and LXC containers with node, status, CPU, memory, uptime and HA state."""
        keys = ("vmid", "name", "type", "node", "status", "hastate", "cpu", "maxcpu", "mem", "maxmem", "uptime", "tags")
        rows = await api(ctx, "list_guests", pve.get("/cluster/resources", type="vm"))
        return dump([{k: r.get(k) for k in keys if k in r} for r in sorted(rows, key=lambda r: r["vmid"])])

    @mcp.tool(annotations=READ)
    async def replication_status(ctx: Context) -> str:
        """Storage replication jobs on every node: last sync, duration, fail count and last error."""
        out = {}
        for n in await api(ctx, "replication_status", pve.get("/nodes")):
            out[n["node"]] = await api(ctx, "replication_status", pve.get(f"/nodes/{n['node']}/replication"))
        return dump(out)

    @mcp.tool(annotations=READ)
    async def cluster_ha_rules(ctx: Context) -> str:
        """List Proxmox HA rules."""
        return dump(await api(ctx, "cluster_ha_rules", pve.get("/cluster/ha/rules")))

    @mcp.tool(annotations=READ)
    async def storage_content(ctx: Context, node: Node, storage: Storage, vmid: Vmid | None = None) -> str:
        """Volumes on one storage of one node (disks, subvolumes, backups, ISOs), optionally only one VMID's.

        Use it to find leftover volumes, e.g. an old replicated disk on the target node.
        """
        params = {"vmid": vmid} if vmid is not None else {}
        # Proxmox hides guest disks here unless the token also has VM.Config.Disk on the guest, which only
        # the ops token holds; this stays a fixed GET.
        content = pve.get(f"/nodes/{node}/storage/{storage}/content", ops=True, **params)
        rows = await api(ctx, "storage_content", content)
        keys = ("volid", "vmid", "content", "format", "size", "used", "ctime")
        return dump([{k: r.get(k) for k in keys if k in r} for r in sorted(rows, key=lambda r: r.get("volid", ""))])

    @mcp.tool(annotations=READ)
    async def node_storage(ctx: Context, node: Node) -> str:
        """Storage of one node: usage per Proxmox storage, LVM volume groups with their unassigned space and disks,
        LVM thin pools, and ZFS pools with size, health, errors and devices. Sizes are in bytes.

        Proxmox does not list plain LVM logical volumes; a ZFS pool on one shows it as its device.
        """

        async def part(path: str) -> Any:
            try:
                return await pve.get(f"/nodes/{node}/disks/{path}")
            except (PVEError, httpx.HTTPError) as e:  # one broken or slow disk layer must not hide the others
                return [{"error": f"{type(e).__name__}: {e}"}]

        storages = await api(ctx, "node_storage", pve.get(f"/nodes/{node}/storage"))
        vgs, thin, pools = await asyncio.gather(part("lvm"), part("lvmthin"), part("zfs"))
        details = await asyncio.gather(*(part(f"zfs/{quote(p['name'], safe='')}") for p in pools if "name" in p))
        keys = ("storage", "type", "content", "active", "enabled", "shared", "total", "used", "avail")
        return dump(
            {
                "storages": [{k: s[k] for k in keys if k in s} for s in storages],
                "lvm_volume_groups": vgs.get("children", []) if isinstance(vgs, dict) else vgs,
                "lvm_thin_pools": thin,
                "zfs_pools": pools,
                "zfs_details": details,
            }
        )

    @mcp.tool(annotations=READ)
    async def recent_tasks(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=200)] = 30,
        errors_only: bool = False,
        vmid: Vmid | None = None,
    ) -> str:
        """Recent cluster tasks (migrations, backups, starts, HA actions...), newest first. Use task_log for details."""
        tasks = await api(ctx, "recent_tasks", pve.get("/cluster/tasks"))
        if errors_only:
            tasks = [t for t in tasks if t.get("status") not in (None, "OK")]
        if vmid is not None:
            tasks = [t for t in tasks if str(t.get("id")) == str(vmid)]
        return dump(tasks[:limit])

    @mcp.tool(annotations=READ)
    async def task_log(ctx: Context, upid: Annotated[str, Field(pattern=r"^UPID:[A-Za-z0-9_.:@!-]+$")],
                       lines: Lines = 200) -> str:  # fmt: skip
        """Log lines of one task, by its UPID (from recent_tasks)."""
        node = upid.split(":")[1]
        rows = await api(ctx, "task_log", pve.get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/log", limit=lines))
        return redact("\n".join(r.get("t", "") for r in rows))

    @mcp.tool(annotations=READ)
    async def node_journal(ctx: Context, node: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,63}$")],
                           lines: Lines = 200) -> str:  # fmt: skip
        """The newest journal lines of a Proxmox node (host system log)."""
        rows = await api(ctx, "node_journal", pve.get(f"/nodes/{node}/journal", lastentries=lines))
        return redact("\n".join(rows))

    @mcp.tool(annotations=READ)
    async def node_updates(ctx: Context, node: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,63}$")]) -> str:
        """Packages with pending updates on a Proxmox node, as of its last daily package list refresh."""
        rows = await api(ctx, "node_updates", pve.get(f"/nodes/{node}/apt/update"))
        keys = ("Package", "OldVersion", "Version", "Priority", "Origin")
        return dump([{k: r.get(k) for k in keys} for r in rows])

    @mcp.tool(annotations=READ)
    async def guest_snapshots(ctx: Context, vmid: Vmid) -> str:
        """Snapshots of a guest, including the automatic ones taken before approved actions."""
        path = await api(ctx, "guest_snapshots", pve.guest_path(vmid))
        return dump(await api(ctx, "guest_snapshots", pve.get(f"{path}/snapshot")))

    @mcp.tool(annotations=READ)
    async def guest_config(ctx: Context, vmid: Vmid) -> str:
        """Proxmox configuration of a guest (onboot, hostname, CPU, memory, disks, network...), secrets masked."""
        path = await api(ctx, "guest_config", pve.guest_path(vmid))
        return dump(await api(ctx, "guest_config", pve.get(f"{path}/config")))

    @mcp.tool(annotations=READ)
    async def mcp_permissions(
        ctx: Context,
        token: Literal["read", "ops"],
        path: Annotated[str | None, Field(pattern=r"^/[A-Za-z0-9_./!@-]{0,200}$")] = None,
    ) -> str:
        """Effective Proxmox privileges of this server's read or ops token, on one path or on every path with an ACL."""
        params = {"userid": ops.token_id(token), **({"path": path} if path else {})}
        return dump(await api(ctx, "mcp_permissions", pve.get("/access/permissions", **params)))

    # ---- level 0: inside guests (SSH, read dispatcher) ----

    @mcp.tool(annotations=READ)
    async def guest_services(ctx: Context, vmid: Vmid, unit: str | None = None) -> str:
        """Inside a guest: all systemd services, or the status of one unit (e.g. 'n8n.service')."""
        if unit is None:
            return await ops.read(ctx, "guest_services", vmid, "units")
        return await ops.read(ctx, "guest_services", vmid, "status", unit)

    @mcp.tool(annotations=READ)
    async def guest_journal(
        ctx: Context,
        vmid: Vmid,
        unit: str | None = None,
        lines: Lines = 200,
        priority: Literal["emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"] | None = None,
    ) -> str:
        """Inside a guest: newest journal lines, optionally for one unit and at or above a priority."""
        return await ops.read(ctx, "guest_journal", vmid, "journal", unit or "-", str(lines), priority or "-")

    @mcp.tool(annotations=READ)
    async def guest_docker(ctx: Context, vmid: Vmid, container: str | None = None, lines: Lines = 200) -> str:
        """Inside a guest: list Docker containers, or the newest log lines of one container."""
        if container is None:
            return await ops.read(ctx, "guest_docker", vmid, "docker-ps")
        return await ops.read(ctx, "guest_docker", vmid, "docker-logs", container, str(lines))

    @mcp.tool(annotations=READ)
    async def guest_resources(ctx: Context, vmid: Vmid) -> str:
        """Inside a guest: uptime and load, memory, disk usage, listening ports and the top processes by CPU."""
        parts = [await ops.read(ctx, "guest_resources", vmid, verb) for verb in ("resources", "ports", "processes")]
        return "\n\n".join(parts)

    @mcp.tool(annotations=READ)
    async def guest_updates(ctx: Context, vmid: Vmid) -> str:
        """Inside a guest: packages with pending updates (apt), as of the guest's last package list refresh."""
        return await ops.read(ctx, "guest_updates", vmid, "updates")

    @mcp.tool(annotations=READ)
    async def guest_log(ctx: Context, vmid: Vmid, path: str, lines: Lines = 200) -> str:
        """Inside a guest: the newest lines of a log file listed in the guest's /etc/mcp-guest/logs.allow."""
        return await ops.read(ctx, "guest_log", vmid, "log", path, str(lines))

    # ---- level 1: low impact, no approval ----

    @mcp.tool(annotations=LOW)
    async def guest_start(ctx: Context, vmid: Vmid) -> str:
        """Start a stopped guest. Runs immediately."""
        path = await api(ctx, "guest_start", pve.guest_path(vmid))
        try:
            result = await ops.run_task(await pve.post(f"{path}/status/start"))
        except PVEError as e:
            raise ToolError(str(e)) from e
        ops.audit.write(client=ops.client(ctx), tool="guest_start", level=1, vmid=vmid, result=result)
        return result

    @mcp.tool(annotations=LOW)
    async def guest_snapshot(ctx: Context, vmid: Vmid,
                             description: Annotated[str, Field(max_length=200)] = "") -> str:  # fmt: skip
        """Take a snapshot of a guest now (kept until someone deletes it). Runs immediately."""
        path = await api(ctx, "guest_snapshot", pve.guest_path(vmid))
        name = time.strftime("mcp-%Y%m%d-%H%M%S")
        try:
            result = await ops.run_task(await pve.post(f"{path}/snapshot", snapname=name, description=description))
        except PVEError as e:
            raise ToolError(str(e)) from e
        ops.audit.write(client=ops.client(ctx), tool="guest_snapshot", level=1, vmid=vmid, snapshot=name)
        return f"snapshot {name}: {result}"

    # ---- level 2: queued until a person approves in Telegram ----

    def ssh_action(ctx: Context, tool: str, vmid: int, command: str, reason: str, what: str, explanation: str,
                   fixed: str | None = None) -> Any:  # fmt: skip
        ops.host(vmid)  # fail now, not after approval, if the guest has no SSH host
        return ops.request(ctx, tool, vmid, "ssh", {"command": command}, reason, what, code=command,
                           explanation=explanation, fixed=fixed)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def guest_restart_service(
        ctx: Context, vmid: Vmid, unit: str, explanation: Explanation, reason: Reason
    ) -> str:
        """Request a restart of one systemd unit inside a guest. Needs human approval; returns an action id."""
        if not UNIT.match(unit):
            raise ToolError("invalid unit name")
        command = f"systemctl restart {shlex.quote(unit)} && systemctl status --no-pager --lines=5 {shlex.quote(unit)}"
        return await ssh_action(
            ctx,
            "guest_restart_service",
            vmid,
            command,
            reason,
            f"restart service {unit}",
            explanation,
            fixed="Stops and starts the service (a short outage), then shows its status and last lines.",
        )

    @mcp.tool(annotations=IMPACT)
    async def guest_restart_container(
        ctx: Context, vmid: Vmid, container: str, explanation: Explanation, reason: Reason
    ) -> str:
        """Request a restart of one Docker container inside a guest. Needs human approval; returns an action id."""
        if not CONTAINER.match(container):
            raise ToolError("invalid container name")
        command = f"docker restart {shlex.quote(container)}"
        return await ssh_action(
            ctx,
            "guest_restart_container",
            vmid,
            command,
            reason,
            f"restart Docker container {container}",
            explanation,
            fixed="Stops and starts the container (a short outage). Its image, volumes and settings stay the same.",
        )

    @mcp.tool(annotations=IMPACT)
    async def guest_upgrade_packages(ctx: Context, vmid: Vmid, explanation: Explanation, reason: Reason) -> str:
        """Request apt update + full-upgrade inside a guest (keeps existing config files). Needs human approval."""
        command = (
            "export DEBIAN_FRONTEND=noninteractive && apt-get update -q && "
            "apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade && "
            "if [ -f /var/run/reboot-required ]; then echo 'REBOOT REQUIRED'; fi"
        )
        return await ssh_action(
            ctx,
            "guest_upgrade_packages",
            vmid,
            command,
            reason,
            "upgrade packages (apt full-upgrade)",
            explanation,
            fixed="Refreshes the package lists and installs every available update, which may add or remove packages."
            " Config files you changed are kept. Services restart as packages require; it says if a reboot is needed.",
        )

    @mcp.tool(annotations=IMPACT)
    async def guest_run_command(
        ctx: Context,
        vmid: Vmid,
        command: Annotated[str, Field(min_length=1, max_length=2000)],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request one shell command, run as root inside a guest. The approver sees the exact text.

        Use for anything the fixed tools do not cover, including reading a configuration file
        the user asked about. Needs human approval; returns an action id.
        """
        return await ssh_action(ctx, "guest_run_command", vmid, command, reason, "run a command as root",
                                explanation)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def guest_configure(
        ctx: Context, vmid: Vmid, changes: dict[str, str], explanation: Explanation, reason: Reason
    ) -> str:
        """Request Proxmox guest configuration changes. Each key and value is shown in Telegram."""
        if not changes or len(changes) > 20:
            raise ToolError("provide between 1 and 20 configuration parameters")
        if any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", k)
            or k in {"digest", "skiplock"}
            or any(ord(c) < 32 for c in v)
            for k, v in changes.items()
        ):
            raise ToolError("invalid configuration parameter or control character")
        rendered = json.dumps(changes, ensure_ascii=True, sort_keys=True)
        if len(rendered) > 1800:
            raise ToolError("configuration request is too long for Telegram approval")
        try:
            path = await pve.guest_path(vmid)
            config = await pve.get(f"{path}/config")
            digest = config["digest"]
        except (PVEError, KeyError) as e:
            raise ToolError(f"cannot read the current guest configuration: {e}") from e
        return await ops.request(
            ctx,
            "guest_configure",
            vmid,
            "guest_config",
            {"changes": changes, "digest": digest},
            reason,
            "change the guest configuration",
            code=json.dumps(changes, indent=1, ensure_ascii=False, sort_keys=True),
            explanation=explanation,
        )

    @mcp.tool(annotations=IMPACT)
    async def guest_resize_disk(
        ctx: Context, vmid: Vmid, disk: str, size: str, explanation: Explanation, reason: Reason
    ) -> str:
        """Request a guest disk size change through Proxmox; the guest filesystem may need a separate resize."""
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", disk):
            raise ToolError("invalid disk name")
        if not re.fullmatch(r"\+?[1-9][0-9]*(?:[KMGTP])?", size):
            raise ToolError("invalid size; use for example +10G or 20G")
        return await ops.request(
            ctx,
            "guest_resize_disk",
            vmid,
            "disk_resize",
            {"disk": disk, "size": size},
            reason,
            f"resize disk {disk} to {size}",
            explanation=explanation,
        )

    @mcp.tool(annotations=IMPACT)
    async def cluster_ha_rule_set(
        ctx: Context,
        rule: str,
        resources: list[str],
        nodes: list[str],
        explanation: Explanation,
        reason: Reason,
        strict: bool = False,
    ) -> str:
        """Request a node-affinity rule change; needs human approval.

        HA may migrate running guests within ~10 s. A running VM moved by HA is live-migrated;
        if it must not live-migrate, shut it down first with guest_power and start it after with guest_start.
        """
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,63}", rule):
            raise ToolError("invalid rule name")
        if not 1 <= len(resources) <= 50 or any(not re.fullmatch(r"(?:vm|ct):[0-9]{3,9}", r) for r in resources):
            raise ToolError("provide 1 to 50 valid HA resource IDs")
        if not 1 <= len(nodes) <= 10 or any(
            not re.fullmatch(r"[A-Za-z0-9-]{1,63}(?::[0-9]{1,4})?", n) or (":" in n and int(n.split(":")[1]) > 1000)
            for n in nodes
        ):
            raise ToolError("provide 1 to 10 valid nodes with optional priority 0 to 1000")
        try:
            cluster = await pve.get("/cluster/status")
            ha_resources = await pve.get("/cluster/ha/resources")
            rules = await pve.get("/cluster/ha/rules")
        except PVEError as e:
            raise ToolError(str(e)) from e
        members = {n.get("name") for n in cluster if n.get("type") == "node"}
        for node in nodes:
            if node.split(":")[0] not in members:
                raise ToolError(f"{node} is not a node of this cluster")
        for sid in resources:
            if sid not in {r.get("sid") for r in ha_resources}:
                raise ToolError(f"{sid} is not an HA resource")
        current = next((r for r in rules if r.get("rule") == rule), None)
        if current and current.get("type") != "node-affinity":
            raise ToolError(f"rule {rule} is not a node-affinity rule")
        for other in rules:
            if other.get("type") == "node-affinity" and other.get("rule") != rule:
                for sid in resources:
                    if sid in other.get("resources", "").split(","):
                        raise ToolError(f"{sid} belongs to rule {other['rule']}; remove it from that rule first")
        if current and not current.get("digest"):
            raise ToolError("cannot update rule without its digest")
        params = {
            "rule": rule,
            "type": "node-affinity",
            "resources": ",".join(resources),
            "nodes": ",".join(nodes),
            "strict": int(strict),
            "digest": current["digest"] if current else None,
        }
        before = {k: current.get(k) for k in ("resources", "nodes", "strict")} if current else "new rule"
        after = {k: params[k] for k in ("resources", "nodes", "strict")}
        code = json.dumps({"before": before, "after": after}, indent=1)
        return await ops.request(ctx, "cluster_ha_rule_set", 0, "cluster_ha_rule", params, reason,
                                 f"set HA rule {rule}", target=f"HA rule {rule}", code=code,
                                 explanation=explanation)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def cluster_shutdown(ctx: Context, explanation: Explanation, reason: Reason) -> str:
        """Request a planned power-off of the whole cluster (e.g. to work on its power). Needs human approval.

        After approval: saves every HA resource's state, sets them to stopped and waits until they are
        (nothing migrates), then asks every online node to shut down, this server's own node last.
        Running guests outside HA stop with their node. Nodes must be powered on by hand; once the
        cluster is quorate again, call cluster_ha_restore to start the HA resources again.
        """
        if ops.ha_saved.exists():
            raise ToolError("HA states from an earlier cluster_shutdown are still saved; run cluster_ha_restore first")
        try:
            cluster = await pve.get("/cluster/status")
            resources = await pve.get("/cluster/ha/resources")
            vms = await pve.get("/cluster/resources", type="vm")
        except PVEError as e:
            raise ToolError(str(e)) from e
        nodes = sorted(n["name"] for n in cluster if n.get("type") == "node" and n.get("online"))
        offline = sorted(n["name"] for n in cluster if n.get("type") == "node" and not n.get("online"))
        states = {r["sid"]: r.get("state", "started") for r in resources}
        own, own_guest = ops.own_sid(vms, set(states))
        if own_guest is not None:
            try:
                config = await pve.get(f"/nodes/{own_guest['node']}/{own_guest['type']}/{own_guest['vmid']}/config")
            except PVEError as e:
                raise ToolError(str(e)) from e
            if not config.get("onboot"):
                raise ToolError(f"this server's guest {own_guest['vmid']} lacks onboot=1, so it would not come back"
                                " to run cluster_ha_restore; set it first (guest_configure onboot=1)")  # fmt: skip
            me = f"{own_guest['vmid']} on {own_guest['node']}" + (f" (HA {own}: set to ignored)" if own else "")
        else:
            me = f"NOT FOUND (no single guest named {ops.hostname}): if it runs in this cluster it may stop early"
        for node in nodes:  # the read token (Sys.Audit on /) may read the ops token's permissions
            try:
                perms = await pve.get("/access/permissions", path=f"/nodes/{node}", userid=ops.token_id("ops"))
            except PVEError as e:
                raise ToolError(str(e)) from e
            if not perms.get(f"/nodes/{node}", {}).get("Sys.PowerMgmt"):
                raise ToolError(f"the ops token lacks Sys.PowerMgmt on /nodes/{node}; re-run the installer")
        stop = sorted(s for s, state in states.items() if s != own and state in ("started", "enabled"))
        ha_ids = {s.split(":")[1] for s in states}
        others = sorted(f"{v['vmid']} {v.get('name', '')}".strip() for v in vms
                        if v.get("status") == "running" and str(v["vmid"]) not in ha_ids)  # fmt: skip
        what = "\n".join([
            "power off the whole cluster",
            f"1. HA resources set to stopped, waiting for all (up to {ops.ha_stop_timeout_s // 60} min):"
            f" {', '.join(stop) or 'none'}",
            f"2. Nodes shut down: {', '.join(nodes)}" + (f" (offline: {', '.join(offline)})" if offline else ""),
            f"Running guests outside HA (stopped with their node, back if onboot): {', '.join(others) or 'none'}",
            f"This MCP server: {me}",
        ])  # fmt: skip
        return await ops.request(ctx, "cluster_shutdown", 0, "cluster_shutdown", {"nodes": nodes}, reason, what,
                                 target=f"cluster ({len(nodes)} nodes)", explanation=explanation,
                                 fixed="Stops every HA guest without migrating any, then shuts down every node."
                                 " Someone must power the nodes on again and run cluster_ha_restore;"
                                 " until then HA guests stay stopped.")  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def cluster_ha_restore(ctx: Context, explanation: Explanation, reason: Reason) -> str:
        """After cluster_shutdown and power-on: request putting back the saved HA states. Needs human approval.

        Each resource starts where its node-affinity rules place it; stopped guests do not live-migrate.
        """
        if not ops.ha_saved.exists():
            raise ToolError("no HA states saved by cluster_shutdown; nothing to restore")
        try:
            cluster = await pve.get("/cluster/status")
            resources = await pve.get("/cluster/ha/resources")
        except PVEError as e:
            raise ToolError(str(e)) from e
        if not any(c.get("type") == "cluster" and c.get("quorate") for c in cluster):
            raise ToolError("the cluster is not quorate yet; wait until enough nodes are online")
        offline = sorted(n["name"] for n in cluster if n.get("type") == "node" and not n.get("online"))
        saved = json.loads(ops.ha_saved.read_text(encoding="utf-8"))
        current = {r["sid"]: r.get("state", "started") for r in resources}
        changes = {s: f"{current.get(s, 'missing')} -> {v}" for s, v in sorted(saved.items()) if current.get(s) != v}
        what = "restore the HA states saved before the cluster shutdown"
        if offline:
            what += f"\nNodes still offline: {', '.join(offline)} (their guests start elsewhere or wait)"
        return await ops.request(ctx, "cluster_ha_restore", 0, "cluster_ha_restore", {}, reason, what,
                                 target="cluster HA resources", code=json.dumps(changes, indent=1) if changes else
                                 "no changes", explanation=explanation)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def replication_create(
        ctx: Context,
        vmid: Vmid,
        target: Node,
        explanation: Explanation,
        reason: Reason,
        schedule: Annotated[str, Field(pattern=r"^[A-Za-z0-9*/,:. -]{1,64}$")] = "*/15",
        rate: Annotated[float | None, Field(gt=0, le=10000, description="Limit in MB/s.")] = None,
    ) -> str:
        """Request a new storage replication job for a guest to another node (local ZFS). Needs human approval.

        The first run copies the whole disk. If the target still holds a volume of this VMID from an
        earlier guest or job (see storage_content), the job fails with "No common base snapshot":
        that volume has to be removed on the node by a person first.
        """
        try:
            g = await pve.guest(vmid)
            jobs = await pve.get("/cluster/replication")
            nodes = await pve.get("/cluster/status")
        except PVEError as e:
            raise ToolError(str(e)) from e
        if target not in {n.get("name") for n in nodes if n.get("type") == "node"}:
            raise ToolError(f"{target} is not a node of this cluster")
        if target == g["node"]:
            raise ToolError(f"guest {vmid} already runs on {target}")
        mine = [j for j in jobs if str(j.get("guest")) == str(vmid)]
        if any(j.get("target") == target for j in mine):
            raise ToolError(f"guest {vmid} already has a replication job to {target}")
        used = {str(j.get("id")) for j in mine}
        job_id = next(f"{vmid}-{n}" for n in range(1000) if f"{vmid}-{n}" not in used)
        params: dict[str, Any] = {"id": job_id, "target": target, "schedule": schedule}
        if rate is not None:
            params["rate"] = rate
        what = f"create replication job {job_id}: {g['node']} → {target}, schedule {schedule}" + (
            f", max {rate} MB/s" if rate is not None else ""
        )
        return await ops.request(
            ctx, "replication_create", vmid, "replication_create", params, reason, what, explanation=explanation
        )

    @mcp.tool(annotations=IMPACT)
    async def replication_run(ctx: Context, job_id: JobId, explanation: Explanation, reason: Reason) -> str:
        """Request an immediate run of an existing replication job (see replication_status). Needs human approval."""
        try:
            jobs = await pve.get("/cluster/replication")
        except PVEError as e:
            raise ToolError(str(e)) from e
        job = next((j for j in jobs if j.get("id") == job_id), None)
        if job is None:
            raise ToolError(f"no replication job {job_id}")
        vmid = int(job["guest"])
        what = f"run replication job {job_id} now (to {job.get('target')})"
        return await ops.request(
            ctx, "replication_run", vmid, "replication_run", {"id": job_id}, reason, what, explanation=explanation
        )

    @mcp.tool(annotations=IMPACT)
    async def guest_power(
        ctx: Context, vmid: Vmid, action: Literal["shutdown", "reboot"], explanation: Explanation, reason: Reason
    ) -> str:
        """Request a clean shutdown or reboot of a guest through Proxmox. Needs human approval."""
        return await ops.request(ctx, "guest_power", vmid, "power", {"action": action}, reason, f"{action} the guest",
                                 explanation=explanation)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def guest_rollback(ctx: Context, vmid: Vmid, snapshot: str, explanation: Explanation, reason: Reason) -> str:
        """Request a rollback of a guest to one of its snapshots (see guest_snapshots). Needs human approval."""
        if not SNAPSHOT.match(snapshot):
            raise ToolError("invalid snapshot name")
        what = f"roll back to snapshot {snapshot} (later changes are lost)"
        return await ops.request(
            ctx, "guest_rollback", vmid, "rollback", {"snapshot": snapshot}, reason, what, explanation=explanation
        )

    # ---- Proxmox nodes: mcp-node-ops over the node key ----

    @mcp.tool(annotations=READ)
    async def node_maintenance_status(ctx: Context, node: Node) -> str:
        """State and log of the last maintenance cycle (node_upgrade) on a node, and whether it needs a reboot."""
        code, out = await ops.node_cmd(node, "status")
        ops.audit.write(client=ops.client(ctx), tool="node_maintenance_status", level=0, node=node, exit=code)
        if code != 0:
            raise ToolError(f"node {node}: exit code {code}: {out.strip()}")
        return out

    @mcp.tool(annotations=IMPACT)
    async def node_upgrade(
        ctx: Context,
        node: Node,
        explanation: Explanation,
        reason: Reason,
        reboot: Annotated[bool, Field(description="Reboot if a newer kernel gets installed.")] = True,
        allow_stay: Annotated[
            list[str] | None, Field(max_length=20, description="HA services that cannot leave this node, e.g. ct:100.")
        ] = None,
    ) -> str:
        """Request a full upgrade of one Proxmox node. Needs human approval; returns an action id.

        The node goes into HA maintenance mode, its HA services migrate away (those in allow_stay
        may stay; others must leave within 20 minutes or the cycle stops), then apt dist-upgrade,
        then a reboot if a newer kernel was installed, then maintenance mode off and services come
        back. Refused while another node is in maintenance or the cluster is not healthy. Follow it
        with node_maintenance_status; upgrade one node at a time.
        """
        host = ops.node_host(node)
        allow_stay = allow_stay or []
        if any(not HA_SID.match(s) for s in allow_stay):
            raise ToolError("allow_stay takes HA service ids like ct:100 or vm:101")
        try:
            ha = await pve.get("/cluster/ha/status/current")
            vms = await pve.get("/cluster/resources", type="vm")
            nodes = await pve.get("/cluster/resources", type="node")
            updates = await pve.get(f"/nodes/{node}/apt/update")
        except PVEError as e:
            raise ToolError(str(e)) from e
        ha_here = sorted(h["sid"] for h in ha if h.get("type") == "service" and h.get("node") == node)
        ha_ids = {h.get("sid", "").split(":")[-1] for h in ha if h.get("type") == "service"}
        here = [v for v in vms if v.get("node") == node and v.get("status") == "running"]
        stop = sorted(f"{v['vmid']} {v.get('name', '')}".strip() for v in here if str(v["vmid"]) not in ha_ids)
        pkgs = [u.get("Package", "?") for u in updates]
        # Memory: what the leaving HA guests may use (their configured maximum) against what the other
        # online nodes have free now. Node "used" includes the ZFS ARC, which shrinks under pressure.
        leaving = {s.split(":")[-1] for s in ha_here if s not in allow_stay}
        need = sum(v.get("maxmem", 0) for v in here if str(v["vmid"]) in leaving)
        free = sum(n.get("maxmem", 0) - n.get("mem", 0) for n in nodes
                   if n.get("node") != node and n.get("status") == "online")  # fmt: skip
        gib = 1024**3
        memory = f"Memory: leaving HA guests up to {need / gib:.1f} GiB, free on other nodes {free / gib:.1f} GiB"
        if need > free:
            memory = "WARNING, MAY NOT FIT. " + memory + " (ZFS ARC counts as used and can shrink)"
        what = "\n".join([
            f"upgrade node {node} ({host}): maintenance mode, apt dist-upgrade, "
            + ("reboot if a newer kernel is installed" if reboot else "no reboot"),
            f"Pending updates ({len(pkgs)}): {', '.join(pkgs[:20])}{' ...' if len(pkgs) > 20 else ''}",
            f"HA services that migrate away: {', '.join(s for s in ha_here if s not in allow_stay) or 'none'}",
            f"HA services that stay (stopped during a reboot): {', '.join(allow_stay) or 'none'}",
            f"Running non-HA guests (stopped during a reboot, started again if onboot): {', '.join(stop) or 'none'}",
            memory,
        ])  # fmt: skip
        params = {"node": node, "reboot": reboot, "allow_stay": allow_stay}
        return await ops.request(ctx, "node_upgrade", 0, "node_upgrade", params, reason, what, target=f"node {node}",
                                 explanation=explanation)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def node_zfs_grow(
        ctx: Context,
        node: Node,
        pool: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$", description="ZFS pool name.")],
        add_gib: Annotated[int, Field(ge=1, le=999_999, description="GiB to add to the current size.")],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request more space for a ZFS pool that sits on an LVM volume, from its volume group's unassigned space.

        Needs human approval. NOT reversible: a pool cannot shrink. Only for a healthy (ONLINE) pool whose
        single device is a linear LVM volume; a reserve (5% of the volume group, at least 1 GiB) always
        stays unassigned. See node_storage first.
        """
        host = ops.cfg.grow_hosts.get(node)
        if host is None:
            raise ToolError(f"node {node} is not set up for growing storage; re-run the installer")
        code, out = await ops.node_cmd(node, "pool-status", pool, host=host)
        if code != 0:
            raise ToolError(f"node {node}: {out.strip()}")
        try:
            s = json.loads(out.strip().splitlines()[-1])  # LVM may print warnings before it
            volume, lv_uuid = f"{s['vg']}/{s['lv']}", str(s["lv_uuid"])
            pool_size, pool_free, lv_size = int(s["pool_size"]), int(s["pool_free"]), int(s["lv_size"])
            vg_free, reserve = int(s["vg_free"]), int(s["reserve"])
        except (ValueError, LookupError, TypeError, AttributeError) as e:
            raise ToolError(f"unexpected answer from mcp-node-ops on {node}") from e
        add = add_gib * 1024**3
        if vg_free - add < reserve:
            most = max(0, (vg_free - reserve) // 1024**3)
            raise ToolError(
                f"{s['vg']} has {gib(vg_free)} unassigned and {gib(reserve)} must remain: at most {most} GiB"
            )
        what = "\n".join([
            f"grow ZFS pool {pool} by {add_gib} GiB",
            f"LVM volume {volume}: {gib(lv_size)} → {gib(lv_size + add)}",
            f"Pool: {gib(pool_size)} ({gib(pool_free)} free) → up to {gib(lv_size + add)}, the whole volume",
            f"Volume group {s['vg']}: {gib(vg_free)} unassigned → {gib(vg_free - add)}",
        ])  # fmt: skip
        fixed = "⚠️ NOT REVERSIBLE: a ZFS pool cannot shrink, so this space does not go back to the volume group."
        fixed += " Runs lvextend and zpool online -e on the node; the pool stays online and no data moves."
        params = {"node": node, "pool": pool, "add_gib": add_gib, "lv_uuid": lv_uuid, "lv_size": lv_size}
        return await ops.request(ctx, "node_zfs_grow", 0, "pool_grow", params, reason, what, target=f"node {node}",
                                 explanation=explanation, fixed=fixed)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def node_run_command(
        ctx: Context,
        node: Node,
        command: Annotated[str, Field(min_length=1, max_length=2000)],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request one shell command, run as root on a Proxmox node (the hypervisor). The approver sees the exact text.

        Needs human approval, also for commands that only read. There is NO snapshot of a node: say in
        explanation how to undo what it changes. Prefer any other tool that fits, and guest_run_command for
        anything inside a guest. No terminal: use non-interactive options. Stops waiting after 30 minutes.
        """
        host = ops.cfg.shell_hosts.get(node)
        if host is None:
            raise ToolError(f"node {node} is not set up for commands; re-run the installer")
        # invisible or direction-changing characters could make the approver read another command
        if any(not c.isprintable() and c not in "\n\t" for c in command):
            raise ToolError("the command has invisible or control characters; send plain text")
        fixed = "⚠️ Runs as ROOT ON THE PROXMOX HOST, not inside a guest. No snapshot and no automatic way back."
        fixed += " It can affect every guest and, through Proxmox's own SSH, every node of the cluster."
        params = {"node": node, "command": command}
        target = f"node {node} ({host})"
        return await ops.request(ctx, "node_run_command", 0, "node_ssh", params, reason, "run a command as root",
                                 target=target, code=command, explanation=explanation, fixed=fixed)  # fmt: skip

    @mcp.tool(annotations=READ)
    async def action_status(ctx: Context, action_id: Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]) -> str:
        """Status and result of an action that needed approval: pending, running, done, failed, rejected, expired."""
        a = ops.store.get(action_id)
        if a is None:
            raise ToolError("unknown action id")
        return dump({"id": a.id, "status": a.status, "vmid": a.vmid, "kind": a.kind, "params": a.params,
                     "approver": a.approver, "result": a.result})  # fmt: skip

    for name, permission in TOOL_PERMISSION.items():
        if not ops.permissions[permission]:
            mcp.remove_tool(name)
    if ops.cfg.create is not None:
        lxc_tools(mcp, ops)
    if ops.create_hosts:
        pair_tool(mcp, ops)
    if ops.ha is not None:
        ha_tools(mcp, ops)
    return mcp


Template = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,200}\.tar\.(zst|gz|xz)$",
        description="Template file name from lxc_create_options, e.g. debian-13-standard_13.1-2_amd64.tar.zst.",
    ),
]


def lxc_tools(mcp: MCPServer, ops: Ops) -> None:
    """Create unprivileged LXC containers, on the storages and bridge the installer granted, after approval."""
    cfg, pve = ops.cfg.create, ops.pve
    assert cfg is not None

    async def get(path: str, **params: Any) -> Any:
        try:
            return await pve.get(path, **params)
        except PVEError as e:
            raise ToolError(str(e)) from e

    async def downloaded(node: str) -> list[str]:
        if node not in cfg.hosts:
            raise ToolError(f"{node} is not set up for LXC creation; nodes: {', '.join(sorted(cfg.hosts))}")
        prefix = f"{cfg.template_storage}:vztmpl/"
        rows = await get(f"/nodes/{node}/storage/{cfg.template_storage}/content")
        return sorted(r["volid"].removeprefix(prefix) for r in rows if r.get("volid", "").startswith(prefix))

    async def available(node: str) -> dict[str, dict[str, Any]]:
        """Proxmox's own index, system images only (no third-party appliances)."""
        return {t["template"]: t for t in await get(f"/nodes/{node}/aplinfo") if t.get("section") == "system"}

    async def disk_space(node: str) -> str:
        s = next((s for s in await get(f"/nodes/{node}/storage") if s.get("storage") == cfg.storage), None)
        if s is None or not s.get("active"):
            raise ToolError(f"storage {cfg.storage} is not active on {node}")
        return f"{s.get('avail', 0) / 1024**3:.1f} GiB free"

    @mcp.tool(annotations=READ)
    async def lxc_create_options(ctx: Context, node: Node) -> str:
        """What lxc_create can use on a node: next free VMID, templates (downloaded and available), storage, bridge."""
        have = await downloaded(node)
        index = await available(node)
        data = {
            "next_free_vmid": int(await get("/cluster/nextid")),
            "disk_storage": f"{cfg.storage} ({await disk_space(node)})",
            "bridge": cfg.bridge,
            "templates_downloaded": have,
            "templates_available": sorted(t for t in index if t not in have),
        }
        ops.audit.write(client=ops.client(ctx), tool="lxc_create_options", level=0, node=node)
        return json.dumps(data, indent=1)

    @mcp.tool(annotations=IMPACT)
    async def lxc_template_download(
        ctx: Context, node: Node, template: Template, explanation: Explanation, reason: Reason
    ) -> str:
        """Request the download of a container template listed by lxc_create_options. Needs human approval."""
        if template in await downloaded(node):
            raise ToolError(f"{template} is already on {cfg.template_storage} of {node}")
        entry = (await available(node)).get(template)
        if entry is None:
            raise ToolError(f"{template} is not in the Proxmox template index of {node}; see lxc_create_options")
        params = {"node": node, "storage": cfg.template_storage, "template": template}
        return await ops.request(
            ctx, "lxc_template_download", 0, "lxc_template_download", params, reason, "download a container template",
            target=f"node {node} · storage {cfg.template_storage}", code=f"{template}\n{entry.get('location', '')}",
            explanation=explanation, fixed="The node downloads it from the Proxmox index and verifies its checksum."
            " It uses some disk space; no guest changes.")  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def lxc_create(
        ctx: Context,
        node: Node,
        vmid: Vmid,
        hostname: Annotated[str, Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")],
        template: Template,
        explanation: Explanation,
        reason: Reason,
        cores: Annotated[int, Field(ge=1, le=128)] = 1,
        memory: Annotated[int, Field(ge=64, le=1_048_576, description="RAM in MB.")] = 512,
        swap: Annotated[int, Field(ge=0, le=1_048_576, description="Swap in MB.")] = 512,
        disk: Annotated[int, Field(ge=1, le=8192, description="Root disk in GB.")] = 8,
        ip: Annotated[str, Field(max_length=18, description='"dhcp", or IPv4 with prefix: 192.0.2.7/24.')] = "dhcp",
        gateway: Annotated[str | None, Field(max_length=15, description="IPv4 gateway, with a static ip.")] = None,
        timezone: Annotated[
            str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_+-]{0,31}(/[A-Za-z0-9_+-]{1,31}){0,2}$",
                       description='"host" (same as the node) or a zone such as Europe/Madrid.'),
        ] = "host",
        onboot: Annotated[bool, Field(description="Start it when the node boots.")] = False,
        start: Annotated[bool, Field(description="Start it once created.")] = True,
        nesting: Annotated[bool, Field(description="Needed by recent systemd (Debian 13) and by Docker.")] = True,
        keyctl: Annotated[bool, Field(description="Needed by Docker in an unprivileged container.")] = False,
    ) -> str:  # fmt: skip
        """Request a new unprivileged LXC container. Never overwrites a VMID. Needs human approval.

        The template must be downloaded on that node (lxc_create_options, lxc_template_download).
        There is no root password: use lxc_pair afterwards so the guest_* tools work inside it.
        """
        net = f"name=eth0,bridge={cfg.bridge},ip=dhcp"
        if ip != "dhcp":
            try:
                iface = ipaddress.IPv4Interface(ip)
                gw = ipaddress.IPv4Address(gateway) if gateway else None
            except ValueError as e:
                raise ToolError(f"invalid address: {e}") from e
            reserved = (iface.network.network_address, iface.network.broadcast_address)
            if "/" not in ip or iface.network.prefixlen > 30 or iface.ip in reserved:
                raise ToolError("ip must be a host address with its prefix length, e.g. 192.0.2.7/24")
            if gw is not None and (gw not in iface.network or gw in (iface.ip, *reserved)):
                raise ToolError(f"gateway {gw} is not another address of {iface.network}")
            net = f"name=eth0,bridge={cfg.bridge},ip={iface}" + (f",gw={gw}" if gw else "")
        elif gateway:
            raise ToolError("gateway only goes with a static ip")
        if vmid in ops.static_guests:
            raise ToolError(f"{vmid} is still in this server's configuration from an earlier guest; use another VMID")
        if template not in await downloaded(node):
            raise ToolError(f"{template} is not on {cfg.template_storage} of {node}; use lxc_template_download first")
        await get("/cluster/nextid", vmid=vmid)  # fails if the VMID is in use
        if hostname in {g.get("name") for g in await get("/cluster/resources", type="vm")}:
            raise ToolError(f"a guest named {hostname} already exists")
        data: dict[str, Any] = {
            "vmid": vmid,
            "hostname": hostname,
            "ostemplate": f"{cfg.template_storage}:vztmpl/{template}",
            "unprivileged": 1,
            "pool": CREATE_POOL,
            "cores": cores,
            "memory": memory,
            "swap": swap,
            "rootfs": f"{cfg.storage}:{disk}",
            "net0": net,
            "timezone": timezone,
            "onboot": int(onboot),
            **({"features": "nesting=1"} if nesting else {}),
        }
        params = {"node": node, "data": data, "keyctl": keyctl, "start": start}
        shown = {**data, "keyctl": int(keyctl), "start": int(start)}
        space = await disk_space(node)
        fixed = f"Creates a new unprivileged container with a {disk} GB disk on {cfg.storage} ({space})."
        fixed += " Existing guests are not touched; it is refused if the VMID is taken."
        if keyctl:
            fixed += " keyctl is set by root on the node through mcp-create-ops: it exposes the kernel's keyring calls."
        return await ops.request(ctx, "lxc_create", vmid, "lxc_create", params, reason, f"create LXC {vmid}",
                                 target=f"new CT {vmid} · {hostname} · on {node}", code=json.dumps(shown, indent=1),
                                 explanation=explanation, fixed=fixed)  # fmt: skip


def pair_tool(mcp: MCPServer, ops: Ops) -> None:
    """Pair containers from here: those made by lxc_create or, with pair-guests, any unprivileged one."""

    @mcp.tool(annotations=IMPACT)
    async def lxc_pair(
        ctx: Context,
        vmid: Vmid,
        access: Annotated[
            Literal["read", "ops"], Field(description='"read": diagnostics; "ops": also approved changes, as root.')
        ],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request pairing of a running unprivileged LXC, so the guest_* tools work inside it.

        Needs human approval. Debian or Ubuntu only. Run it again if the container's address changes.
        Containers not made by lxc_create need the pair-guests permission (see mcp_version). VMs and
        privileged containers are paired with the installer, by a person.
        """
        try:
            g = await ops.pve.guest(vmid)
        except PVEError as e:
            raise ToolError(str(e)) from e
        ops.pair_host(g)
        if vmid in ops.static_guests:
            raise ToolError(f"{vmid} was paired by the installer; use the installer to change it")
        if access == "ops" and "commands" not in ops.cfg.permissions:
            raise ToolError('the "commands" permission is off: only read access')
        if g.get("status") != "running":
            raise ToolError(f"{vmid} is not running; start it with guest_start first")
        try:
            config = await ops.pve.get(f"/nodes/{g['node']}/lxc/{vmid}/config")
        except PVEError as e:
            raise ToolError(str(e)) from e
        if not config.get("unprivileged"):
            raise ToolError(f"{vmid} is a privileged container; pair it with the installer (--add-guests)")
        fixed = "" if g.get("pool") == CREATE_POOL else "This container was NOT created by this server. "
        fixed += "Installs sudo and the SSH server if missing, and the MCP's locked-down user mcp-read (diagnostics)."
        if access == "ops":
            fixed += " Also mcp-ops: root in this container, which the server uses only after an approval."
        return await ops.request(ctx, "lxc_pair", vmid, "lxc_pair", {"access": access}, reason,
                                 f"pair the container (access: {access})", explanation=explanation,
                                 fixed=fixed)  # fmt: skip


APP_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
UPDATE_ENTITY = re.compile(r"^update\.[a-z0-9_]{1,128}$")
UPDATE_FEATURE_BACKUP = 8  # UpdateEntityFeature.BACKUP
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def ha_tools(mcp: MCPServer, ops: Ops) -> None:
    """Home Assistant OS through its REST API: reads, and a closed list of actions after approval."""
    ha = ops.ha
    assert ha is not None
    vmid = ops.cfg.ha_vmid or 0
    target = f"Home Assistant · VM {vmid}" if vmid else "Home Assistant"

    async def get(ctx: Context, tool: str, path: str, headers: dict[str, str] | None = None) -> Any:
        try:
            data = await (ha.text(path, headers) if headers else ha.get(path))
        except HAError as e:
            raise ToolError(str(e)) from e
        ops.audit.write(client=ops.client(ctx), tool=tool, level=0)
        return data

    async def hassio(ctx: Context, new: str, old: str) -> tuple[str, bool]:
        """Supervisor actions were renamed from add-on to app; use whichever this Home Assistant has."""
        services = await get(ctx, "ha_services", "/api/services")
        names = next((d.get("services", {}) for d in services if d.get("domain") == "hassio"), {})
        if new in names:
            return new, True
        if old in names:
            return old, False
        raise ToolError("this Home Assistant has no Supervisor actions (hassio); is it Home Assistant OS?")

    def request(ctx: Context, tool: str, service: str, data: dict[str, Any], reason: str, what: str,
                explanation: str, fixed: str, reconnects: bool = False) -> Any:  # fmt: skip
        domain, _, name = service.partition(".")
        params = {"domain": domain, "service": name, "data": data, "reconnects": reconnects}
        code = f"{service}\n{json.dumps(data, indent=1, sort_keys=True)}"
        return ops.request(ctx, tool, vmid, "ha", params, reason, what, target=target, code=code,
                           explanation=explanation, fixed=fixed)  # fmt: skip

    @mcp.tool(annotations=READ)
    async def ha_status(ctx: Context) -> str:
        """Home Assistant version, state (RUNNING, NOT_RUNNING...), safe and recovery mode."""
        cfg = await get(ctx, "ha_status", "/api/config")
        keys = ("version", "state", "safe_mode", "recovery_mode", "time_zone", "location_name")
        return redact(json.dumps({k: cfg.get(k) for k in keys}, indent=1))

    @mcp.tool(annotations=READ)
    async def ha_updates(ctx: Context, available_only: bool = False) -> str:
        """Update entities: installed and latest version of Core, Supervisor, OS, apps (add-ons) and others."""
        states = await get(ctx, "ha_updates", "/api/states")
        rows = []
        for s in states:
            if not str(s.get("entity_id", "")).startswith("update.") or (available_only and s.get("state") != "on"):
                continue
            at = s.get("attributes", {})
            rows.append({
                "entity_id": s["entity_id"],
                "name": at.get("title") or at.get("friendly_name"),
                "update_available": s.get("state") == "on",
                "installed": at.get("installed_version"),
                "latest": at.get("latest_version"),
                "in_progress": at.get("in_progress"),
                "skipped": at.get("skipped_version"),
                "backup_supported": bool((at.get("supported_features") or 0) & UPDATE_FEATURE_BACKUP),
                "release_url": at.get("release_url"),
            })  # fmt: skip
        return redact(json.dumps(sorted(rows, key=lambda r: r["entity_id"]), indent=1))

    @mcp.tool(annotations=READ)
    async def ha_log(
        ctx: Context,
        source: Annotated[
            str,
            Field(description='"core", "supervisor", "host", or an app (add-on) slug such as core_mosquitto.'),
        ] = "core",
        lines: Annotated[int, Field(ge=1, le=2000)] = 200,
        contains: Annotated[str | None, Field(max_length=100)] = None,
    ) -> str:
        """Last lines of a Home Assistant OS log (Core, Supervisor, host or one app), optionally filtered.

        Read through the Supervisor's journal; the token's user must be an administrator.
        """
        if source in ("core", "supervisor", "host"):
            path = f"/api/hassio/{source}/logs"
        elif APP_SLUG.match(source):
            path = f"/api/hassio/addons/{source}/logs"
        else:
            raise ToolError('source must be "core", "supervisor", "host" or an app slug')
        # Supervisor log API: "lines" (minimum 2) and "no_colors"; filtering needs more lines to search in
        n = max(lines, 2) if not contains else 5000
        text = await get(ctx, "ha_log", f"{path}?lines={n}&no_colors", {"Accept": "text/plain"})
        out = ANSI.sub("", text).splitlines()
        if contains:
            out = [line for line in out if contains.lower() in line.lower()]
        return redact("\n".join(out[-lines:]))

    @mcp.tool(annotations=IMPACT)
    async def ha_update_install(
        ctx: Context,
        entity_id: Annotated[str, Field(description="An update entity from ha_updates, e.g. update.x_update.")],
        explanation: Explanation,
        reason: Reason,
        backup: Annotated[bool, Field(description="Home Assistant backup first, where the entity supports it.")] = True,
    ) -> str:
        """Request installing the latest version of one update entity (Core, OS, an app...). Needs human approval."""
        if not UPDATE_ENTITY.match(entity_id):
            raise ToolError("entity_id must be an update entity, e.g. update.home_assistant_core_update")
        state = next((s for s in await get(ctx, "ha_updates", "/api/states") if s.get("entity_id") == entity_id), None)
        if state is None:
            raise ToolError(f"{entity_id} does not exist; see ha_updates")
        at = state.get("attributes", {})
        if state.get("state") != "on":
            raise ToolError(f"{entity_id} has no update available (installed {at.get('installed_version')})")
        backup = backup and bool((at.get("supported_features") or 0) & UPDATE_FEATURE_BACKUP)
        name = at.get("title") or at.get("friendly_name") or entity_id
        what = f"update {name}: {at.get('installed_version')} → {at.get('latest_version')}"
        fixed = (
            "Home Assistant downloads and installs this update"
            + (", after a Home Assistant backup" if backup else "")
            + ". Core and OS updates restart Home Assistant (OS updates reboot the VM): a few minutes without it."
        )
        data = {"entity_id": entity_id, **({"backup": True} if backup else {})}
        reconnects = entity_id.endswith(("_core_update", "_operating_system_update", "_supervisor_update"))
        return await request(ctx, "ha_update_install", "update.install", data, reason, what, explanation, fixed,
                             reconnects)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def ha_app_restart(
        ctx: Context,
        app: Annotated[str, Field(description="App (add-on) slug, e.g. core_mosquitto.")],
        explanation: Explanation,
        reason: Reason,
    ) -> str:
        """Request a restart of one Home Assistant app (add-on). Needs human approval."""
        if not APP_SLUG.match(app):
            raise ToolError("invalid app slug")
        service, new = await hassio(ctx, "app_restart", "addon_restart")
        fixed = "Stops and starts the app (a short outage of what it provides). Its configuration stays the same."
        return await request(ctx, "ha_app_restart", f"hassio.{service}", {"app" if new else "addon": app}, reason,
                             f"restart app {app}", explanation, fixed)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def ha_restart(ctx: Context, explanation: Explanation, reason: Reason) -> str:
        """Request a restart of Home Assistant Core (not the VM; see guest_power for that). Needs human approval."""
        fixed = "Restarts Home Assistant Core: automations and the UI are unavailable for about a minute."
        return await request(ctx, "ha_restart", "homeassistant.restart", {}, reason, "restart Home Assistant Core",
                             explanation, fixed, reconnects=True)  # fmt: skip

    @mcp.tool(annotations=IMPACT)
    async def ha_backup(
        ctx: Context,
        explanation: Explanation,
        reason: Reason,
        apps: Annotated[list[str], Field(max_length=50, description="App slugs to include too.")] = [],  # noqa: B006
        name: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9 _.:-]{1,64}$")] = None,
    ) -> str:
        """Request a partial Home Assistant backup: its settings, plus the apps listed. Needs human approval."""
        if any(not APP_SLUG.match(a) for a in apps):
            raise ToolError("invalid app slug")
        _, new = await hassio(ctx, "app_restart", "addon_restart")  # the same release renamed addons to apps
        data: dict[str, Any] = {"homeassistant": True, **({"name": name} if name else {})}
        if apps:
            data["apps" if new else "addons"] = apps
        fixed = (
            "Creates a backup of the Home Assistant configuration"
            + (" and the listed apps" if apps else "")
            + (", stored where Home Assistant keeps backups. Nothing is stopped.")
        )
        return await request(ctx, "ha_backup", "hassio.backup_partial", data, reason, "partial backup", explanation,
                             fixed)  # fmt: skip


def app(ops: Ops) -> BearerAuth:
    mcp = build(ops)

    @asynccontextmanager
    async def lifespan(_: Starlette):
        tasks = [asyncio.create_task(ops.tg.poll(ops.decide)), asyncio.create_task(ops.prune_snapshots())]
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            for t in tasks:
                t.cancel()
            await ops.pve.aclose()
            await ops.tg.aclose()
            if ops.ha is not None:
                await ops.ha.aclose()

    inner = Starlette(routes=[Mount("/", app=mcp.streamable_http_app(host=ops.cfg.listen_host))], lifespan=lifespan)
    return BearerAuth(inner, ops.cfg.clients)
