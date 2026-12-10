import httpx
import pytest

from mcp_proxmox_secure.pve import PVE


@pytest.mark.anyio
async def test_fails_over_to_the_next_node_and_remembers_it():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "node1":
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"data": "ok"})

    pve = PVE(["https://node1:8006", "https://node2:8006"], "r", "o")
    pve._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await pve.get("/version") == "ok"
    assert await pve.post("/nodes/x/qemu/1/status/start") == "ok"
    assert seen == ["node1", "node2", "node2"]


@pytest.mark.anyio
async def test_does_not_retry_once_the_request_was_sent():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        raise httpx.ReadTimeout("slow", request=request)

    pve = PVE(["https://node1:8006", "https://node2:8006"], "r", "o")
    pve._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.ReadTimeout):
        await pve.post("/nodes/x/qemu/1/status/reboot")
    assert seen == ["node1"]
