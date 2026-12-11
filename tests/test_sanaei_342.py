import asyncio
import base64
import socket
from datetime import UTC
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from app.panels.base import AuthenticationFailed, PanelHealth, PanelProtocolError, TwoFactorRequired, UnsupportedCapability
from app.panels.factory import create_panel_adapter
from app.panels.sanaei_342 import Sanaei342Adapter

ROOT = "/private%20path/vpn/"
CSRF = f"{ROOT}csrf-token"
PROBE = f"{ROOT}getTwoFactorEnable"
LOGIN = f"{ROOT}login"
STATUS = f"{ROOT}panel/api/server/status"
TRAFFIC = f"{ROOT}panel/api/xray/getOutboundsTraffic"
STATUS_OBJECT = {
    "cpu": 7.5,
    "mem": {"current": 200, "total": 400},
    "xray": {"state": "running", "version": "26.6.1"},
    "panelVersion": "3.4.2",
    "uptime": 51,
}
OUTBOUND_OBJECT = [{"id": 9, "tag": "proxy", "up": 120, "down": 180, "total": 300}]


def reply(value=None, *, cookie=None, success=True):
    headers = {"set-cookie": f"3x-ui={cookie}; Path={ROOT}; Secure; HttpOnly"} if cookie else None
    return httpx.Response(200, json={"success": success, "msg": "", "obj": value}, headers=headers)


def path_of(request):
    return request.url.raw_path.decode("ascii")


def cookie_adapter(handler):
    return Sanaei342Adapter(
        f"https://panel.example:8443{ROOT}",
        SecretStr("example-user"),
        SecretStr("example-password"),
        transport=httpx.MockTransport(handler),
    )


def bearer_adapter(handler):
    return Sanaei342Adapter(
        f"https://panel.example:8443{ROOT}",
        api_token=SecretStr("example-api-token"),
        transport=httpx.MockTransport(handler),
    )


class CookieFixture:
    def __init__(self, *, requires_2fa=False):
        self.requires_2fa = requires_2fa
        self.csrf_count = 0
        self.login_count = 0
        self.active_session = None
        self.calls = []
        self.reject_login = False

    def __call__(self, request):
        path = path_of(request)
        self.calls.append(path)
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "panel.example:8443"
        assert "authorization" not in request.headers
        if path == CSRF:
            assert request.method == "GET"
            assert "cookie" not in request.headers
            self.csrf_count += 1
            self.csrf_token = base64.urlsafe_b64encode(bytes([self.csrf_count]) * 32).decode().rstrip("=")
            return reply(self.csrf_token, cookie=f"guest-{self.csrf_count}")
        if path in {PROBE, LOGIN}:
            assert request.method == "POST"
            assert request.headers["cookie"] == f"3x-ui=guest-{self.csrf_count}"
            assert request.headers["x-csrf-token"] == self.csrf_token
            if path == PROBE:
                return reply(self.requires_2fa)
            self.login_count += 1
            form = parse_qs(request.content.decode())
            assert form["username"] == ["example-user"]
            assert form["password"] == ["example-password"]
            if self.requires_2fa:
                assert form["twoFactorCode"] == ["654321"]
            else:
                assert "twoFactorCode" not in form
            if self.reject_login:
                return reply(success=False)
            self.active_session = f"auth-{self.login_count}"
            return reply(cookie=self.active_session)
        assert request.method == "GET"
        assert request.headers["x-requested-with"] == "XMLHttpRequest"
        assert "x-csrf-token" not in request.headers
        if self.active_session is None:
            return httpx.Response(401)
        assert request.headers["cookie"] == f"3x-ui={self.active_session}"
        if path == STATUS:
            return reply(STATUS_OBJECT)
        assert path == TRAFFIC
        return reply(OUTBOUND_OBJECT)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 8443))])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolver)


@pytest.mark.asyncio
async def test_cookie_login_uses_same_csrf_session_and_reads_versioned_routes():
    upstream = CookieFixture()
    async with cookie_adapter(upstream) as panel:
        (sample,) = await panel.get_outbound_traffic()
        assert sample.tag == "proxy"
        assert (sample.upload_bytes, sample.download_bytes, sample.total_bytes) == (120, 180, 300)
        assert sample.retrieved_at.tzinfo is UTC
        stats = await panel.get_server_stats()
        assert stats.panel_version == "3.4.2"
        assert await panel.get_outbounds() == ("proxy",)
    assert upstream.calls == [CSRF, PROBE, LOGIN, STATUS, TRAFFIC, STATUS, TRAFFIC]


