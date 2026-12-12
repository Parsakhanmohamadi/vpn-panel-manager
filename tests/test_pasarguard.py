import asyncio
import socket
from datetime import UTC
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from app.panels.base import AdminScope, AuthenticationFailed, PanelHealth, PanelProtocolError, UnsupportedCapability
from app.panels.factory import create_panel_adapter
from app.panels.pasarguard import PasarGuardAdapter

ROOT = "/panel%20manager/custom/"
CURRENT = f"{ROOT}api/admin"
ADMINS = f"{ROOT}api/admins"
TOKEN = f"{ROOT}api/admin/token"


def admin(admin_id, username, used, lifetime=None, *, owner=False):
    return {
        "id": admin_id,
        "username": username,
        "used_traffic": used,
        "lifetime_used_traffic": lifetime,
        "data_limit": 999_000,
        "role": {"is_owner": owner},
    }


def page(records, *, total=None):
    if total is None:
        total = len(records)
    return httpx.Response(200, json={"admins": records, "total": total, "active": total, "disabled": 0, "limited": 0})


def token_response(number=1):
    return httpx.Response(
        200, json={"access_token": f"example-jwt-{number}", "token_type": "bearer"},
        headers={"set-cookie": f"unrelated=value; Path={ROOT}"},
    )


def adapter(respond):
    return PasarGuardAdapter(
        f"https://panel.example:8443{ROOT}",
        SecretStr("example-user"), SecretStr("example-password"),
        transport=httpx.MockTransport(respond),
    )


def path_of(request):
    return request.url.raw_path.split(b"?")[0].decode("ascii")


class PanelFixture:
    def __init__(self, *, owner=True):
        self.current = admin(10, "example-user", 70, 900, owner=owner)
        self.records = [admin(2, "alpha", 120, 720), admin(3, "beta", 0), self.current]
        self.calls = []
        self.logins = 0
        self.list_status = 200

    def __call__(self, request):
        path = path_of(request)
        params = request.url.params
        self.calls.append((path, params))
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "panel.example:8443"
        assert request.extensions["sni_hostname"] == "panel.example"
        assert "cookie" not in request.headers
        if path == TOKEN:
            assert request.method == "POST"
            assert "authorization" not in request.headers
            assert parse_qs(request.content.decode()) == {
                "username": ["example-user"], "password": ["example-password"]
            }
            self.logins += 1
            return token_response(self.logins)
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer example-jwt-{self.logins}"
        if path == CURRENT:
            return httpx.Response(200, json=self.current)
        assert path == ADMINS and params["sort"] == "username"
        if self.list_status != 200:
            return httpx.Response(self.list_status, json={"detail": "upstream detail"})
        ids = params.get_list("ids")
        matching = [row for row in self.records if not ids or str(row["id"]) in ids]
        offset = int(params["offset"])
        limit = int(params["limit"])
        return page(matching[offset:offset + limit], total=len(matching))


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 8443))])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolver)


@pytest.mark.asyncio
async def test_login_and_stable_admin_pagination(monkeypatch):
    monkeypatch.setattr("app.panels.pasarguard._PAGE_SIZE", 2)
    upstream = PanelFixture()
    async with adapter(upstream) as panel:
        assert await panel.health_check() is PanelHealth.ONLINE
        directory = await panel.get_admins()
    assert directory.scope is AdminScope.ALL
    assert [(item.id, item.username) for item in directory.admins] == [(2, "alpha"), (3, "beta"), (10, "example-user")]
    assert [path for path, _ in upstream.calls] == [TOKEN, CURRENT, CURRENT, ADMINS, ADMINS]
    assert [params["offset"] for path, params in upstream.calls if path == ADMINS] == ["0", "2"]


