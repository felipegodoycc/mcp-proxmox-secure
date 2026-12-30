import dataclasses
import json

import anyio
import httpx
import pytest
from conftest import TOKEN
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.pve import PVEError
from mcp_proxmox_secure.server import BearerAuth, build, client_for
from mcp_proxmox_secure.ssh import Result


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
        res = await c.call_tool(
            "guest_restart_service",
            {"explanation": "what it does", "vmid": 107, "unit": "n8n", "reason": "n8n is stuck"},
        )
    assert not res.is_error
    assert ops.ssh.ops_calls == []  # nothing ran yet
    action = ops.tg.asked[0]
    assert "systemctl restart n8n" in action.summary
    text = res.content[0].text
    assert f"Action {action.id}: wait ended after 0 s" in text
    assert "Still waiting for approval in Telegram" in text
    assert "15 min from the request" in text and "Nothing has run yet" in text
    assert "action_status" in text and "Do not request it again" in text
    assert ops.store.get(action.id).status == approvals.PENDING

    await ops.decide(action.id, True, "telegram:7:felipe")
    assert ops.pve.posts[0][0] == "/nodes/node1/lxc/107/snapshot"  # snapshot first
    assert ops.ssh.ops_calls[0].startswith("systemctl restart n8n")
    assert ops.store.get(action.id).status == approvals.DONE

    await ops.decide(action.id, True, "telegram:7:felipe")  # replay
    assert len(ops.ssh.ops_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [approvals.DONE, approvals.REJECTED, approvals.RUNNING])
async def test_action_during_wait(ops, status) -> None:
    ops.approval_wait_s, ops.approval_poll_s = (0.05 if status == approvals.RUNNING else 30), 0.005
    messages = []

    async def on_progress(progress, total, message):
        messages.append(message)
        action = ops.tg.asked[0]
        if status == approvals.RUNNING:
            ops.store.claim(action.id, "telegram:7:felipe")
        else:
            await ops.decide(action.id, status == approvals.DONE, "telegram:7:felipe")

    async with Client(build(ops)) as c:
        with anyio.fail_after(10):
            res = await c.call_tool(
                "guest_restart_service",
                {"explanation": "what it does", "vmid": 107, "unit": "n8n", "reason": "n8n is stuck"},
                progress_callback=on_progress,
            )
    action = ops.tg.asked[0]
    assert f"Action {action.id} is waiting for human approval in Telegram" in messages[0]
    text = res.content[0].text
    if status == approvals.RUNNING:
        assert f"Action {action.id}: wait ended after 0.05 s" in text
        assert "Approved and still running" in text and "action_status" in text
        assert ops.store.get(action.id).status == approvals.RUNNING
    else:
        assert f"Action {action.id}: {status} by telegram:7:felipe" in text
        if status == approvals.DONE:
            assert "restarted" in text
        else:
            assert ops.ssh.ops_calls == [] and ops.pve.posts == []


@pytest.mark.anyio
async def test_rejected_action_never_runs(ops) -> None:
    async with Client(build(ops)) as c:
        args = {"command": "cat /etc/n8n.env", "explanation": "prints the n8n env file", "reason": "user asked"}
        await c.call_tool("guest_run_command", {"vmid": 107, **args})
    action = ops.tg.asked[0]
    await ops.decide(action.id, False, "telegram:7:felipe")
    assert ops.ssh.ops_calls == []
    assert ops.store.get(action.id).status == approvals.REJECTED


