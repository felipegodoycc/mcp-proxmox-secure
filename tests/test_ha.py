from dataclasses import replace
from typing import Any

import pytest
from conftest import make_ops
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.ha import HAError
from mcp_proxmox_secure.server import Ops, build

CORE = {
    "entity_id": "update.home_assistant_core_update",
    "state": "on",
    "attributes": {"title": "Home Assistant Core", "installed_version": "2026.11.3",
                   "latest_version": "2026.12.1", "supported_features": 15},
}  # fmt: skip
MQTT = {
    "entity_id": "update.mosquitto_broker_update",
    "state": "off",
    "attributes": {"title": "Mosquitto broker", "installed_version": "6.5.1", "latest_version": "6.5.1"},
}


class FakeHA:
    def __init__(self, renamed: bool = True) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail: Exception | None = None
        hassio = {"app_restart": {}, "backup_partial": {}} if renamed else {"addon_restart": {}, "backup_partial": {}}
        self.data = {
            "/api/states": [CORE, MQTT, {"entity_id": "light.kitchen", "state": "on", "attributes": {}}],
            "/api/config": {"version": "2026.11.3", "state": "RUNNING", "safe_mode": False, "unit_system": {}},
            "/api/services": [{"domain": "hassio", "services": hassio}],
        }

    async def get(self, path: str) -> Any:
        return self.data[path]

    async def text(self, path: str) -> str:
        return "2026-12-11 INFO start\n2026-12-11 ERROR [mqtt] password=hunter2 refused\n2026-12-11 WARNING slow"

    async def call(self, domain: str, service: str, data: dict[str, Any]) -> Any:
        self.calls.append((domain, service, data))
        if self.fail:
            raise self.fail
        return []

    async def aclose(self) -> None:
        pass


def ha_ops(tmp_path, renamed: bool = True) -> Ops:
    ops = make_ops(tmp_path)
    ops.cfg = replace(ops.cfg, ha_url="http://192.0.2.30:8123", ha_token="t", ha_vmid=101)
    ops.ha = FakeHA(renamed)  # type: ignore[assignment]
    return ops


async def tools(ops: Ops) -> set[str]:
    async with Client(build(ops)) as c:
        return {t.name for t in (await c.list_tools()).tools}


@pytest.mark.anyio
async def test_ha_tools_only_when_configured(ops, tmp_path) -> None:
    assert not any(t.startswith("ha_") for t in await tools(ops))
    assert {"ha_status", "ha_updates", "ha_core_log", "ha_update_install", "ha_restart"} <= await tools(
        ha_ops(tmp_path)
    )


@pytest.mark.anyio
async def test_ha_reads(tmp_path) -> None:
    ops = ha_ops(tmp_path)
    async with Client(build(ops)) as c:
        updates = (await c.call_tool("ha_updates", {"available_only": True})).content[0].text
        log = (await c.call_tool("ha_core_log", {"contains": "error"})).content[0].text
        status = (await c.call_tool("ha_status", {})).content[0].text
    assert "home_assistant_core_update" in updates and "mosquitto" not in updates and "light." not in updates
    assert '"backup_supported": true' in updates
    assert "[mqtt]" in log and "hunter2" not in log and "slow" not in log
    assert '"state": "RUNNING"' in status and ops.tg.asked == []


@pytest.mark.anyio
async def test_ha_update_needs_approval_and_snapshots_the_vm_first(tmp_path) -> None:
    ops = ha_ops(tmp_path)
    async with Client(build(ops)) as c:
        args = {"explanation": "actualiza Core", "reason": "security fix"}
        none = await c.call_tool("ha_update_install", {"entity_id": "update.mosquitto_broker_update", **args})
        bad = await c.call_tool("ha_update_install", {"entity_id": "light.kitchen", **args})
        res = await c.call_tool("ha_update_install", {"entity_id": "update.home_assistant_core_update", **args})
    assert none.is_error and bad.is_error and not res.is_error and ops.ha.calls == []
    a = ops.tg.asked[0]
    assert "Home Assistant · VM 101" in a.summary and "2026.11.3 → 2026.12.1" in a.summary
    assert "📸 Snapshot first: yes" in a.summary and '"backup": true' in a.summary

    ops.ha.fail = HAError("POST /api/services/update/install: RemoteProtocolError")  # Core restarts mid-call
    await ops.decide(a.id, True, "telegram:7:felipe")
    assert ops.pve.posts[0][0] == "/nodes/node1/lxc/101/snapshot"
    assert ops.ha.calls == [("update", "install", {"entity_id": "update.home_assistant_core_update", "backup": True})]
    assert ops.store.get(a.id).status == approvals.DONE and "expected" in ops.store.get(a.id).result


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("renamed", "call"),
    [
        (True, ("hassio", "app_restart", {"app": "core_mosquitto"})),
        (False, ("hassio", "addon_restart", {"addon": "core_mosquitto"})),
    ],
)
async def test_ha_app_restart_follows_the_supervisor_naming(tmp_path, renamed, call) -> None:  # fmt: skip
    ops = ha_ops(tmp_path, renamed)
    async with Client(build(ops)) as c:
        args = {"explanation": "reinicia mosquitto", "reason": "MQTT stuck"}
        assert (await c.call_tool("ha_app_restart", {"app": "../etc", **args})).is_error
        await c.call_tool("ha_app_restart", {"app": "core_mosquitto", **args})
    await ops.decide(ops.tg.asked[0].id, True, "telegram:7:felipe")
    assert ops.ha.calls == [call]


@pytest.mark.anyio
async def test_ha_failure_is_reported(tmp_path) -> None:
    ops = ha_ops(tmp_path)
    async with Client(build(ops)) as c:
        await c.call_tool(
            "ha_backup", {"explanation": "respaldo parcial", "reason": "before changes", "apps": ["a0d7b954_nodered"]}
        )
    ops.ha.fail = HAError("HTTP 500")
    a = ops.tg.asked[0]
    await ops.decide(a.id, True, "telegram:7:felipe")
    assert ops.ha.calls[0][2] == {"homeassistant": True, "apps": ["a0d7b954_nodered"]}
    assert ops.store.get(a.id).status == approvals.FAILED