@pytest.mark.asyncio
async def test_expired_cookie_uses_a_fresh_csrf_token_and_retries_once():
    upstream = CookieFixture()
    async with cookie_adapter(upstream) as panel:
        await panel.authenticate()
        upstream.active_session = None
        assert (await panel.get_outbound_traffic())[0].total_bytes == 300
    assert upstream.csrf_count == 2
    assert upstream.login_count == 2
    assert upstream.calls == [CSRF, PROBE, LOGIN, STATUS, TRAFFIC, CSRF, PROBE, LOGIN, STATUS, TRAFFIC]


@pytest.mark.asyncio
async def test_2fa_cookie_expiration_requires_a_new_code():
    upstream = CookieFixture(requires_2fa=True)
    async with cookie_adapter(upstream) as panel:
        with pytest.raises(TwoFactorRequired):
            await panel.authenticate()
        assert upstream.login_count == 0
        await panel.authenticate(two_factor_code=SecretStr("654321"))
        upstream.active_session = None
        with pytest.raises(TwoFactorRequired):
            await panel.get_outbound_traffic()
    assert upstream.csrf_count == 3
    assert upstream.login_count == 1


@pytest.mark.asyncio
async def test_bearer_only_uses_protected_gets_and_ignores_response_cookies():
    calls = []

    def respond(request):
        path = path_of(request)
        calls.append(path)
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer example-api-token"
        assert "cookie" not in request.headers
        assert "x-csrf-token" not in request.headers
        if path == STATUS:
            return reply(STATUS_OBJECT, cookie="unexpected-session")
        assert path == TRAFFIC
        return reply(OUTBOUND_OBJECT, cookie="another-unexpected-session")

    async with bearer_adapter(respond) as panel:
        (sample,) = await panel.get_outbound_traffic()
        assert sample.total_bytes == 300
        assert await panel.health_check() is PanelHealth.ONLINE
    assert calls == [STATUS, TRAFFIC, STATUS]


@pytest.mark.asyncio
async def test_rejected_bearer_never_falls_back_to_login():
    calls = []

    def respond(request):
        calls.append(path_of(request))
        return httpx.Response(401, text="example-api-token")

    async with bearer_adapter(respond) as panel:
        with pytest.raises(AuthenticationFailed) as failure:
            await panel.authenticate()
        assert "example-api-token" not in str(failure.value)
    assert calls == [STATUS]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "3.4.1", "dev+abcdef0123"])
async def test_valid_api_is_accepted_with_optional_runtime_version(version):
    upstream = {**STATUS_OBJECT, "panelVersion": version}
    async with bearer_adapter(lambda request: reply(upstream)) as panel:
        await panel.authenticate()
        assert (await panel.get_server_stats()).panel_version == version


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "cookie"),
    [("bad\r\nheader", "guest"), ("a" * 43, None), (None, "guest")],
)
async def test_invalid_csrf_never_sends_panel_credentials(token, cookie):
    calls = []

    def respond(request):
        calls.append(path_of(request))
        assert not request.content
        return reply(token, cookie=cookie)

    async with cookie_adapter(respond) as panel:
        with pytest.raises(PanelProtocolError):
            await panel.authenticate()
    assert calls == [CSRF]


@pytest.mark.asyncio
async def test_cookie_password_rejection_does_not_repeat_the_login():
    upstream = CookieFixture()
    upstream.reject_login = True
    async with cookie_adapter(upstream) as panel:
        assert await panel.health_check() is PanelHealth.AUTHENTICATION_FAILED
        assert await panel.health_check() is PanelHealth.AUTHENTICATION_FAILED
    assert upstream.calls == [CSRF, PROBE, LOGIN]


@pytest.mark.asyncio
async def test_factory_builds_a_v342_adapter_for_each_supported_authentication_mode():
    async with create_panel_adapter(
        "sanaei", "3.4.2", "https://panel.example", SecretStr("user"), SecretStr("password")
    ) as panel:
        assert isinstance(panel, Sanaei342Adapter)
    async with create_panel_adapter(
        "sanaei", "v3.4.2", "https://panel.example", api_token=SecretStr("example-api-token")
    ) as panel:
        assert isinstance(panel, Sanaei342Adapter)
    with pytest.raises(UnsupportedCapability):
        create_panel_adapter("sanaei", "2.9.4", "https://panel.example", api_token=SecretStr("example-api-token"))
    with pytest.raises(ValueError):
        create_panel_adapter(
            "sanaei", "3.4.2", "https://panel.example", SecretStr("user"), SecretStr("password"),
            api_token=SecretStr("example-api-token"),
        )


