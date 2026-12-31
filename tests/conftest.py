from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from mcp_proxmox_secure.approvals import Store
from mcp_proxmox_secure.config import Config, Create, Guest
from mcp_proxmox_secure.server import Audit, Ops, token_digest
from mcp_proxmox_secure.ssh import _WORD, Result

TOKEN = "test-token-for-claude-code"


class FakePVE:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def guest(self, vmid: int) -> dict[str, Any]:
        return {"vmid": vmid, "name": "n8n", "type": "lxc", "node": "node1", "status": "running"}

    async def guest_path(self, vmid: int) -> str:
        return f"/nodes/node1/lxc/{vmid}"

    async def get(self, path: str, **params: Any) -> Any:
        return [{"path": path, "password": "hunter2"}]

    async def post(self, path: str, **data: Any) -> str:
        self.posts.append((path, data))
        return "UPID:node1:0001:task"

    async def delete(self, path: str) -> str:
        return "UPID:node1:0002:task"

    async def wait_task(self, upid: str, timeout: float = 600) -> dict[str, Any]:
        return {"status": "stopped", "exitstatus": "OK"}

    async def aclose(self) -> None:
        pass


class FakeSSH:
    def __init__(self) -> None:
        self.reads: list[tuple[str, ...]] = []
        self.ops_calls: list[str] = []
        self.shell_calls: list[tuple[str, str]] = []
        self.shell_reply = Result(0, "done")
        self.node_calls: list[tuple[str, ...]] = []
        self.create_calls: list[tuple[str, ...]] = []
        self.create_reply = Result(0, "done")
        self.node_status: list[Result] = []  # replies to "status", in order

    async def read(self, host: str, *words: str) -> Result:
        if not all(_WORD.match(w) for w in words):
            raise ValueError("invalid word")
        self.reads.append(words)
        return Result(0, "ok SECRET_TOKEN=abc")

    async def ops(self, host: str, command: str, timeout: int = 1800) -> Result:
        self.ops_calls.append(command)
        return Result(0, "restarted")

    async def shell(self, host: str, command: str, timeout: int = 1800) -> Result:
        self.shell_calls.append((host, command))
        return self.shell_reply

    async def create(self, host: str, *words: str) -> Result:
        if not all(_WORD.match(w) for w in words):
            raise ValueError("invalid word")
        self.create_calls.append((host, *words))
        return self.create_reply

    async def node(self, host: str, *words: str) -> Result:
        if not all(_WORD.match(w) for w in words):
            raise ValueError("invalid word")
        self.node_calls.append((host, *words))
        if words[0] == "status" and self.node_status:
            return self.node_status.pop(0)
        return Result(0, "maintenance cycle started on node1")


class FakeTelegram:
    def __init__(self) -> None:
        self.asked: list[Any] = []
        self.notes: list[str] = []
        self.edits: list[tuple[int, str]] = []

    async def ask(self, a: Any) -> None:
        self.asked.append(a)

    async def notify(self, text: str, reply_to: int | None = None) -> None:
        self.notes.append(text)

    async def edit(self, message_id: int, text: str) -> None:
        self.edits.append((message_id, text))

    async def aclose(self) -> None:
        pass

    async def poll(self, on_decision: Any) -> None:
        await asyncio.Event().wait()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def ops(tmp_path: Path) -> Ops:
    return make_ops(tmp_path)


def make_ops(tmp_path: Path) -> Ops:
    cfg = Config(
        listen_host="127.0.0.1", listen_port=0, tls_cert=None, tls_key=None,
        clients={"claude-code": token_digest(TOKEN)},
        audit_log=tmp_path / "audit.jsonl", state_db=tmp_path / "state.db",
        pve_urls=["https://pve.invalid:8006"], pve_verify=True, pve_read_token="r", pve_ops_token="o",
        ssh_read_key="k", ssh_ops_key="k", ssh_known_hosts="kh", ssh_timeout=5,
        telegram_bot_token="t", telegram_chat_id=42, telegram_approvers=frozenset({7}),
        approval_ttl_minutes=15, snapshot_retention_days=3,
        guests={107: Guest(107, host="192.0.2.7"), 108: Guest(108)},
        ssh_node_key="nk", nodes={"node1": "192.0.2.50"}, grow_hosts={"node1": "192.0.2.50"},
        ssh_shell_key="sk", shell_hosts={"node1": "192.0.2.50"},
        create=Create("ck", storage="tank", template_storage="local", bridge="vmbr0", hosts={"node1": "192.0.2.50"}),
        ssh_pair_key="ck", pair_hosts={"node1": "192.0.2.50"},
    )  # fmt: skip
    ops = Ops(cfg, FakePVE(), FakeSSH(), Store(cfg.state_db), FakeTelegram(), Audit(cfg.audit_log))  # type: ignore[arg-type]
    ops.approval_wait_s = 0
    return ops
