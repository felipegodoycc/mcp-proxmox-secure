"""Runs commands on guests through the system OpenSSH client.

Two identities: the read key, pinned on the guest to mcp-guest-read, and the
ops key, pinned to mcp-guest-ops and used only for approved actions. An optional
third, the node key, is pinned on the Proxmox nodes to mcp-node-ops, and an
optional fourth, the create key, to mcp-create-ops. The optional shell key runs
any command as root on the nodes and, like the ops key, only approved ones.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

# Every word sent to the read dispatcher must match this, so joining words with
# spaces is unambiguous on the other side. The dispatcher validates again.
_WORD = re.compile(r"^[A-Za-z0-9@_.:/-]{1,256}$")


@dataclass(frozen=True)
class Result:
    exit_code: int
    output: str


class SSH:
    def __init__(self, read_key: str, ops_key: str, known_hosts: str, timeout: int,
                 node_key: str | None = None, create_key: str | None = None,
                 shell_key: str | None = None) -> None:  # fmt: skip
        self._node_key = node_key
        self._create_key = create_key
        self._shell_key = shell_key
        self._read_key = read_key
        self._ops_key = ops_key
        self._known_hosts = known_hosts
        self.timeout = timeout

    def _argv(self, key: str, user: str, host: str, remote: str) -> list[str]:
        return [
            "ssh", "-i", key, "-l", user,
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self._known_hosts}",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            "--", host, remote,
        ]  # fmt: skip

    async def _run(self, argv: list[str], timeout: int) -> Result:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return Result(124, f"timed out after {timeout}s")
        return Result(proc.returncode or 0, out.decode(errors="replace"))

    async def read(self, host: str, *words: str) -> Result:
        for w in words:
            if not _WORD.match(w):
                raise ValueError(f"refusing to send {w!r} to the read dispatcher")
        return await self._run(self._argv(self._read_key, "mcp-read", host, " ".join(words)), self.timeout)

    async def node(self, host: str, *words: str) -> Result:
        """A verb of mcp-node-ops on a Proxmox node; the node's authorized_keys forces that command."""
        if self._node_key is None:
            raise ValueError("no node key is configured ([nodes] or [grow] ssh_key)")
        for w in words:
            if not _WORD.match(w):
                raise ValueError(f"refusing to send {w!r} to the node dispatcher")
        return await self._run(self._argv(self._node_key, "root", host, " ".join(words)), self.timeout)

    async def create(self, host: str, *words: str) -> Result:
        """A verb of mcp-create-ops on a Proxmox node; pairing may install packages, so it gets more time."""
        if self._create_key is None:
            raise ValueError("LXC creation and pairing are not configured ([create] or [pair] ssh_key)")
        for w in words:
            if not _WORD.match(w):
                raise ValueError(f"refusing to send {w!r} to the node dispatcher")
        return await self._run(self._argv(self._create_key, "root", host, " ".join(words)), 900)

    async def shell(self, host: str, command: str, timeout: int = 1800) -> Result:
        """An approved command, as root on a Proxmox node."""
        if self._shell_key is None:
            raise ValueError("commands on the nodes are not configured ([shell] ssh_key)")
        return await self._run(self._argv(self._shell_key, "root", host, command), timeout)

    async def ops(self, host: str, command: str, timeout: int = 1800) -> Result:
        return await self._run(self._argv(self._ops_key, "mcp-ops", host, command), timeout)