@pytest.mark.asyncio
async def test_patch_upgrade_keeps_verified_session_online():
    version = "3.4.2"
    calls = []

    def respond(request):
        path = path_of(request)
        calls.append(path)
        if path == TRAFFIC:
            return reply(OUTBOUND_OBJECT)
        return reply({**STATUS_OBJECT, "panelVersion": version})

    async with bearer_adapter(respond) as panel:
        await panel.authenticate()
        version = "3.4.3"
        assert await panel.health_check() is PanelHealth.ONLINE
        assert (await panel.get_outbound_traffic())[0].tag == "proxy"
    assert calls == [STATUS, STATUS, TRAFFIC]


@pytest.mark.asyncio
async def test_cookie_recovery_stops_when_renewed_session_is_also_rejected():
    upstream = CookieFixture()

    def respond(request):
        if path_of(request) == TRAFFIC:
            upstream.calls.append(TRAFFIC)
            return httpx.Response(401)
        return upstream(request)

    async with cookie_adapter(respond) as panel:
        with pytest.raises(AuthenticationFailed):
            await panel.get_outbound_traffic()
    assert upstream.calls == [CSRF, PROBE, LOGIN, STATUS, TRAFFIC, CSRF, PROBE, LOGIN, STATUS, TRAFFIC]


@pytest.mark.asyncio
async def test_payment_uses_authenticated_csrf_and_never_retries_an_ambiguous_reset():
    upstream = CookieFixture()
    resets = []

    def respond(request):
        path = path_of(request)
        if path == f"{ROOT}panel/api/server/getDb":
            assert request.headers["cookie"] == f"3x-ui={upstream.active_session}"
            raw = b"PGDMP" + bytes(100)
            return httpx.Response(200, content=raw, headers={"content-type": "application/octet-stream"})
        if path == f"{ROOT}panel/api/xray/resetOutboundsTraffic":
            assert request.method == "POST"
            assert request.headers["x-csrf-token"] == upstream.csrf_token
            resets.append(parse_qs(request.content.decode()))
            return httpx.Response(401)
        return upstream(request)

    async with cookie_adapter(respond) as panel:
        assert (await panel.download_backup())[1] == "dump"
        with pytest.raises(AuthenticationFailed):
            await panel.reset_payment_counter("proxy")
    assert resets == [{"tag": ["proxy"]}]
    assert upstream.login_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["3", "3.0.0", "v3.4.1", "3.8.10"])
async def test_factory_uses_major_version_for_sanaei_3(version):
    async with create_panel_adapter(
        "sanaei", version, "https://panel.example", SecretStr("example-user"), SecretStr("example-password"),
    ) as panel:
        assert isinstance(panel, Sanaei342Adapter)


@pytest.mark.asyncio
async def test_early_sanaei_v3_uses_the_verified_legacy_outbound_routes_for_read_and_reset():
    upstream = CookieFixture()
    calls = []
    legacy_traffic = f"{ROOT}panel/xray/getOutboundsTraffic"
    legacy_reset = f"{ROOT}panel/xray/resetOutboundsTraffic"

    def respond(request):
        path = path_of(request)
        calls.append((request.method, path))
        if path == TRAFFIC:
            return httpx.Response(404)
        if path == legacy_traffic:
            return reply(OUTBOUND_OBJECT)
        if path == legacy_reset:
            assert request.headers["x-csrf-token"] == upstream.csrf_token
            assert parse_qs(request.content.decode()) == {"tag": ["proxy"]}
            return reply()
        if path == STATUS:
            return reply({**STATUS_OBJECT, "panelVersion": "3.2.0"})
        return upstream(request)

    async with cookie_adapter(respond) as panel:
        await panel.reset_payment_counter("proxy")
        assert (await panel.get_outbound_traffic())[0].tag == "proxy"
    assert calls[-4:] == [
        ("GET", TRAFFIC), ("GET", legacy_traffic), ("POST", legacy_reset), ("GET", legacy_traffic),
    ]