@pytest.mark.asyncio
async def test_selected_usage_uses_ids_keeps_zero_reports_missing_and_separates_lifetime(monkeypatch):
    monkeypatch.setattr("app.panels.pasarguard._PAGE_SIZE", 2)
    upstream = PanelFixture(owner=False)
    upstream.records.append({"id": 11, "username": "no-counter", "lifetime_used_traffic": None})
    async with adapter(upstream) as panel:
        report = await panel.get_admin_traffic([3, 99, 2, 2, 11])
    assert report.scope is AdminScope.VISIBLE
    assert report.missing_admin_ids == (99,)
    assert [(item.admin.id, item.used_bytes, item.lifetime_used_bytes) for item in report.samples] == [
        (3, 0, None), (2, 120, 720), (11, None, None),
    ]
    assert all(item.retrieved_at.tzinfo is UTC for item in report.samples)
    assert [params.get_list("ids") for path, params in upstream.calls if path == ADMINS] == [["3", "99"], ["2", "11"]]
    assert upstream.logins == 1


@pytest.mark.asyncio
async def test_denied_listing_falls_back_to_confirmed_own_account_only():
    upstream = PanelFixture(owner=False)
    upstream.list_status = 403
    async with adapter(upstream) as panel:
        directory = await panel.get_admins()
        report = await panel.get_admin_traffic([2, 10])
    assert directory.scope is AdminScope.CURRENT_ONLY
    assert [item.id for item in directory.admins] == [10]
    assert report.scope is AdminScope.CURRENT_ONLY
    assert report.missing_admin_ids == (2,)
    assert report.samples[0].used_bytes == 70
    assert [path for path, _ in upstream.calls] == [TOKEN, CURRENT, ADMINS, CURRENT, CURRENT, ADMINS, CURRENT]


@pytest.mark.asyncio
async def test_denied_listing_does_not_invent_id_for_own_account():
    upstream = PanelFixture(owner=False)
    upstream.current["id"] = None
    upstream.list_status = 403
    async with adapter(upstream) as panel:
        assert (await panel.get_admins()).admins == ()
        report = await panel.get_admin_traffic([10])
    assert report.scope is AdminScope.CURRENT_ONLY
    assert report.samples == ()
    assert report.missing_admin_ids == (10,)


@pytest.mark.asyncio
async def test_disabled_account_is_not_treated_as_listing_only_denial():
    upstream = PanelFixture(owner=False)
    upstream.list_status = 403

    def respond(request):
        if request.headers.get("authorization") and path_of(request) == CURRENT:
            if any(path == ADMINS for path, _ in upstream.calls):
                return httpx.Response(403, json={"detail": "your account has been disabled"})
        return upstream(request)

    async with adapter(respond) as panel:
        with pytest.raises(AuthenticationFailed):
            await panel.get_admins()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_renewed", [False, True])
async def test_expired_bearer_is_renewed_only_once(reject_renewed):
    upstream = PanelFixture()
    listing_tokens = []

    def respond(request):
        if path_of(request) == ADMINS:
            listing_tokens.append(request.headers["authorization"])
            if len(listing_tokens) == 1 or reject_renewed:
                return httpx.Response(401)
        return upstream(request)

    async with adapter(respond) as panel:
        if reject_renewed:
            with pytest.raises(AuthenticationFailed):
                await panel.get_admins()
        else:
            assert (await panel.get_admins()).scope is AdminScope.ALL

    assert listing_tokens == ["Bearer example-jwt-1", "Bearer example-jwt-2"]
    assert upstream.logins == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_login_rejection_stops_automatic_attempts_and_hides_detail(status):
    calls = []

    def respond(request):
        calls.append(path_of(request))
        return httpx.Response(status, json={"detail": "example-password"})

    async with adapter(respond) as panel:
        with pytest.raises(AuthenticationFailed) as failure:
            await panel.authenticate()
        assert "example-password" not in str(failure.value)
        assert await panel.health_check() is PanelHealth.AUTHENTICATION_FAILED
    assert calls == [TOKEN]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_page",
    [
        page([admin(2, "alpha", -1)]),
        page([admin(2, "alpha", 20), admin(2, "alpha", 20)]),
        page([admin(None, "alpha", 20)]),
        page([], total=1),
        page([admin(2, "alpha", 20)], total=0),
    ],
)
async def test_invalid_page_is_not_returned_as_reliable_results(invalid_page):
    upstream = PanelFixture()

    def respond(request):
        return invalid_page if path_of(request) == ADMINS else upstream(request)

    async with adapter(respond) as panel:
        with pytest.raises(PanelProtocolError):
            await panel.get_admins()


