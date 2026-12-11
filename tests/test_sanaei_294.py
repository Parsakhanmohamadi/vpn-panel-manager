import asyncio
import socket
from datetime import UTC
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from app.panels.base import (
    AuthenticationFailed,
    PanelHealth,
    PanelProtocolError,
    TrafficUnavailable,
    TwoFactorRequired,
    UnsupportedCapability,
)
from app.panels.factory import create_panel_adapter
from app.panels.sanaei_294 import Sanaei294Adapter

ROOT = "/a%20b/custom"
PROBE = f"{ROOT}/getTwoFactorEnable"
LOGIN = f"{ROOT}/login"
STATUS = f"{ROOT}/panel/api/server/status"
TRAFFIC = f"{ROOT}/panel/xray/getOutboundsTraffic"
STATUS_OBJECT = {"cpu": 12.5, "mem": {"current": 128, "total": 256}, "xray": {"state": "running"}, "uptime": 73}
OUTBOUND_OBJECT = [{"id": 1, "tag": "proxy", "up": 100, "down": 200, "total": 300}]


def reply(value=None, *, success=True, headers=None):
    return httpx.Response(200, json={"success": success, "msg": "", "obj": value}, headers=headers)


def adapter(handler):
    return Sanaei294Adapter(
        f"https://panel.example:8443{ROOT}",
        SecretStr("example-user"),
        SecretStr("example-password"),
        transport=httpx.MockTransport(handler),
    )


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 8443))])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolver)


@pytest.mark.asyncio
async def test_authentication_stats_and_outbounds_preserve_base_and_reuse_session():
    paths = []

    def respond(request):
        path = request.url.raw_path.decode("ascii")
        paths.append(path)
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "panel.example:8443"
        assert request.extensions["sni_hostname"] == "panel.example"
        assert request.headers["x-requested-with"] == "XMLHttpRequest"
        if path == PROBE:
            assert request.method == "POST"
            return reply(False)
        if path == LOGIN:
            assert request.method == "POST"
            assert parse_qs(request.content.decode()) == {
                "username": ["example-user"],
                "password": ["example-password"],
            }
            return reply(headers={"set-cookie": f"3x-ui=safe-session; Path={ROOT}/; Secure; HttpOnly"})
        assert request.method == "GET"
        assert request.headers["cookie"] == "3x-ui=safe-session"
        if path == STATUS:
            return reply(STATUS_OBJECT)
        assert path == TRAFFIC
        return reply(OUTBOUND_OBJECT)

    async with adapter(respond) as panel:
        await panel.authenticate()
        assert await panel.health_check() is PanelHealth.ONLINE
        stats = await panel.get_server_stats()
        assert stats.cpu_percent == 12.5
        assert stats.xray_state == "running"
        (sample,) = await panel.get_outbound_traffic()
        assert (sample.tag, sample.total_bytes) == ("proxy", 300)
        assert sample.retrieved_at.tzinfo is UTC
        assert await panel.get_outbounds() == ("proxy",)
        with pytest.raises(UnsupportedCapability):
            await panel.get_users()

    assert paths == [PROBE, LOGIN, STATUS, STATUS, STATUS, TRAFFIC, TRAFFIC]


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_path", [STATUS, TRAFFIC])
async def test_session_expiration_reauthenticates_once(expired_path):
    logins = 0

    def respond(request):
        nonlocal logins
        path = request.url.raw_path.decode("ascii")
        if path == PROBE:
            return reply(False)
        if path == LOGIN:
            logins += 1
            return reply(headers={"set-cookie": f"3x-ui=session-{logins}; Path={ROOT}/"})
        if path == expired_path and logins == 1 and not verifying:
            return httpx.Response(404 if expired_path == STATUS else 401)
        assert request.headers["cookie"] == f"3x-ui=session-{logins}"
        return reply(STATUS_OBJECT if path == STATUS else OUTBOUND_OBJECT)

    verifying = True
    async with adapter(respond) as panel:
        await panel.authenticate()
        verifying = False
        if expired_path == STATUS:
            assert (await panel.get_server_stats()).uptime_seconds == 73
        else:
            assert (await panel.get_outbound_traffic())[0].total_bytes == 300
    assert logins == 2


