"""The server exposes only the tools of the permissions the user granted."""

import dataclasses

import pytest
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.config import PERMISSIONS
from mcp_proxmox_secure.server import TOOL_PERMISSION, build


async def names(ops) -> set[str]:
    async with Client(build(ops)) as c:
        return {t.name for t in (await c.list_tools()).tools}


@pytest.mark.anyio
async def test_each_permission_hides_exactly_its_tools(ops) -> None:
    full, everything = ops.cfg, await names(ops)
    assert set(TOOL_PERMISSION) <= everything
    for p in PERMISSIONS:
        ops.cfg = dataclasses.replace(full, permissions=PERMISSIONS - {p})
        assert everything - await names(ops) == {t for t, needs in TOOL_PERMISSION.items() if needs == p}, p
    ops.cfg = dataclasses.replace(full, nodes={})
    assert everything - await names(ops) == {"node_upgrade", "node_maintenance_status"}
    ops.cfg = dataclasses.replace(full, grow_hosts={})
    assert everything - await names(ops) == {"node_zfs_grow"}
    ops.cfg = dataclasses.replace(full, shell_hosts={})
    assert everything - await names(ops) == {"node_run_command"}


@pytest.mark.anyio
async def test_every_changing_tool_belongs_to_a_permission(ops) -> None:
    off = {"nodes": {}, "grow_hosts": {}, "shell_hosts": {}, "create": None, "pair_hosts": {}}
    ops.cfg = dataclasses.replace(ops.cfg, permissions=frozenset(), **off)
    async with Client(build(ops)) as c:
        left = [t.name for t in (await c.list_tools()).tools if not t.annotations.read_only_hint]
    assert left == ["mcp_update"]  # updates this server only; it needs no Proxmox privilege


@pytest.mark.anyio
async def test_without_snapshots_a_command_runs_and_the_message_says_so(ops) -> None:
    ops.cfg = dataclasses.replace(ops.cfg, permissions=frozenset({"commands"}))
    args = {"vmid": 107, "command": "id", "explanation": "Shows the user id", "reason": "a test"}
    async with Client(build(ops)) as c:
        assert not (await c.call_tool("guest_run_command", args)).is_error
    a = ops.tg.asked[-1]
    assert "Snapshot first: no" in a.summary
    await ops.decide(a.id, True, "telegram:7")
    assert ops.store.get(a.id).status == approvals.DONE and ops.pve.posts == []


@pytest.mark.anyio
async def test_an_action_pending_when_its_permission_is_taken_away_does_not_run(ops) -> None:
    args = {"vmid": 107, "command": "id", "explanation": "Shows the user id", "reason": "a test"}
    async with Client(build(ops)) as c:
        await c.call_tool("guest_run_command", args)
        await c.call_tool("guest_power", {**args, "action": "reboot"})
    ops.cfg = dataclasses.replace(ops.cfg, permissions=frozenset())
    for a in ops.tg.asked:
        await ops.decide(a.id, True, "telegram:7")
        assert ops.store.get(a.id).status == approvals.FAILED
    assert ops.pve.posts == [] and ops.ssh.ops_calls == []
