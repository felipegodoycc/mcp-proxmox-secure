"""lxc_* tools: what they ask Proxmox for, and what they refuse."""

import dataclasses
import json

import pytest
from conftest import make_ops
from mcp import Client

from mcp_proxmox_secure import approvals
from mcp_proxmox_secure.pve import PVEError
from mcp_proxmox_secure.server import build
from mcp_proxmox_secure.ssh import Result

TPL = "debian-13-standard_13.1-2_amd64.tar.zst"
OTHER = "debian-12-standard_12.12-1_amd64.tar.zst"
WHY = {"explanation": "Creates a container for Docker", "reason": "new Docker host"}
# the use case the feature was designed for: Debian 13 for Docker
DOCKER = {
    **{"node": "node1", "vmid": 120, "hostname": "docker", "template": TPL, "cores": 4, "memory": 3072, "swap": 512},
    **{"disk": 20, "timezone": "Europe/Madrid", "onboot": True, "nesting": True, "keyctl": True, **WHY},
}


@pytest.fixture
def lxc(ops):
    async def get(path, **params):
        if path == "/cluster/nextid":
            if params.get("vmid") == 107:
                raise PVEError("guest ID 107 is already in use")
            return str(params.get("vmid", 120))
        return {
            "/nodes/node1/storage/local/content": [{"volid": f"local:vztmpl/{TPL}"}, {"volid": "local:iso/x.iso"}],
            "/nodes/node1/aplinfo": [
                {"template": TPL, "section": "system"},
                {"template": OTHER, "section": "system", "location": "http://example.invalid/t"},
                {"template": "app_1_amd64.tar.gz", "section": "turnkeylinux"},
            ],
            "/nodes/node1/storage": [{"storage": "tank", "active": 1, "avail": 50 * 1024**3}],
            "/cluster/resources": [{"vmid": 107, "name": "n8n"}],
            "/nodes/node1/lxc/120/config": {"unprivileged": 1},
            "/nodes/node1/lxc/130/config": {},
        }[path]

    ops.pve.get = get
    ops.cfg = dataclasses.replace(ops.cfg, pair_hosts={})  # LXC creation alone
    return ops


async def approve(ops):
    a = ops.tg.asked[-1]
    await ops.decide(a.id, True, "telegram:7")
    return ops.store.get(a.id)


@pytest.mark.anyio
async def test_docker_container_end_to_end(lxc, tmp_path) -> None:
    async with Client(build(lxc)) as c:
        options = json.loads((await c.call_tool("lxc_create_options", {"node": "node1"})).content[0].text)
        assert options == {
            "next_free_vmid": 120,
            "disk_storage": "tank (50.0 GiB free)",
            "bridge": "vmbr0",
            "templates_downloaded": [TPL],
            "templates_available": [OTHER],
        }

        r = await c.call_tool("lxc_create", DOCKER)
        assert not r.is_error, r.content[0].text
        assert lxc.pve.posts == [] and lxc.ssh.create_calls == []  # nothing before approval
        want = {
            **{"vmid": 120, "hostname": "docker", "ostemplate": f"local:vztmpl/{TPL}", "unprivileged": 1},
            **{"pool": "mcp-created", "cores": 4, "memory": 3072, "swap": 512, "rootfs": "tank:20"},
            **{"net0": "name=eth0,bridge=vmbr0,ip=dhcp", "timezone": "Europe/Madrid", "onboot": 1},
            "features": "nesting=1",  # keyctl is refused to API tokens: the node script sets it
        }
        shown = json.loads(lxc.tg.asked[-1].summary.split("<pre>")[1].split("</pre>")[0])
        assert shown == {**want, "keyctl": 1, "start": 1}  # the approver sees every parameter

        a = await approve(lxc)
        assert a.status == approvals.DONE, a.result
        assert lxc.pve.posts == [("/nodes/node1/lxc", want), ("/nodes/node1/lxc/120/status/start", {})]
        assert lxc.ssh.create_calls == [("192.0.2.50", "keyctl", "120")]

        async def guest(vmid):
            return {"vmid": vmid, "name": "docker", "type": "lxc", "node": "node1", "status": "running",
                    "pool": "mcp-created"}  # fmt: skip

        lxc.pve.guest = guest
        assert (await c.call_tool("guest_services", {"vmid": 120})).is_error  # not paired yet
        assert not (await c.call_tool("lxc_pair", {"vmid": 120, "access": "ops", **WHY})).is_error
        key = "ssh-ed25519 " + "A" * 68
        lxc.ssh.create_reply = Result(0, f"some apt output\npaired 192.0.2.120 {key}\n")
        a = await approve(lxc)
        assert a.status == approvals.DONE, a.result
        assert lxc.ssh.create_calls[-1] == ("192.0.2.50", "pair", "120", "ops")
        assert not (await c.call_tool("guest_services", {"vmid": 120})).is_error
        assert (tmp_path / "paired-known-hosts").read_text() == f"192.0.2.120 {key}\n"

    assert make_ops(tmp_path).host(120) == "192.0.2.120"  # survives a restart


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"vmid": 107}, "configuration"),  # paired by the installer
        ({"hostname": "n8n"}, "already exists"),
        ({"hostname": "a,b"}, "hostname"),
        ({"template": OTHER}, "lxc_template_download"),
        ({"template": "../../x.tar.gz"}, "template"),
        ({"node": "node2"}, "not set up"),
        ({"ip": "192.0.2.9"}, "prefix"),
        ({"ip": "192.0.2.0/24"}, "host address"),
        ({"ip": "dhcp,hwaddr=1"}, "invalid address"),
        ({"ip": "192.0.2.9/24", "gateway": "198.51.100.1"}, "gateway"),
        ({"ip": "192.0.2.9/24", "gateway": "192.0.2.255"}, "gateway"),
        ({"gateway": "192.0.2.1"}, "static"),
        ({"timezone": "../etc"}, "timezone"),
        ({"cores": 0}, "cores"),
        ({"disk": 0}, "disk"),
    ],
)
async def test_create_refuses_bad_requests(lxc, change, error) -> None:
    async with Client(build(lxc)) as c:
        r = await c.call_tool("lxc_create", {**DOCKER, **change})
    assert r.is_error and error in r.content[0].text
    assert lxc.tg.asked == []


