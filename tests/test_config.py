from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings, TrafficUnitMode
from app.main import main


@pytest.fixture(autouse=True)
def isolate_settings_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for field in Settings.model_fields:
        monkeypatch.delenv(f"VPN_PANEL_{field.upper()}", raising=False)


def test_settings_defaults():
    settings = Settings()

    assert settings.database_path == Path("data/vpn-panel-manager.sqlite3")
    assert settings.monitoring_interval == 60
    assert settings.traffic_unit_mode is TrafficUnitMode.DECIMAL
    assert settings.display_timezone == "UTC"


def test_environment_overrides_dotenv(monkeypatch):
    Path(".env").write_text(
        "VPN_PANEL_MONITORING_INTERVAL=120\n"
        "VPN_PANEL_DISPLAY_TIMEZONE=Asia/Tehran\n"
        "VPN_PANEL_TRAFFIC_UNIT_MODE=binary\n"
        "VPN_PANEL_DATABASE_PATH=data/custom.sqlite3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VPN_PANEL_MONITORING_INTERVAL", "90")

    settings = Settings()

    assert settings.monitoring_interval == 90
    assert settings.display_timezone == "Asia/Tehran"
    assert settings.traffic_unit_mode is TrafficUnitMode.BINARY
    assert settings.database_path == Path("data/custom.sqlite3")


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("MONITORING_INTERVAL", "0"),
        ("MAX_CONCURRENT_REQUESTS", "-1"),
        ("REQUEST_TIMEOUT", "inf"),
        ("FAILURE_THRESHOLD", "0"),
        ("DISPLAY_TIMEZONE", "Invalid/Zone"),
        ("TRAFFIC_UNIT_MODE", "unknown"),
        ("DATABASE_PATH", ""),
    ],
)
def test_invalid_settings_are_rejected(monkeypatch, variable, value):
    monkeypatch.setenv(f"VPN_PANEL_{variable}", value)

    with pytest.raises(ValidationError):
        Settings()


def test_check_succeeds_without_creating_database(capsys):
    assert main(["--check"]) == 0
    assert capsys.readouterr().out == "تنظیمات محلی معتبر است.\n"
    assert not Path("data").exists()


def test_check_does_not_display_invalid_value(monkeypatch, capsys):
    monkeypatch.setenv("VPN_PANEL_REQUEST_TIMEOUT", "secret-marker")

    with pytest.raises(SystemExit) as result:
        main(["--check"])

    assert result.value.code == 2
    output = capsys.readouterr().err
    assert "VPN_PANEL_REQUEST_TIMEOUT" in output
    assert "secret-marker" not in output


def test_settings_parse_numeric_telegram_allowlist(monkeypatch):
    monkeypatch.setenv("VPN_PANEL_AUTHORIZED_USER_IDS", "101, ۲۰۲,101")
    monkeypatch.setenv("VPN_PANEL_BOT_TOKEN", "  123456:example-token  ")

    settings = Settings()

    assert settings.authorized_user_ids == frozenset({101, 202})
    assert settings.bot_token is not None
    assert settings.bot_token.get_secret_value() == "123456:example-token"
    assert "example-token" not in repr(settings)


@pytest.mark.parametrize("invalid", ["@admin", "0", "100,", "1e2"])
def test_settings_reject_invalid_telegram_allowlists(monkeypatch, invalid):
    monkeypatch.setenv("VPN_PANEL_AUTHORIZED_USER_IDS", invalid)

    with pytest.raises(ValidationError):
        Settings()


def test_bot_requires_explicit_token_and_allowlist(capsys, monkeypatch):
    monkeypatch.setenv("VPN_PANEL_BOT_TOKEN", "123456:example-token")

    with pytest.raises(SystemExit) as result:
        main(["--run"])

    assert result.value.code == 2
    assert "example-token" not in capsys.readouterr().err