@pytest.mark.asyncio
async def test_filter_mismatch_is_rejected_and_empty_selection_sends_no_request():
    upstream = PanelFixture()

    def respond(request):
        return page([admin(4, "unexpected", 20)]) if path_of(request) == ADMINS else upstream(request)

    async with adapter(respond) as panel:
        with pytest.raises(ValueError):
            await panel.get_admin_traffic([])
        with pytest.raises(ValueError):
            await panel.get_admin_traffic([True])
        assert upstream.calls == []
        with pytest.raises(PanelProtocolError):
            await panel.get_admin_traffic([1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "health"),
    [
        (httpx.ReadTimeout("upstream secret"), PanelHealth.TIMEOUT),
        (httpx.ConnectError("upstream secret"), PanelHealth.OFFLINE),
        (httpx.Response(307, headers={"location": "https://another.example/"}), PanelHealth.UNKNOWN),
        (httpx.Response(200, json={"access_token": "header\nvalue", "token_type": "bearer"}), PanelHealth.UNKNOWN),
    ],
)
async def test_health_classifies_transport_and_invalid_authentication_responses(effect, health):
    calls = []

    def respond(request):
        calls.append(path_of(request))
        if isinstance(effect, Exception):
            raise effect
        return effect

    async with adapter(respond) as panel:
        assert await panel.health_check() is health
    assert calls == [TOKEN]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["auto", "4.0.0", "v5.6.0", "5.5.0"])
async def test_factory_uses_pasarguard_api_without_requiring_specific_version(version):
    args = ("https://panel.example/", SecretStr("user"), SecretStr("password"))
    async with create_panel_adapter("pasarguard", version, *args) as panel:
        assert isinstance(panel, PasarGuardAdapter)
        with pytest.raises(UnsupportedCapability):
            await panel.get_outbounds()


@pytest.mark.asyncio
async def test_concurrent_reads_share_one_bearer_login():
    upstream = PanelFixture()
    async with adapter(upstream) as panel:
        directory, usage = await asyncio.gather(panel.get_admins(), panel.get_admin_traffic([3]))
    assert len(directory.admins) == 3
    assert usage.samples[0].admin.id == 3
    assert upstream.logins == 1


@pytest.mark.asyncio
async def test_repeated_admin_across_pages_is_rejected(monkeypatch):
    monkeypatch.setattr("app.panels.pasarguard._PAGE_SIZE", 1)
    upstream = PanelFixture()
    offsets = []

    def respond(request):
        if path_of(request) != ADMINS:
            return upstream(request)
        offsets.append(request.url.params["offset"])
        return page([admin(2, "alpha", 120)], total=2)

    async with adapter(respond) as panel:
        with pytest.raises(PanelProtocolError):
            await panel.get_admins()
    assert offsets == ["0", "1"]


@pytest.mark.asyncio
async def test_payment_reset_addresses_exactly_one_admin_id():
    upstream = PanelFixture()
    reset_paths = []

    def respond(request):
        path = path_of(request)
        if path.endswith("/reset"):
            assert path == f"{ROOT}api/admin/by-id/2/reset"
            assert request.method == "POST"
            assert request.headers["authorization"] == "Bearer example-jwt-1"
            reset_paths.append(path)
            return httpx.Response(200, json=admin(2, "alpha", 0, 720))
        return upstream(request)

    async with adapter(respond) as panel:
        await panel.authenticate()
        with pytest.raises(ValueError):
            await panel.reset_payment_counter("all")
        await panel.reset_payment_counter("2")
    assert len(reset_paths) == 1


@pytest.mark.asyncio
async def test_pasarguard_catalog_preserves_activity_status_for_daily_reports():
    upstream = PanelFixture()
    upstream.records[0]["status"] = "active"
    upstream.records[1]["status"] = "disabled"
    async with adapter(upstream) as panel:
        directory = await panel.get_admins()
        report = await panel.get_admin_traffic((2, 3))
    assert {admin.id: admin.status for admin in directory.admins} == {2: "active", 3: "disabled", 10: None}
    assert [sample.admin.status for sample in report.samples] == ["active", "disabled"]
