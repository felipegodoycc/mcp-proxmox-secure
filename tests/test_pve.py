import ssl

import certifi
import httpx
import pytest

from mcp_proxmox_secure.pve import PVE


@pytest.mark.anyio
async def test_put_uses_ops_token_and_encodes_config():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": None})

    pve = PVE(["https://node1:8006"], "read", "ops")
    await pve._http.aclose()
    pve._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await pve.put("/nodes/node1/lxc/104/config", memory="512")
    assert seen[0].method == "PUT"
    assert seen[0].headers["Authorization"] == "PVEAPIToken=ops"
    assert seen[0].content == b"memory=512"
    await pve.aclose()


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


def test_configured_ca_keeps_verification_without_strict_x509(monkeypatch):
    seen = {}

    def capture_client(**kwargs):
        seen.update(kwargs)
        return None

    monkeypatch.setattr(httpx, "AsyncClient", capture_client)
    PVE(["https://node1:8006"], "r", "o", verify=certifi.where())
    context = seen["verify"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert not (context.verify_flags & ssl.VERIFY_X509_STRICT)
    assert context.cert_store_stats()["x509_ca"] > 0


def test_default_and_disabled_verification_are_unchanged(monkeypatch):
    seen = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: seen.append(kwargs["verify"]))
    PVE(["https://node1:8006"], "r", "o")
    PVE(["https://node1:8006"], "r", "o", verify=False)
    assert seen == [True, False]
