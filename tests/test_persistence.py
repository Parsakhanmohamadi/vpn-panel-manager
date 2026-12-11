import asyncio
import sqlite3
import stat
from datetime import UTC, datetime, timedelta, timezone

import pytest
from alembic import command
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.migrate import migration_config, upgrade_database
from app.database.models import Panel, Tariff, TrafficSource
from app.database.repositories.panels import PanelCredentials, PanelRepository
from app.database.session import make_engine
from app.services.security import CredentialCipher, CredentialProtectionError, initialize_key_file


def test_key_initialization_is_private_and_does_not_replace_existing_key(tmp_path):
    key_path = tmp_path / "secret" / "panel.key"
    initialize_key_file(key_path)
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    initial_key = key_path.read_bytes()
    initialize_key_file(key_path)
    assert key_path.read_bytes() == initial_key

    cipher = CredentialCipher(key_path)
    secret = SecretStr("نمونهٔ محرمانه")
    ciphertext = cipher.encrypt(secret)
    assert secret.get_secret_value().encode() not in ciphertext
    assert cipher.decrypt(ciphertext) == secret

    with pytest.raises(CredentialProtectionError):
        cipher.decrypt(b"invalid")
    other_path = tmp_path / "other.key"
    initialize_key_file(other_path)
    with pytest.raises(CredentialProtectionError):
        CredentialCipher(other_path).decrypt(ciphertext)

    symlink = tmp_path / "symlink.key"
    symlink.symlink_to(key_path)
    with pytest.raises(CredentialProtectionError):
        CredentialCipher(symlink)

    key_path.chmod(0o644)
    with pytest.raises(CredentialProtectionError):
        initialize_key_file(key_path)
    assert key_path.read_bytes() == initial_key


def test_migration_creates_expected_schema_and_detects_no_drift(tmp_path):
    db_path = tmp_path / "data" / "panels.sqlite3"
    upgrade_database(db_path)
    upgrade_database(db_path)
    command.check(migration_config(db_path))
    with sqlite3.connect(db_path) as connection:
        names = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert names == {
            "alembic_version", "panels", "tariffs", "traffic_sources", "bot_settings", "panel_monitor_states",
            "telegram_report_groups", "telegram_report_messages", "panel_tags", "payments",
        }
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0004",)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_encrypted_credentials_and_utc_survive_restart_with_cascading_delete(tmp_path):
    key_path = tmp_path / "secrets" / "panel.key"
    db_path = tmp_path / "data" / "panels.sqlite3"
    initialize_key_file(key_path)
    await asyncio.to_thread(upgrade_database, db_path)
    cipher = CredentialCipher(key_path)
    original_credentials = PanelCredentials(SecretStr("example-user"), SecretStr("example-password"))
    checked_at = datetime(2026, 12, 10, 12, 30, tzinfo=timezone(timedelta(hours=3, minutes=30)))

    engine = make_engine(db_path)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            panel = await PanelRepository(session, cipher).add(
                name="Example",
                panel_type="sanaei",
                panel_version="2.9.4",
                base_url="https://example.test/custom/",
                credentials=original_credentials,
            )
            panel_id = panel.id
            panel.last_checked_at = checked_at
            session.add_all(
                [
                    Tariff(panel_id=panel_id, tariff_number=1, tariff_name="Test", price_per_gb=1200, is_enabled=True),
                    TrafficSource(
                        panel_id=panel_id, source_type="outbound", source_identifier="tag", source_display_name="Tag"
                    ),
                ]
            )
    finally:
        await engine.dispose()

    contents = db_path.read_bytes()
    for secret in (original_credentials.username, original_credentials.password):
        assert secret.get_secret_value().encode() not in contents

    await asyncio.to_thread(upgrade_database, db_path)
    engine = make_engine(db_path)
    try:
        sessions = async_sessionmaker(engine)
        async with sessions.begin() as session:
            panel = await session.get(Panel, panel_id)
            assert panel is not None
            assert panel.last_checked_at == checked_at.astimezone(UTC)
            assert panel.last_checked_at.tzinfo is UTC
            assert panel.created_at.tzinfo is UTC
            repository = PanelRepository(session, CredentialCipher(key_path))
            assert await repository.get_credentials(panel_id) == original_credentials
            await session.delete(panel)
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(Tariff)) == 0
            assert await session.scalar(select(func.count()).select_from(TrafficSource)) == 0
            assert await PanelRepository(session, cipher).get_credentials(panel_id) is None
        with pytest.raises(IntegrityError):
            async with sessions.begin() as session:
                session.add(Tariff(panel_id=panel_id, tariff_number=1, tariff_name="Orphan", price_per_gb=500))
    finally:
        await engine.dispose()