@pytest.mark.anyio
async def test_vmid_in_use_is_refused_and_a_static_address_is_sent(lxc) -> None:
    lxc.static_guests = frozenset()
    async with Client(build(lxc)) as c:
        r = await c.call_tool("lxc_create", {**DOCKER, "vmid": 107})
        assert r.is_error and "already in use" in r.content[0].text
        static = {"ip": "192.0.2.9/24", "gateway": "192.0.2.1", "keyctl": False, "nesting": False, "start": False}
        assert not (await c.call_tool("lxc_create", {**DOCKER, **static})).is_error
    await approve(lxc)
    ((_, data),) = lxc.pve.posts  # not started
    assert data["net0"] == "name=eth0,bridge=vmbr0,ip=192.0.2.9/24,gw=192.0.2.1" and "features" not in data
    assert not {"force", "restore"} & set(data) and lxc.ssh.create_calls == []


@pytest.mark.anyio
async def test_a_failed_step_after_creation_says_the_container_exists(lxc) -> None:
    lxc.ssh.create_reply = Result(2, "boom")
    async with Client(build(lxc)) as c:
        await c.call_tool("lxc_create", DOCKER)
    a = await approve(lxc)
    assert a.status == approvals.FAILED
    assert "do not create it again" in a.result and "pct set 120 --features nesting=1,keyctl=1" in a.result
    assert len(lxc.pve.posts) == 1  # not started without keyctl


@pytest.mark.anyio
async def test_a_failed_create_task_is_a_failure(lxc) -> None:
    async def wait_task(upid, timeout=0):
        return {"status": "stopped", "exitstatus": "no space left"}

    lxc.pve.wait_task = wait_task
    async with Client(build(lxc)) as c:
        await c.call_tool("lxc_create", DOCKER)
    a = await approve(lxc)
    assert a.status == approvals.FAILED and "no space left" in a.result and lxc.ssh.create_calls == []


@pytest.mark.anyio
async def test_template_download(lxc) -> None:
    async with Client(build(lxc)) as c:
        for bad in (TPL, "app_1_amd64.tar.gz", "unknown.tar.gz"):  # present, third party, not in the index
            assert (await c.call_tool("lxc_template_download", {"node": "node1", "template": bad, **WHY})).is_error
        assert not (await c.call_tool("lxc_template_download", {"node": "node1", "template": OTHER, **WHY})).is_error
    assert "http://example.invalid/t" in lxc.tg.asked[-1].summary
    assert (await approve(lxc)).status == approvals.DONE
    assert lxc.pve.posts == [("/nodes/node1/aplinfo", {"storage": "local", "template": OTHER})]


