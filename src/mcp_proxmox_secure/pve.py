"""Minimal async client for the Proxmox VE REST API, authenticated by API token."""

from __future__ import annotations

import asyncio
import ssl
import time
from typing import Any
from urllib.parse import quote

import httpx


class PVEError(Exception):
    pass


class PVE:
    def __init__(
        self, urls: list[str], read_token: str, ops_token: str, verify: str | bool | ssl.SSLContext = True
    ) -> None:
        # one URL per cluster node: if a node is down, use the next one
        self._urls = [f"{u.rstrip('/')}/api2/json" for u in urls]
        if isinstance(verify, str):
            # Older Proxmox cluster CAs lack keyUsage. Python 3.13 enables
            # X509_STRICT by default; keep certificate and hostname verification.
            tls = ssl.create_default_context(cafile=verify)
            tls.verify_flags &= ~ssl.VERIFY_X509_STRICT
            verify = tls
        self._http = httpx.AsyncClient(verify=verify, timeout=httpx.Timeout(30, connect=5))
        self._read = {"Authorization": f"PVEAPIToken={read_token}"}
        self._ops = {"Authorization": f"PVEAPIToken={ops_token}"}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, ops: bool, **kw: Any) -> Any:
        headers = self._ops if ops else self._read
        for i, base in enumerate(self._urls):
            try:
                resp = await self._http.request(method, base + path, headers=headers, **kw)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # only failures before the request was sent: retrying them cannot run an action twice
                if i == len(self._urls) - 1:
                    raise
        if i:  # try the node that answered first next time
            self._urls.insert(0, self._urls.pop(i))
        if resp.status_code >= 400:
            raise PVEError(f"{method} {path}: HTTP {resp.status_code} {resp.reason_phrase} {resp.text[:300]}")
        return resp.json().get("data")

    async def get(self, path: str, /, ops: bool = False, **params: Any) -> Any:
        return await self._call("GET", path, ops=ops, params=params or None)

    async def post(self, path: str, **data: Any) -> Any:
        return await self._call("POST", path, ops=True, data=data or None)

    async def put(self, path: str, **data: Any) -> Any:
        return await self._call("PUT", path, ops=True, data=data or None)

    async def delete(self, path: str) -> Any:
        return await self._call("DELETE", path, ops=True)

    async def guest(self, vmid: int) -> dict[str, Any]:
        """Return the cluster resource entry (node, type, name, status...) for a VMID."""
        for r in await self.get("/cluster/resources", type="vm"):
            if r.get("vmid") == vmid:
                return r
        raise PVEError(f"guest {vmid} not found in the cluster")

    async def guest_path(self, vmid: int) -> str:
        g = await self.guest(vmid)
        return f"/nodes/{g['node']}/{g['type']}/{vmid}"

    async def wait_task(self, upid: str, timeout: float = 600) -> dict[str, Any]:
        """Wait for a task to finish; return its final status (exitstatus 'OK' on success)."""
        node = upid.split(":")[1]
        deadline = time.monotonic() + timeout
        while True:
            status = await self.get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/status")
            if status.get("status") == "stopped":
                return status
            if time.monotonic() > deadline:
                raise PVEError(f"task {upid} still running after {timeout:.0f}s")
            await asyncio.sleep(2)
