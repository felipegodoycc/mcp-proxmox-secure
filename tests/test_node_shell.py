"""node_run_command: any command as root on a node, only after approval of its exact text."""

import dataclasses

import pytest
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.server import build
from mcp_proxmox_secure.ssh import Result

ARGS = {"node": "node1", "command": "sensors | grep '<x>'", "explanation": "Reads temperatures", "reason": "a test"}


@pytest.mark.anyio
async def test_runs_the_approved_text_and_warns(ops) -> None:
    async with Client(build(ops)) as c:
        assert not (await c.call_tool("node_run_command", ARGS)).is_error
    a = ops.tg.asked[-1]
    for text in (
        "node node1",
        "<pre>sensors | grep '&lt;x&gt;'</pre>",
        "ROOT ON THE PROXMOX HOST",
        "Snapshot first: no",
    ):
        assert text in a.summary, text
    assert ops.ssh.shell_calls == []  # nothing before approval
    await ops.decide(a.id, True, "telegram:7")
    assert ops.ssh.shell_calls == [("192.0.2.50", ARGS["command"])] and ops.pve.posts == []
    assert ops.store.get(a.id).status == approvals.DONE


@pytest.mark.anyio
async def test_rejected_or_revoked_does_not_run(ops) -> None:
    async with Client(build(ops)) as c:
        await c.call_tool("node_run_command", ARGS)
        await c.call_tool("node_run_command", ARGS)
    rejected, revoked = ops.tg.asked
    await ops.decide(rejected.id, False, "telegram:7")
    ops.cfg = dataclasses.replace(ops.cfg, shell_hosts={})
    await ops.decide(revoked.id, True, "telegram:7")
    assert ops.store.get(revoked.id).status == approvals.FAILED and ops.ssh.shell_calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"node": "node2"}, "not set up"),
        ({"command": "echo ok \u202e# mr"}, "invisible"),
        ({"command": "echo\u200b ok"}, "invisible"),
        ({"command": "echo ok\rrm x"}, "invisible"),
        ({"command": ""}, "command"),
    ],
)
async def test_refuses(ops, change, error) -> None:
    async with Client(build(ops)) as c:
        r = await c.call_tool("node_run_command", {**ARGS, **change})
    assert r.is_error and error in r.content[0].text, r.content[0].text
    assert ops.tg.asked == []


@pytest.mark.anyio
async def test_a_lost_connection_says_it_may_have_run(ops) -> None:
    ops.ssh.shell_reply = Result(255, "closed")
    async with Client(build(ops)) as c:
        await c.call_tool("node_run_command", ARGS)
    await ops.decide(ops.tg.asked[-1].id, True, "telegram:7")
    a = ops.store.get(ops.tg.asked[-1].id)
    assert a.status == approvals.FAILED and "may have run" in a.result
