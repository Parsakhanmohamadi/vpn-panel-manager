import asyncio
import socket
import ssl
from unittest.mock import AsyncMock

import httpx
import pytest

from app.panels.base import UnsafePanelAddress
from app.panels.transport import PanelTransport


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "100.100.100.200", "[fd00:ec2::254]", "[fec0::1]", "[::ffff:127.0.0.1]"])
async def test_special_use_destinations_are_never_sent(host):
    read = AsyncMock()
    transport = PanelTransport(
        origin=httpx.URL(f"https://{host}/"),
        timeout=1,
        allowed_private_networks=("fd00::/8",),
        transport=httpx.MockTransport(read),
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(UnsafePanelAddress):
            await client.get(f"https://{host}/")
    read.assert_not_called()


@pytest.mark.asyncio
async def test_private_destination_requires_explicit_matching_network():
    read = AsyncMock(return_value=httpx.Response(200))
    origin = httpx.URL("https://192.168.9.10/test")
    transport = PanelTransport(origin=origin, timeout=1, transport=httpx.MockTransport(read))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(UnsafePanelAddress):
            await client.get("https://192.168.9.10/test")
    read.assert_not_called()

    transport = PanelTransport(
        origin=origin,
        timeout=1,
        allowed_private_networks=("192.168.9.10/32",),
        transport=httpx.MockTransport(read),
    )
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.get("https://192.168.9.10/test")).status_code == 200
        with pytest.raises(UnsafePanelAddress):
            await client.get("https://192.168.9.11/test")
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_dns_results_are_validated_before_the_transport_is_called(monkeypatch):
    read = AsyncMock(return_value=httpx.Response(200))
    public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 443))
    resolver = AsyncMock(side_effect=[[public], [public, private]])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolver)
    client_transport = PanelTransport(
        origin=httpx.URL("https://panel.example/"), timeout=1, transport=httpx.MockTransport(read)
    )
    async with httpx.AsyncClient(transport=client_transport) as client:
        await client.get("https://panel.example/")
        with pytest.raises(UnsafePanelAddress):
            await client.get("https://another-panel.example/")
        with pytest.raises(UnsafePanelAddress):
            await client.get("https://panel.example/")
    read.assert_awaited_once()
    request = read.await_args.args[0]
    assert request.url.host == "8.8.8.8"
    assert request.headers["host"] == "panel.example"
    assert request.extensions["sni_hostname"] == "panel.example"


def test_custom_ca_is_used_with_tls_verification(monkeypatch, tmp_path):
    ca = tmp_path / "panel.pem"
    received = {}

    def set_context(*, cafile):
        received["file"] = cafile
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def set_transport(*, verify, trust_env):
        assert verify.check_hostname
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert not trust_env
        return httpx.MockTransport(lambda request: httpx.Response(200))

    monkeypatch.setattr(ssl, "create_default_context", set_context)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", set_transport)
    PanelTransport(origin=httpx.URL("https://panel.example/"), timeout=1, ca_file=ca)
    assert received["file"] == str(ca)