@pytest.mark.asyncio
async def test_rejected_password_is_not_retried_or_exposed():
    paths = []

    def respond(request):
        path = request.url.raw_path.decode("ascii")
        paths.append(path)
        if path == PROBE:
            return reply(False)
        return httpx.Response(200, json={"success": False, "msg": "example-password", "obj": None})

    async with adapter(respond) as panel:
        with pytest.raises(AuthenticationFailed) as failure:
            await panel.authenticate()
        assert "example-password" not in str(failure.value)
        assert await panel.health_check() is PanelHealth.AUTHENTICATION_FAILED
    assert paths == [PROBE, LOGIN]


@pytest.mark.asyncio
async def test_two_factor_code_is_required_and_not_reused():
    logins = 0
    expired = False

    def respond(request):
        nonlocal logins
        match request.url.raw_path.decode("ascii"):
            case path if path == PROBE:
                return reply(True)
            case path if path == LOGIN:
                logins += 1
                assert parse_qs(request.content.decode())["twoFactorCode"] == ["123456"]
                return reply(headers={"set-cookie": f"3x-ui=session; Path={ROOT}/"})
            case path if path == STATUS:
                return httpx.Response(404) if expired else reply(STATUS_OBJECT)
        pytest.fail("Unexpected path")

    async with adapter(respond) as panel:
        with pytest.raises(TwoFactorRequired):
            await panel.authenticate()
        await panel.authenticate(two_factor_code=SecretStr("123456"))
        expired = True
        with pytest.raises(TwoFactorRequired):
            await panel.get_server_stats()
    assert logins == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "error"),
    [
        (None, TrafficUnavailable),
        ([], TrafficUnavailable),
        ([{"tag": "proxy", "up": 1, "down": 2, "total": 9}], PanelProtocolError),
        ([{"tag": "proxy", "up": -1, "down": 1}], PanelProtocolError),
        ([{"tag": "proxy", "up": True, "down": 1}], PanelProtocolError),
        (OUTBOUND_OBJECT * 2, PanelProtocolError),
    ],
)
async def test_missing_or_invalid_traffic_is_not_reported_as_zero(response, error):
    def respond(request):
        match request.url.raw_path.decode("ascii"):
            case path if path == PROBE:
                return reply(False)
            case path if path == LOGIN:
                return reply(headers={"set-cookie": f"3x-ui=session; Path={ROOT}/"})
            case path if path == STATUS:
                return reply(STATUS_OBJECT)
        return reply(response)

    async with adapter(respond) as panel:
        with pytest.raises(error):
            await panel.get_outbound_traffic()


@pytest.mark.asyncio
async def test_missing_total_uses_directional_counters_and_keeps_real_zero():
    def respond(request):
        match request.url.raw_path.decode("ascii"):
            case path if path == PROBE:
                return reply(False)
            case path if path == LOGIN:
                return reply(headers={"set-cookie": f"3x-ui=session; Path={ROOT}/"})
            case path if path == STATUS:
                return reply(STATUS_OBJECT)
        return reply([{"tag": "idle", "up": 0, "down": 0}, {"tag": "other", "up": 2, "down": 3}])

    async with adapter(respond) as panel:
        assert [sample.total_bytes for sample in await panel.get_outbound_traffic()] == [0, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "health"),
    [
        (httpx.ReadTimeout("raw URL"), PanelHealth.TIMEOUT),
        (httpx.ConnectError("raw URL"), PanelHealth.OFFLINE),
        (httpx.Response(200, text="<html>login</html>"), PanelHealth.UNKNOWN),
        (httpx.Response(307, headers={"location": "https://another.example/"}), PanelHealth.UNKNOWN),
    ],
)
async def test_status_classifies_errors_and_does_not_follow_redirects(effect, health):
    calls = []

    def respond(request):
        calls.append(request)
        if isinstance(effect, Exception):
            raise effect
        return effect

    async with adapter(respond) as panel:
        assert await panel.health_check() is health
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_login_success_requires_cookie_and_verified_response():
    def respond(request):
        if request.url.raw_path.decode("ascii") == PROBE:
            return reply(False)
        return reply()

    async with adapter(respond) as panel:
        assert await panel.health_check() is PanelHealth.AUTHENTICATION_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2", "2.9.2", "v2.9.4", "v2.14.7-beta.1"])
