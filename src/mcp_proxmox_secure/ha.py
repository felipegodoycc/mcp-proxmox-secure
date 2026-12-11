"""Minimal async client for the Home Assistant REST API (long-lived access token).

Used for Home Assistant OS, which has no SSH a read-only user could be confined to.
"""

from __future__ import annotations

from typing import Any

import httpx


class HAError(Exception):
    pass


class HA:
    def __init__(self, url: str, token: str, verify: str | bool = True) -> None:
        self.url = url.rstrip("/")
        # Actions such as update.install return only when the update is finished: allow a long read.
        self._http = httpx.AsyncClient(
            verify=verify,
            timeout=httpx.Timeout(30, connect=5, read=1800),
            headers={"Authorization": f"Bearer {token}"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, self.url + path, **kw)
        except httpx.HTTPError as e:
            raise HAError(f"{method} {path}: {type(e).__name__}: {e}") from e
        if resp.status_code >= 400:
            raise HAError(f"{method} {path}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp

    async def get(self, path: str) -> Any:
        return (await self._call("GET", path)).json()

    async def text(self, path: str, headers: dict[str, str] | None = None) -> str:
        return (await self._call("GET", path, headers=headers)).text

    async def call(self, domain: str, service: str, data: dict[str, Any]) -> Any:
        return (await self._call("POST", f"/api/services/{domain}/{service}", json=data)).json()
