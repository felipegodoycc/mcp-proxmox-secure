import json

import httpx
import pytest
from conftest import TOKEN
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.server import BearerAuth, build, client_for


@pytest.mark.anyio
async def test_tool_levels_are_annotated(ops) -> None:
    async with Client(build(ops)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert tools["guest_journal"].annotations.read_only_hint is True
    assert tools["guest_run_command"].annotations.destructive_hint is True
    assert not any("delete" in name or "destroy" in name for name in tools)


@pytest.mark.anyio
async def test_read_tool_redacts(ops) -> None:
    async with Client(build(ops)) as c:
        res = await c.call_tool("guest_journal", {"vmid": 107, "unit": "n8n", "lines": 20})
    assert not res.is_error
    assert "abc" not in res.content[0].text
    assert ops.ssh.reads == [("journal", "n8n", "20", "-")]


@pytest.mark.anyio
async def test_change_waits_for_approval_then_snapshots_and_runs(ops) -> None:
    async with Client(build(ops)) as c:
        res = await c.call_tool("guest_restart_service", {"vmid": 107, "unit": "n8n", "reason": "n8n is stuck"})
    assert not res.is_error
    assert ops.ssh.ops_calls == []  # nothing ran yet
    action = ops.tg.asked[0]
    assert "systemctl restart n8n" in action.summary

    await ops.decide(action.id, True, "telegram:7:felipe")
    assert ops.pve.posts[0][0] == "/nodes/node1/lxc/107/snapshot"  # snapshot first
    assert ops.ssh.ops_calls[0].startswith("systemctl restart n8n")
    assert ops.store.get(action.id).status == approvals.DONE

    await ops.decide(action.id, True, "telegram:7:felipe")  # replay
    assert len(ops.ssh.ops_calls) == 1


@pytest.mark.anyio
async def test_rejected_action_never_runs(ops) -> None:
    async with Client(build(ops)) as c:
        await c.call_tool("guest_run_command", {"vmid": 107, "command": "cat /etc/n8n.env", "reason": "user asked"})
    action = ops.tg.asked[0]
    await ops.decide(action.id, False, "telegram:7:felipe")
    assert ops.ssh.ops_calls == []
    assert ops.store.get(action.id).status == approvals.REJECTED


@pytest.mark.anyio
async def test_invalid_input_and_missing_host_are_refused(ops) -> None:
    async with Client(build(ops)) as c:
        bad_unit = await c.call_tool("guest_restart_service", {"vmid": 107, "unit": "a;reboot", "reason": "x" * 10})
        no_host = await c.call_tool("guest_restart_service", {"vmid": 108, "unit": "n8n", "reason": "x" * 10})
        bad_read = await c.call_tool("guest_services", {"vmid": 107, "unit": "a;id"})
    assert bad_unit.is_error and no_host.is_error and bad_read.is_error
    assert ops.ssh.reads == []
    assert ops.tg.asked == []


def test_audit_log_is_written(ops) -> None:
    ops.audit.write(tool="x", level=0)
    line = json.loads(ops.cfg.audit_log.read_text().splitlines()[-1])
    assert line["tool"] == "x"


@pytest.mark.anyio
async def test_guest_config_requires_approval_and_rechecks_digest(ops) -> None:
    writes = []
    current = {"digest": "original"}

    async def get(path, **kwargs):
        return current.copy()

    async def put(path, **kwargs):
        writes.append((path, kwargs))
        return None

    ops.pve.get = get
    ops.pve.put = put
    async with Client(build(ops)) as client:
        res = await client.call_tool(
            "guest_configure", {"vmid": 107, "changes": {"memory": "512"}, "reason": "Increase memory"}
        )
    assert not res.is_error
    action = ops.tg.asked[-1]
    assert '"memory": "512"' in action.summary
    assert writes == []
    await ops.decide(action.id, True, "telegram:7")
    assert writes == [("/nodes/node1/lxc/107/config", {"memory": "512", "digest": "original"})]
    assert ops.store.get(action.id).status == approvals.DONE
    await ops.decide(action.id, True, "telegram:7")
    assert len(writes) == 1

    async with Client(build(ops)) as client:
        await client.call_tool("guest_configure", {"vmid": 107, "changes": {"cores": "2"}, "reason": "Increase cores"})
    action = ops.tg.asked[-1]
    current["digest"] = "changed"
    await ops.decide(action.id, True, "telegram:7")
    assert len(writes) == 1
    assert ops.store.get(action.id).status == approvals.FAILED


@pytest.mark.anyio
async def test_disk_resize_waits_for_approval_and_reports_failure(ops) -> None:
    writes = []

    async def put(path, **kwargs):
        writes.append((path, kwargs))
        return "UPID:node1:0001:task"

    async def wait_task(upid):
        return {"exitstatus": "ERROR"}

    ops.pve.put = put
    ops.pve.wait_task = wait_task
    async with Client(build(ops)) as client:
        bad = await client.call_tool(
            "guest_resize_disk", {"vmid": 107, "disk": "rootfs", "size": "+1G;id", "reason": "Grow disk"}
        )
        assert bad.is_error
        res = await client.call_tool(
            "guest_resize_disk", {"vmid": 107, "disk": "rootfs", "size": "+1G", "reason": "Grow disk"}
        )
    assert not res.is_error
    action = ops.tg.asked[-1]
    assert "rootfs" in action.summary and "+1G" in action.summary
    assert writes == []
    await ops.decide(action.id, True, "telegram:7")
    assert writes == [("/nodes/node1/lxc/107/resize", {"disk": "rootfs", "size": "+1G"})]
    assert ops.store.get(action.id).status == approvals.FAILED


@pytest.mark.anyio
async def test_http_requires_a_known_token(ops) -> None:
    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    transport = httpx.ASGITransport(app=BearerAuth(ok_app, ops.cfg.clients))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        assert (await http.post("/mcp")).status_code == 401
        assert (await http.post("/mcp", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await http.post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 200
    assert client_for(f"Bearer {TOKEN}", ops.cfg.clients) == "claude-code"


@pytest.mark.anyio
async def test_node_upgrade_waits_for_approval_then_starts_the_cycle(ops) -> None:
    async with Client(build(ops)) as c:
        bad = await c.call_tool("node_upgrade", {"node": "node1", "reason": "monthly", "allow_stay": ["rm -rf"]})
        unknown = await c.call_tool("node_upgrade", {"node": "node9", "reason": "monthly"})
        res = await c.call_tool("node_upgrade", {"node": "node1", "reason": "monthly", "allow_stay": ["ct:100"]})
    assert bad.is_error and unknown.is_error and not res.is_error
    assert ops.ssh.node_calls == []  # nothing ran yet
    action = ops.tg.asked[0]
    assert "Target: node node1" in action.summary and "stay (stopped during a reboot): ct:100" in action.summary

    await ops.decide(action.id, True, "telegram:7:felipe")
    assert ops.ssh.node_calls == [("192.0.2.50", "start", "yes", "ct:100")]
    assert ops.pve.posts == []  # no guest snapshot for a node action
    assert ops.store.get(action.id).status == approvals.DONE


@pytest.mark.anyio
async def test_node_maintenance_status_reads_without_approval(ops) -> None:
    async with Client(build(ops)) as c:
        res = await c.call_tool("node_maintenance_status", {"node": "node1"})
    assert not res.is_error
    assert ops.ssh.node_calls == [("192.0.2.50", "status")] and ops.tg.asked == []