@pytest.mark.anyio
async def test_pair_only_takes_containers_of_the_pool(lxc) -> None:
    guest = {"vmid": 120, "type": "lxc", "node": "node1", "status": "running", "pool": "mcp-created"}

    async def get_guest(vmid):
        return guest

    lxc.pve.guest = get_guest
    args = {"vmid": 120, "access": "read", **WHY}
    async with Client(build(lxc)) as c:
        for change in ({"pool": "other"}, {"pool": None}, {"type": "qemu"}, {"status": "stopped"}, {"node": "node2"}):
            original = dict(guest)
            guest.update(change)
            assert (await c.call_tool("lxc_pair", args)).is_error, change
            guest.update(original)
        assert (await c.call_tool("lxc_pair", {**args, "vmid": 107})).is_error  # paired by the installer
        assert (await c.call_tool("lxc_pair", {**args, "access": "root"})).is_error
        key = "ssh-ed25519 " + "A" * 68
        for reply in (
            f"paired 192.0.2.7 {key}",
            f"paired 192.0.2.50 {key}",
            f"paired x {key}",
            "paired 192.0.2.9 k",
            "",
        ):
            await c.call_tool("lxc_pair", args)  # another guest's address, a node's, and malformed answers
            lxc.ssh.create_reply = Result(0, reply)
            assert (await approve(lxc)).status == approvals.FAILED, reply
    assert 120 not in lxc.cfg.guests


@pytest.mark.anyio
async def test_pair_without_the_commands_permission_is_read_only(lxc) -> None:
    async def guest(vmid):
        return {"vmid": 120, "type": "lxc", "node": "node1", "status": "running", "pool": "mcp-created"}

    lxc.pve.guest = guest
    object.__setattr__(lxc.cfg, "permissions", frozenset())
    async with Client(build(lxc)) as c:
        r = await c.call_tool("lxc_pair", {"vmid": 120, "access": "ops", **WHY})
        assert r.is_error and "commands" in r.content[0].text
        assert not (await c.call_tool("lxc_pair", {"vmid": 120, "access": "read", **WHY})).is_error


@pytest.mark.anyio
async def test_tools_are_absent_unless_configured(ops) -> None:
    for pair_hosts, want in (({}, []), (ops.cfg.pair_hosts, ["lxc_pair"])):
        ops.cfg = dataclasses.replace(ops.cfg, create=None, pair_hosts=pair_hosts)
        async with Client(build(ops)) as c:
            assert [t.name for t in (await c.list_tools()).tools if t.name.startswith("lxc_")] == want


@pytest.mark.anyio
async def test_pair_guests_takes_any_unprivileged_container(lxc) -> None:
    lxc.cfg = dataclasses.replace(lxc.cfg, create=None, pair_hosts={"node1": "192.0.2.50"})
    guest = {"type": "lxc", "node": "node1", "status": "running"}

    async def get_guest(vmid):
        return {"vmid": vmid, **guest}

    lxc.pve.guest = get_guest
    args = {"vmid": 120, "access": "read", **WHY}
    async with Client(build(lxc)) as c:
        for change in ({"type": "qemu"}, {"status": "stopped"}, {"node": "node2"}):
            original = dict(guest)
            guest.update(change)
            assert (await c.call_tool("lxc_pair", args)).is_error, change
            guest.update(original)
        r = await c.call_tool("lxc_pair", {**args, "vmid": 130})
        assert r.is_error and "privileged" in r.content[0].text
        assert lxc.tg.asked == []

        assert not (await c.call_tool("lxc_pair", args)).is_error
        assert "NOT created by this server" in lxc.tg.asked[-1].summary
        lxc.ssh.create_reply = Result(0, "paired 192.0.2.120 ssh-ed25519 " + "A" * 68)
        assert (await approve(lxc)).status == approvals.DONE
        assert lxc.ssh.create_calls == [("192.0.2.50", "pair", "120", "read")]

        # the permission is taken away between the request and the approval
        await c.call_tool("lxc_pair", args)
        lxc.cfg = dataclasses.replace(lxc.cfg, pair_hosts={})
        a = await approve(lxc)
        assert a.status == approvals.FAILED and len(lxc.ssh.create_calls) == 1