@pytest.mark.anyio
async def test_invalid_input_and_missing_host_are_refused(ops) -> None:
    async with Client(build(ops)) as c:
        bad_unit = await c.call_tool(
            "guest_restart_service",
            {"explanation": "what it does", "vmid": 107, "unit": "a;reboot", "reason": "x" * 10},
        )
        no_host = await c.call_tool(
            "guest_restart_service", {"explanation": "what it does", "vmid": 108, "unit": "n8n", "reason": "x" * 10}
        )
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
            "guest_configure",
            {"explanation": "what it does", "vmid": 107, "changes": {"memory": "512"}, "reason": "Increase memory"},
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
        await client.call_tool(
            "guest_configure",
            {"explanation": "what it does", "vmid": 107, "changes": {"cores": "2"}, "reason": "Increase cores"},
        )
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
            "guest_resize_disk",
            {"explanation": "what it does", "vmid": 107, "disk": "rootfs", "size": "+1G;id", "reason": "Grow disk"},
        )
        assert bad.is_error
        res = await client.call_tool(
            "guest_resize_disk",
            {"explanation": "what it does", "vmid": 107, "disk": "rootfs", "size": "+1G", "reason": "Grow disk"},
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
        bad = await c.call_tool(
            "node_upgrade",
            {"explanation": "what it does", "node": "node1", "reason": "monthly", "allow_stay": ["rm -rf"]},
        )
        unknown = await c.call_tool(
            "node_upgrade", {"explanation": "what it does", "node": "node9", "reason": "monthly"}
        )
        res = await c.call_tool(
            "node_upgrade",
            {"explanation": "what it does", "node": "node1", "reason": "monthly", "allow_stay": ["ct:100"]},
        )
    assert bad.is_error and unknown.is_error and not res.is_error
    assert ops.ssh.node_calls == []  # nothing ran yet
    action = ops.tg.asked[0]
    assert "<b>Target:</b> node node1" in action.summary and "stay (stopped during a reboot): ct:100" in action.summary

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


@pytest.mark.anyio
async def test_node_cycle_outcome_reaches_telegram(ops) -> None:
    from mcp_proxmox_secure.ssh import Result

    ops.node_poll_s = 0
    ops.ssh.node_status = [
        Result(0, "node: node1\nstate: running 2026-12-11T00:00:00 starting\n"),
        Result(255, "Connection refused"),  # rebooting
        Result(0, "node: node1\nstate: completed 2026-12-11T00:09:00 upgraded and rebooted into 6.14\n"),
    ]
    async with Client(build(ops)) as c:
        await c.call_tool("node_upgrade", {"explanation": "what it does", "node": "node1", "reason": "monthly"})
    await ops.decide(ops.tg.asked[0].id, True, "telegram:7:felipe")
    for _ in range(50):
        if any("completed" in n for n in ops.tg.notes):
            break
        await anyio.sleep(0.01)
    assert any("maintenance completed</b>\nupgraded and rebooted into 6.14" in n for n in ops.tg.notes)


@pytest.mark.anyio
async def test_node_upgrade_warns_when_memory_may_not_fit(ops) -> None:
    gib = 1024**3
    data = {
        "/cluster/ha/status/current": [{"type": "service", "sid": "ct:107", "node": "node1", "state": "started"}],
        "vm": [{"vmid": 107, "name": "n8n", "node": "node1", "status": "running", "maxmem": 6 * gib}],
        "node": [
            {"node": "node1", "status": "online", "maxmem": 16 * gib, "mem": 8 * gib},
            {"node": "node2", "status": "online", "maxmem": 12 * gib, "mem": 8 * gib},
        ],
    }

    async def get(path, **params):
        return data.get(params.get("type", path), [])

    ops.pve.get = get
    async with Client(build(ops)) as c:
        await c.call_tool("node_upgrade", {"explanation": "what it does", "node": "node1", "reason": "monthly"})
    summary = ops.tg.asked[0].summary
    assert "HA services that migrate away: ct:107" in summary
    assert "WARNING, MAY NOT FIT. Memory: leaving HA guests up to 6.0 GiB, free on other nodes 4.0 GiB" in summary


def replication_pve(ops, jobs):
    data = {
        "vm": [{"vmid": 108, "name": "mcp", "type": "lxc", "node": "node1", "status": "running"}],
        "/cluster/replication": jobs,
        "/cluster/status": [{"type": "node", "name": "node1"}, {"type": "node", "name": "node2"}],
        "/nodes/node2/storage/tank/content": [{"volid": "tank:subvol-108-disk-0", "vmid": 108, "size": 1}],
    }

    async def get(path, ops=False, **params):
        assert ops or not path.endswith("/content"), "guest disks are listed only with the ops token"
        return data.get(params.get("type", path), [])

    async def guest(vmid):
        return data["vm"][0]

    ops.pve.get, ops.pve.guest = get, guest


@pytest.mark.anyio
async def test_replication_create_and_run_need_approval(ops) -> None:
    replication_pve(ops, [{"id": "108-0", "guest": 108, "target": "node3"}])
    async with Client(build(ops)) as c:
        same = await c.call_tool(
            "replication_create",
            {"explanation": "what it does", "vmid": 108, "target": "node1", "reason": "restore HA"},
        )
        unknown = await c.call_tool(
            "replication_create",
            {"explanation": "what it does", "vmid": 108, "target": "node9", "reason": "restore HA"},
        )
        res = await c.call_tool(
            "replication_create",
            {"explanation": "what it does", "vmid": 108, "target": "node2", "reason": "restore HA"},
        )
        run = await c.call_tool(
            "replication_run", {"explanation": "what it does", "job_id": "108-0", "reason": "sync now"}
        )
        missing = await c.call_tool(
            "replication_run", {"explanation": "what it does", "job_id": "108-5", "reason": "sync now"}
        )
    assert same.is_error and unknown.is_error and missing.is_error
    assert not res.is_error and not run.is_error and ops.pve.posts == []  # nothing ran yet
    create, run_now = ops.tg.asked
    assert "create replication job 108-1: node1 → node2, schedule */15" in create.summary

    await ops.decide(create.id, True, "telegram:7:felipe")
    await ops.decide(run_now.id, True, "telegram:7:felipe")
    assert ops.pve.posts == [
        ("/cluster/replication", {"type": "local", "id": "108-1", "target": "node2", "schedule": "*/15"}),
        ("/nodes/node1/replication/108-0/schedule_now", {}),
    ]


@pytest.mark.anyio
async def test_replication_create_refuses_a_second_job_to_the_same_node(ops) -> None:
    replication_pve(ops, [{"id": "108-0", "guest": 108, "target": "node2"}])
    async with Client(build(ops)) as c:
        res = await c.call_tool(
            "replication_create",
            {"explanation": "what it does", "vmid": 108, "target": "node2", "reason": "restore HA"},
        )
    assert res.is_error and "already has a replication job" in res.content[0].text


@pytest.mark.anyio
async def test_storage_content_lists_volumes(ops) -> None:
    replication_pve(ops, [])
    async with Client(build(ops)) as c:
        res = await c.call_tool("storage_content", {"node": "node2", "storage": "tank", "vmid": 108})
    assert not res.is_error and "tank:subvol-108-disk-0" in res.content[0].text and ops.tg.asked == []


@pytest.mark.anyio
async def test_telegram_message_is_formatted_escaped_and_updated(ops) -> None:
    reason = 'stuck <a href="https://evil.example">click</a> & <b>now</b>'
    async with Client(build(ops)) as c:
        await c.call_tool(
            "guest_run_command",
            {
                "vmid": 107,
                "command": "echo '<i>' && true",
                "reason": reason,
                "explanation": "prints <i> then runs true",
            },
        )
    a = ops.tg.asked[0]
    assert "<b>Approval needed</b>" in a.summary and "<pre>echo '&lt;i&gt;' &amp;&amp; true</pre>" in a.summary
    assert '&lt;a href="https://evil.example"&gt;click&lt;/a&gt; &amp; &lt;b&gt;now&lt;/b&gt;' in a.summary
    assert "<a " not in a.summary and "app: mcp " in a.summary  # client self-reported name shown
    assert "<b>Explanation</b> <i>(written by the model, unverified)</i>\nprints &lt;i&gt; then" in a.summary

    await ops.decide(a.id, True, "telegram:7:felipe", 99)
    assert [m for m, _ in ops.tg.edits] == [99, 99]
    assert "▶️ <b>Approved</b> by @felipe" in ops.tg.edits[0][1] and "✅ <b>Done</b>" in ops.tg.edits[1][1]
    assert ops.tg.notes[-1].endswith("exit code 0\nrestarted</pre>")

    await ops.decide(a.id, True, "telegram:7:felipe", 99)  # pressed again
    assert "nothing ran" in ops.tg.edits[-1][1] and len(ops.ssh.ops_calls) == 1


@pytest.mark.anyio
async def test_fixed_text_and_model_explanation_shown_and_explanation_required(ops) -> None:
    async with Client(build(ops)) as c:
        await c.call_tool(
            "guest_restart_service",
            {"explanation": "what it does", "vmid": 107, "unit": "n8n", "reason": "stuck worker"},
        )
        res = await c.call_tool("guest_run_command", {"vmid": 107, "command": "true", "reason": "user asked"})
    summary = ops.tg.asked[0].summary
    assert "<b>What it does</b>\nStops and starts the service" in summary
    assert "<b>Explanation</b> <i>(written by the model, unverified)</i>\nwhat it does" in summary
    assert res.is_error and len(ops.tg.asked) == 1


@pytest.mark.anyio
async def test_ha_rules_validation_and_execution(ops) -> None:
    rules = [
        {
            "rule": "affinity",
            "type": "node-affinity",
            "resources": "vm:101",
            "nodes": "node1:1",
            "strict": 0,
            "digest": "original",
        }
    ]
    data = {
        "/cluster/status": [{"type": "node", "name": "node1"}],
        "/cluster/ha/resources": [{"sid": "vm:101"}, {"sid": "ct:105"}],
        "/cluster/ha/rules": rules,
    }
    writes = []

    async def get(path, **kwargs):
        return data[path]

    async def put(path, **kwargs):
        writes.append((path, kwargs))

    ops.pve.get, ops.pve.put = get, put
    args = {
        "rule": "affinity",
        "resources": ["vm:101"],
        "nodes": ["node1:20"],
        "explanation": "Change affinity",
        "reason": "restore HA",
    }
    async with Client(build(ops)) as c:
        assert not (await c.call_tool("cluster_ha_rules", {})).is_error
        for changes in (
            {"nodes": ["missing"]},
            {"resources": ["vm:999"]},
            {"nodes": ["node1:1001"]},
            {"resources": []},
        ):
            assert (await c.call_tool("cluster_ha_rule_set", {**args, **changes})).is_error
        rules[0]["type"] = "resource-affinity"
        assert (await c.call_tool("cluster_ha_rule_set", args)).is_error
        rules[0]["type"] = "node-affinity"
        conflict = await c.call_tool("cluster_ha_rule_set", {**args, "rule": "another"})
        assert conflict.is_error and "affinity" in conflict.content[0].text
        assert not (await c.call_tool("cluster_ha_rule_set", args)).is_error
        action = ops.tg.asked[-1]
        assert action.params["digest"] == "original" and "before" in action.summary and "after" in action.summary
        await ops.decide(action.id, True, "telegram:7")
        assert writes == [
            (
                "/cluster/ha/rules/affinity",
                {
                    "type": "node-affinity",
                    "resources": "vm:101",
                    "nodes": "node1:20",
                    "strict": 0,
                    "digest": "original",
                },
            )
        ]
        assert not (await c.call_tool("cluster_ha_rule_set", args)).is_error
        action = ops.tg.asked[-1]
        rules[0]["digest"] = "changed"
        await ops.decide(action.id, True, "telegram:7")
        assert len(writes) == 1 and ops.store.get(action.id).status == approvals.FAILED
        assert not (
            await c.call_tool(
                "cluster_ha_rule_set", {**args, "rule": "newrule", "resources": ["ct:105"], "strict": True}
            )
        ).is_error
        await ops.decide(ops.tg.asked[-1].id, True, "telegram:7")
        assert ops.pve.posts[-1] == (
            "/cluster/ha/rules",
            {"rule": "newrule", "type": "node-affinity", "resources": "ct:105", "nodes": "node1:20", "strict": 1},
        )


@pytest.mark.anyio
async def test_mcp_update_approval_and_version(ops, tmp_path, monkeypatch) -> None:
    from mcp_proxmox_secure import __version__, server

    updater = tmp_path / "updater"
    monkeypatch.setattr(server, "UPDATER", updater)
    monkeypatch.setattr(server, "UPDATE_DIR", tmp_path)
    args = {"ref": "v1.2.3", "explanation": "Update the server", "reason": "Apply release"}
    async with Client(build(ops)) as client:
        version = await client.call_tool("mcp_version", {})
        assert json.loads(version.content[0].text) == {
            "version": __version__,
            "updater_installed": False,
            "update_result": None,
            "permissions": ops.permissions,
        }
        assert (await client.call_tool("mcp_update", args)).is_error
        updater.touch()
        for ref in ("v1.2.3\n", "v1.2", "main;id", "../main"):
            assert (await client.call_tool("mcp_update", {**args, "ref": ref})).is_error
        assert not (await client.call_tool("mcp_update", args)).is_error
        action = ops.tg.asked[-1]
        assert f"{__version__} -&gt; v1.2.3" in action.summary
        assert not (tmp_path / "update-request").exists()
        await ops.decide(action.id, True, "telegram:7")
        assert (tmp_path / "update-request").read_text(encoding="utf-8") == "v1.2.3\n"
        assert ops.store.get(action.id).status == approvals.DONE
        (tmp_path / "update-result").write_text("OK\n", encoding="utf-8")
        version = await client.call_tool("mcp_version", {})
        assert json.loads(version.content[0].text)["update_result"] == "OK\n"
        assert json.loads(version.content[0].text)["updater_installed"] is True


@pytest.mark.anyio
async def test_cluster_shutdown_stops_ha_then_nodes_and_restore_puts_states_back(ops) -> None:
    ops.hostname, ops.ha_stop_poll_s = "mcp-proxmox-secure", 0
    ha = {"vm:101": "started", "ct:108": "started", "ct:100": "stopped"}
    running = {"vm:101"}  # stops after one poll
    data = {
        "/cluster/status": [
            {"type": "cluster", "quorate": 1},
            {"type": "node", "name": "node1", "online": 1},
            {"type": "node", "name": "node2", "online": 1},
        ],
        "/cluster/resources": [
            {"vmid": 101, "name": "haos", "type": "qemu", "node": "node2", "status": "running"},
            {"vmid": 108, "name": "mcp-proxmox-secure", "type": "lxc", "node": "node1", "status": "running"},
            {"vmid": 109, "name": "other", "type": "lxc", "node": "node2", "status": "running"},
        ],
        "/nodes/node1/lxc/108/config": {"onboot": 1},
    }
    perms = {"node1": 1, "node2": 1}
    puts = []

    async def get(path, /, **kwargs):
        if path == "/cluster/ha/resources":
            return [{"sid": s, "state": v} for s, v in ha.items()]
        if path == "/access/permissions":
            assert kwargs["userid"] == "o"  # the ops token id, never its secret
            node = kwargs["path"].rsplit("/", 1)[1]
            return {kwargs["path"]: {"Sys.PowerMgmt": perms[node]}}
        if path == "/cluster/ha/status/current":
            status = [{"type": "service", "sid": s, "state": "started" if s in running else "stopped"} for s in ha]
            running.clear()
            return status
        return data[path]

    async def put(path, **kwargs):
        puts.append((path, kwargs))
        ha[path.rsplit("/", 1)[1]] = kwargs["state"]

    ops.pve.get, ops.pve.put = get, put
    args = {"explanation": "Apaga todo el cluster", "reason": "cambiar la zapatilla"}
    async with Client(build(ops)) as c:
        perms["node2"] = 0
        refused = await c.call_tool("cluster_shutdown", args)
        assert refused.is_error and "Sys.PowerMgmt on /nodes/node2" in refused.content[0].text
        perms["node2"] = 1
        assert not (await c.call_tool("cluster_shutdown", args)).is_error
        summary = ops.tg.asked[-1].summary
        assert "vm:101" in summary and "109 other" in summary and "ignored" in summary
        assert puts == [] and ops.pve.posts == []  # nothing before approval
        assert (await c.call_tool("cluster_ha_restore", args)).is_error  # nothing saved yet

        async def no_dns(text, reply_to=None):  # Pi-hole was one of the guests just stopped
            if "shutting down nodes" in text:
                raise OSError("[Errno -3] Temporary failure in name resolution")

        ops.tg.notify = no_dns
        await ops.decide(ops.tg.asked[-1].id, True, "telegram:7")
        assert ops.store.get(ops.tg.asked[-1].id).status == approvals.DONE
        assert puts == [
            ("/cluster/ha/resources/vm:101", {"state": "stopped"}),
            ("/cluster/ha/resources/ct:108", {"state": "ignored"}),
        ]
        assert ops.pve.posts == [  # this server's node last
            ("/nodes/node2/status", {"command": "shutdown"}),
            ("/nodes/node1/status", {"command": "shutdown"}),
        ]
        assert (await c.call_tool("cluster_shutdown", args)).is_error  # states already saved

        assert not (await c.call_tool("cluster_ha_restore", args)).is_error
        await ops.decide(ops.tg.asked[-1].id, True, "telegram:7")
    assert ha == {"vm:101": "started", "ct:108": "started", "ct:100": "stopped"}
    assert not ops.ha_saved.exists()


@pytest.mark.anyio
async def test_cluster_shutdown_keeps_nodes_up_when_ha_does_not_stop(ops) -> None:
    ops.hostname, ops.ha_stop_poll_s, ops.ha_stop_timeout_s = "elsewhere", 0, 0
    puts = []

    async def get(path, /, **kwargs):
        return {
            "/cluster/status": [{"type": "node", "name": "node1", "online": 1}],
            "/cluster/ha/resources": [{"sid": "vm:101", "state": "started"}],
            "/cluster/resources": [],
            "/cluster/ha/status/current": [{"type": "service", "sid": "vm:101", "state": "stopping"}],
            "/access/permissions": {"/nodes/node1": {"Sys.PowerMgmt": 1}},
        }[path]

    async def put(path, **kwargs):
        puts.append(path)

    ops.pve.get, ops.pve.put = get, put
    async with Client(build(ops)) as c:
        args = {"explanation": "Apaga todo el cluster", "reason": "cambiar la zapatilla"}
        assert not (await c.call_tool("cluster_shutdown", args)).is_error
    assert "NOT FOUND" in ops.tg.asked[-1].summary
    await ops.decide(ops.tg.asked[-1].id, True, "telegram:7")
    a = ops.store.get(ops.tg.asked[-1].id)
    assert a.status == approvals.FAILED and "NOT shut down" in a.result
    assert ops.pve.posts == [] and ops.ha_saved.exists()  # restore can undo it


@pytest.mark.anyio
async def test_guest_config_and_token_permissions_are_reads(ops) -> None:
    ops.cfg = dataclasses.replace(ops.cfg, pve_ops_token="mcp@pve!ops=SECRET")
    calls = []

    async def get(path, /, **kwargs):
        calls.append((path, kwargs))
        return {"onboot": 1, "hostname": "mcp-proxmox-secure"} if path.endswith("/config") else {"/nodes": {}}

    ops.pve.get = get
    async with Client(build(ops)) as c:
        res = await c.call_tool("guest_config", {"vmid": 108})
        assert not res.is_error and '"onboot": 1' in res.content[0].text
        assert not (await c.call_tool("mcp_permissions", {"token": "ops", "path": "/nodes"})).is_error
    assert calls == [
        ("/nodes/node1/lxc/108/config", {}),
        ("/access/permissions", {"userid": "mcp@pve!ops", "path": "/nodes"}),
    ]
    assert ops.tg.asked == []


@pytest.mark.anyio
async def test_node_storage_joins_the_disk_layers_and_survives_a_broken_one(ops) -> None:
    async def get(path, **params):
        assert not params  # the read token is enough
        if path.endswith("/disks/lvmthin"):
            raise PVEError("HTTP 500: lvs failed")
        if path.endswith("/zfs/slow"):
            raise httpx.ReadTimeout("")
        return {
            "/nodes/node1/storage": [{"storage": "tank", "type": "zfspool", "total": 9, "used": 4, "avail": 5, "x": 1}],
            "/nodes/node1/disks/lvm": {"children": [{"name": "vg0", "size": 100, "free": 40, "children": []}]},
            "/nodes/node1/disks/zfs": [{"name": "tank", "health": "ONLINE", "size": 10}, {"name": "slow"}],
            "/nodes/node1/disks/zfs/tank": {"name": "tank", "children": [{"name": "/dev/vg0/zfs"}]},
        }[path]

    ops.pve.get = get
    async with Client(build(ops)) as c:
        r = await c.call_tool("node_storage", {"node": "node1"})
    assert not r.is_error, r.content[0].text
    data = json.loads(r.content[0].text)
    assert data["storages"] == [{"storage": "tank", "type": "zfspool", "total": 9, "used": 4, "avail": 5}]
    assert data["lvm_volume_groups"][0]["free"] == 40
    assert data["lvm_thin_pools"] == [{"error": "PVEError: HTTP 500: lvs failed"}]
    assert data["zfs_details"][0]["children"][0]["name"] == "/dev/vg0/zfs"
    assert "ReadTimeout" in data["zfs_details"][1][0]["error"]
    assert ops.tg.asked == []


UUID = "abcdef-0123-4567-89ab-cdef-0123-456789"
GROW = {"node": "node1", "pool": "tank", "explanation": "Gives the pool more room", "reason": "tank is almost full"}


def pool_status(**change) -> str:
    g = 1024**3
    sizes = {"pool_size": 99 * g, "pool_free": 9 * g, "lv_size": 100 * g, "vg_size": 400 * g, "vg_free": 60 * g}
    return json.dumps({"pool": "tank", "vg": "vg0", "lv": "zfs", "lv_uuid": UUID, **sizes, "reserve": 20 * g, **change})


@pytest.fixture
def grow(ops):
    ops.node_reply = Result(0, "WARNING: some LVM noise\n" + pool_status())
    ops.grown = Result(0, "pool tank: 99.0 GiB -> 139.0 GiB (ONLINE)")
    ops.calls = []

    async def node(host, *words):
        ops.calls.append((host, *words))
        return ops.node_reply if words[0] == "pool-status" else ops.grown

    ops.ssh.node = node
    return ops


@pytest.mark.anyio
async def test_zfs_grow_shows_sizes_and_sends_what_was_approved(grow) -> None:
    async with Client(build(grow)) as c:
        r = await c.call_tool("node_zfs_grow", {**GROW, "add_gib": 40})
        assert not r.is_error, r.content[0].text
        summary = grow.tg.asked[-1].summary
        for text in ("vg0/zfs: 100.0 GiB → 140.0 GiB", "99.0 GiB (9.0 GiB free) → up to 140.0 GiB",
                     "60.0 GiB unassigned → 20.0 GiB", "NOT REVERSIBLE", "Snapshot first: no"):  # fmt: skip
            assert text in summary, text
        assert grow.calls == [("192.0.2.50", "pool-status", "tank")]  # nothing changed before approval
        a = grow.tg.asked[-1]
        await grow.decide(a.id, True, "telegram:7")
        assert grow.calls[1:] == [("192.0.2.50", "pool-grow", "tank", "40", UUID, str(100 * 1024**3))]
        a = grow.store.get(a.id)
        assert a.status == approvals.DONE and "139.0 GiB" in a.result

        for reply, hint in ((Result(2, "changed size"), "changed size"), (Result(124, "timed out"), "It may have run")):
            await c.call_tool("node_zfs_grow", {**GROW, "add_gib": 1})
            grow.grown = reply
            await grow.decide(grow.tg.asked[-1].id, True, "telegram:7")
            a = grow.store.get(grow.tg.asked[-1].id)
            assert a.status == approvals.FAILED and hint in a.result


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "reply", "error"),
    [
        ({"add_gib": 41}, None, "at most 40 GiB"),
        ({"add_gib": 0}, None, "add_gib"),
        ({"add_gib": -5}, None, "add_gib"),
        ({"pool": "tank;id"}, None, "pool"),
        ({"node": "node2"}, None, "not set up"),
        ({}, Result(2, "mcp-node-ops: pool tank is DEGRADED, not ONLINE"), "DEGRADED"),
        ({}, Result(0, "no json"), "unexpected answer"),
        ({}, Result(0, ""), "unexpected answer"),
    ],
)
async def test_zfs_grow_refuses(grow, change, reply, error) -> None:
    grow.node_reply = reply or grow.node_reply
    async with Client(build(grow)) as c:
        r = await c.call_tool("node_zfs_grow", {**GROW, "add_gib": 1, **change})
    assert r.is_error and error in r.content[0].text, r.content[0].text
    assert grow.tg.asked == []
