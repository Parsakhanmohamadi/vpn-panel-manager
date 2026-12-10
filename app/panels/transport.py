import asyncio
import socket
import ssl
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from pathlib import Path

import httpx

from app.panels.base import UnsafePanelAddress

Address = IPv4Address | IPv6Address
_PRIVATE_RANGES = tuple(
    ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_BLOCKED_V6_RANGES = tuple(
    ip_network(value)
    for value in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "fd00:ec2::254/128", "fd20:ce::254/128")
)


class PanelTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        *,
        origin: httpx.URL,
        timeout: float,
        allowed_private_networks: Sequence[str] = (),
        ca_file: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.origin = (origin.scheme, origin.raw_host, origin.port)
        self.timeout = timeout
        self.private_networks = tuple(ip_network(value) for value in allowed_private_networks)
        for network in self.private_networks:
            if not any(network.version == block.version and network.subnet_of(block) for block in _PRIVATE_RANGES):
                raise ValueError("Private panel networks must be within RFC 1918 or IPv6 ULA ranges")
        tls = ssl.create_default_context(cafile=str(ca_file) if ca_file is not None else None)
        self.transport = transport if transport is not None else httpx.AsyncHTTPTransport(verify=tls, trust_env=False)

    def _allowed(self, address: Address) -> bool:
        if isinstance(address, IPv6Address) and (
            address.scope_id is not None
            or address.is_site_local
            or any(address in network for network in _BLOCKED_V6_RANGES)
        ):
            return False
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or address.is_reserved
        ):
            return False
        return address.is_global or any(address in network for network in self.private_networks)

    async def _resolve(self, host: str, port: int) -> tuple[Address, ...]:
        try:
            addresses = (ip_address(host),)
        except ValueError:
            try:
                records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError:
                raise httpx.ConnectError("Panel host could not be resolved") from None
            addresses = tuple(ip_address(record[4][0]) for record in records if record[4])
        normalized = tuple(dict.fromkeys(
            (address.ipv4_mapped or address) if isinstance(address, IPv6Address) else address
            for address in addresses
        ))
        if not normalized or any(not self._allowed(address) for address in normalized):
            raise UnsafePanelAddress("مقصد پنل طبق تنظیمات شبکه مجاز نیست.")
        return normalized

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (request.url.scheme, request.url.raw_host, request.url.port) != self.origin:
            raise UnsafePanelAddress("درخواست خارج از مقصد تنظیم‌شدهٔ پنل مسدود شد.")
        host = request.url.raw_host.decode("ascii")
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            async with asyncio.timeout(self.timeout):
                addresses = await self._resolve(host, port)
                for address in addresses:
                    pinned = httpx.Request(
                        request.method,
                        request.url.copy_with(host=str(address)),
                        headers=request.headers,
                        stream=request.stream,
                        extensions={**request.extensions, "sni_hostname": host},
                    )
                    try:
                        return await self.transport.handle_async_request(pinned)
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if address == addresses[-1]:
                            raise
        except TimeoutError:
            raise httpx.ConnectTimeout("Panel connection timed out") from None
        raise AssertionError("A validated destination is required")

    async def aclose(self) -> None:
        await self.transport.aclose()