async def test_factory_uses_major_version_for_sanaei_2(version):
    async with create_panel_adapter(
        "sanaei", version, "https://panel.example/", SecretStr("user"), SecretStr("secret"),
    ) as panel:
        assert isinstance(panel, Sanaei294Adapter)
    with pytest.raises(UnsupportedCapability):
        create_panel_adapter("sanaei", "20.9.4", "https://panel.example/", SecretStr("user"), SecretStr("secret"))


@pytest.mark.asyncio
async def test_payment_uses_native_db_download_and_only_literal_outbound():
    db = b"SQLite format 3\x00" + bytes(100)
    resets = []

    def respond(request):
        path = request.url.raw_path.decode("ascii")
        if path == PROBE:
            return reply(False)
        if path == LOGIN:
            return reply(headers={"set-cookie": f"3x-ui=auth; Path={ROOT}/"})
        assert request.headers["cookie"] == "3x-ui=auth"
        if path == STATUS:
            return reply(STATUS_OBJECT)
        if path == f"{ROOT}/panel/api/server/getDb":
            assert request.method == "GET"
            return httpx.Response(200, content=db, headers={"content-type": "application/octet-stream"})
        assert path == f"{ROOT}/panel/xray/resetOutboundsTraffic"
        assert request.method == "POST"
        resets.append(parse_qs(request.content.decode()))
        return reply()

    async with adapter(respond) as panel:
        assert await panel.download_backup() == (db, "db")
        with pytest.raises(ValueError):
            await panel.reset_payment_counter("-alltags-")
        await panel.reset_payment_counter("proxy")
    assert resets == [{"tag": ["proxy"]}]


@pytest.mark.asyncio
async def test_legacy_v2_with_separate_status_and_backup_paths():
    db = b"SQLite format 3\x00" + bytes(100)
    calls = []

    def respond(request):
        path = request.url.raw_path.decode("ascii")
        calls.append((request.method, path))
        if path == PROBE:
            return httpx.Response(404)
        if path == f"{ROOT}/getSecretStatus":
            return reply(False)
        if path == LOGIN:
            return reply(headers={"set-cookie": f"session=legacy; Path={ROOT}/"})
        assert request.headers["cookie"] == "session=legacy"
        if path == f"{ROOT}/server/status":
            return reply(STATUS_OBJECT)
        if path == TRAFFIC:
            return reply(OUTBOUND_OBJECT)
        assert path == f"{ROOT}/server/getDb"
        return httpx.Response(200, content=db, headers={"content-type": "application/octet-stream"})

    async with adapter(respond) as panel:
        await panel.authenticate()
        assert (await panel.get_outbound_traffic())[0].tag == "proxy"
        assert await panel.download_backup() == (db, "db")
    assert calls == [
        ("POST", PROBE), ("POST", f"{ROOT}/getSecretStatus"), ("POST", LOGIN),
        ("POST", f"{ROOT}/server/status"), ("GET", TRAFFIC), ("GET", f"{ROOT}/server/getDb"),
    ]


@pytest.mark.asyncio
async def test_v2_6_keeps_two_factor_probe_when_using_old_status_route():
    methods = []

    def respond(request):
        path = request.url.raw_path.decode("ascii")
        if path == PROBE:
            return reply(False)
        if path == LOGIN:
            return reply(headers={"set-cookie": f"3x-ui=auth; Path={ROOT}/"})
        methods.append((request.method, path))
        if path == STATUS:
            return httpx.Response(404)
        assert path == f"{ROOT}/server/status"
        return reply(STATUS_OBJECT)

    async with adapter(respond) as panel:
        await panel.authenticate()
        assert (await panel.get_server_stats()).uptime_seconds == 73
    assert methods == [
        ("GET", STATUS), ("POST", f"{ROOT}/server/status"), ("POST", f"{ROOT}/server/status"),
    ]
