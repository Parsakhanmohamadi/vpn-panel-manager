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
        names = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
        assert names == {
            "alembic_version", "panels", "tariffs", "traffic_sources", "bot_settings", "panel_monitor_states",
            "telegram_report_groups", "telegram_report_messages", "panel_tags", "payments",
            "automatic_schedules", "automatic_runs", "pasarguard_admin_tags", "payment_checklist",
        }
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == ("0009",)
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


def test_dashboard_unit_migration_retires_pending_amounts_without_changing_counters(tmp_path):
    db_path = tmp_path / "panel.sqlite3"
    command.upgrade(migration_config(db_path), "0004")
    with sqlite3.connect(db_path) as connection:
        connection.execute("INSERT INTO bot_settings VALUES (1, 60, 1, 'decimal', 12.0, 3, 'UTC', 2)")
        connection.execute(
            "INSERT INTO telegram_report_groups VALUES (-100, 1, '{}', ?)",
            ('{"bytes": 1073741824}',),
        )
        connection.executemany(
            "INSERT INTO telegram_report_messages (chat_id, topic, body) VALUES (-100, ?, ?)",
            [("daily", "1.07 GB"), ("finance", "1,288"), ("errors", "Connection failed")],
        )
        connection.executemany(
            "INSERT INTO payments (id, actor_id, chat_id, status, created_at, payload, progress) "
            "VALUES (?, 101, -100, ?, '2026-12-10', '{}', '{}')",
            [("old-quote", "pending"), ("settled", "complete")],
        )
    upgrade_database(db_path)
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT traffic_unit_mode FROM bot_settings").fetchone() == ("binary",)
        assert connection.execute("SELECT checkpoint FROM telegram_report_groups").fetchone() == ('{"bytes": 1073741824}',)
        assert dict(connection.execute("SELECT id, status FROM payments")) == {"old-quote": "expired", "settled": "complete"}
        assert dict(connection.execute("SELECT topic, body FROM telegram_report_messages")) == {
            "legacy_daily": "1.07 GB", "legacy_finance": "1,288", "errors": "Connection failed",
        }


def test_pasarguard_tag_migration_retires_legacy_tag_quotes_and_unreported_rollups(tmp_path):
    db_path = tmp_path / "panel.sqlite3"
    command.upgrade(migration_config(db_path), "0007")
    with sqlite3.connect(db_path) as connection:
        connection.executemany(
            "INSERT INTO payments (id, actor_id, chat_id, status, created_at, payload, progress) "
            "VALUES (?, 101, -100, ?, '2026-12-10', ?, '{}')",
            [
                ("general", "pending", '{"tag_id": null}'),
                ("tagged", "pending", '{"tag_id": 1, "rows": [{"kind": "pasarguard"}]}'),
                ("sanaei", "pending", '{"tag_id": 1, "rows": [{"kind": "sanaei"}]}'),
                ("settled", "complete", '{"tag_id": 1, "rows": [{"kind": "pasarguard"}]}'),
            ],
        )
        connection.executemany(
            "INSERT INTO automatic_runs (schedule_id, due_at, period_start, chat_id, tag_id, tag_name, status, "
            "reported, result) VALUES (?, '2026-12-12', '2026-12-11', -100, 1, 'Example', 'complete', ?, ?)",
            [(1, False, '{"source": "*"}'), (2, False, '{"source": "2"}'), (3, True, '{"source": "3"}')],
        )
    upgrade_database(db_path)
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM pasarguard_admin_tags").fetchone() == (0,)
        assert dict(connection.execute("SELECT id, status FROM payments")) == {
            "general": "pending", "sanaei": "pending", "tagged": "expired", "settled": "complete",
        }
        assert connection.execute("SELECT tag_id, tag_name FROM automatic_runs ORDER BY schedule_id").fetchall() == [
            (1, "Example"), (None, None), (1, "Example"),
        ]


def test_payment_checklist_upgrade_preserves_queued_reports(tmp_path):
    db_path = tmp_path / "panel.sqlite3"
    config = migration_config(db_path)
    command.upgrade(config, "0008")
    with sqlite3.connect(db_path) as connection:
        connection.execute("INSERT INTO telegram_report_groups VALUES (-100, 1, '{}', '{}')")
        connection.execute(
            "INSERT INTO telegram_report_messages (chat_id, topic, body) VALUES (-100, 'daily', 'Existing report')",
        )
    upgrade_database(db_path)
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT topic, body, checklist_id FROM telegram_report_messages").fetchall() == [
            ("daily", "Existing report", None),
        ]
    command.downgrade(config, "0008")
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT topic, body FROM telegram_report_messages").fetchall() == [
            ("daily", "Existing report"),
        ]
