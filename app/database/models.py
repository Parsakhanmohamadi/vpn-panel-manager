from datetime import UTC, datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, LargeBinary, String, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utc_now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Persist UTC in SQLite and return timezone-aware datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("A timezone-aware datetime is required")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    pass


class PanelTag(Base):
    __tablename__ = "panel_tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    normalized_name: Mapped[str] = mapped_column(unique=True)


class PasarGuardAdminTag(Base):
    __tablename__ = "pasarguard_admin_tags"
    __table_args__ = (
        CheckConstraint("admin_id > 0", name="ck_pasarguard_admin_tags_admin_id"),
        Index("ix_pasarguard_admin_tags_tag_id", "tag_id"),
    )

    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"), primary_key=True)
    admin_id: Mapped[int] = mapped_column(primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("panel_tags.id", ondelete="CASCADE"))


class Panel(Base):
    __tablename__ = "panels"
    __table_args__ = (
        CheckConstraint(
            "status IN ('online', 'offline', 'authentication_failed', 'timeout', 'unknown')",
            name="ck_panels_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    tag_id: Mapped[int | None] = mapped_column(ForeignKey("panel_tags.id"), index=True)
    panel_type: Mapped[str]
    panel_version: Mapped[str]
    base_url: Mapped[str]
    encrypted_username: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    encrypted_password: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    status: Mapped[str] = mapped_column(String, default="unknown")
    last_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_online_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class Tariff(Base):
    __tablename__ = "tariffs"
    __table_args__ = (
        UniqueConstraint("panel_id", "tariff_number", name="uq_tariffs_panel_number"),
        CheckConstraint("tariff_number BETWEEN 1 AND 3", name="ck_tariffs_number"),
        CheckConstraint("price_per_gb >= 0", name="ck_tariffs_price"),
        CheckConstraint("is_enabled = 0 OR price_per_gb > 0", name="ck_tariffs_enabled_price"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"))
    tariff_number: Mapped[int]
    tariff_name: Mapped[str]
    price_per_gb: Mapped[int]
    is_enabled: Mapped[bool] = mapped_column(default=False)


class TrafficSource(Base):
    __tablename__ = "traffic_sources"
    __table_args__ = (
        UniqueConstraint("panel_id", "source_type", "source_identifier", name="uq_traffic_sources_identity"),
        CheckConstraint("source_type IN ('outbound', 'admin')", name="ck_traffic_sources_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"))
    source_type: Mapped[str]
    source_identifier: Mapped[str]
    source_display_name: Mapped[str]
    is_enabled: Mapped[bool] = mapped_column(default=True)


class BotSetting(Base):
    __tablename__ = "bot_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_bot_settings_singleton"),
        CheckConstraint("monitoring_interval > 0", name="ck_bot_settings_monitoring_interval"),
        CheckConstraint("traffic_unit_mode IN ('decimal', 'binary')", name="ck_bot_settings_unit_mode"),
        CheckConstraint("request_timeout > 0", name="ck_bot_settings_request_timeout"),
        CheckConstraint("max_concurrent_requests > 0", name="ck_bot_settings_concurrency"),
        CheckConstraint("failure_threshold > 0", name="ck_bot_settings_failure_threshold"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    monitoring_interval: Mapped[int]
    notifications_enabled: Mapped[bool]
    traffic_unit_mode: Mapped[str]
    request_timeout: Mapped[float]
    max_concurrent_requests: Mapped[int]
    failure_threshold: Mapped[int]
    display_timezone: Mapped[str]
    hourly_report_hours: Mapped[int] = mapped_column(
        CheckConstraint("hourly_report_hours BETWEEN 1 AND 24", name="ck_bot_settings_hourly_report_hours"),
        server_default="3",
    )


class PanelMonitorState(Base):
    __tablename__ = "panel_monitor_states"

    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"), primary_key=True)
    consecutive_failures: Mapped[int] = mapped_column(default=0)
    first_failure_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    outage_since: Mapped[datetime | None] = mapped_column(UTCDateTime())


class TelegramReportGroup(Base):
    __tablename__ = "telegram_report_groups"
    __table_args__ = (
        Index("uq_telegram_report_active", "active", unique=True, sqlite_where=text("active = 1")),
    )

    chat_id: Mapped[int] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(default=False)
    topics: Mapped[dict] = mapped_column(JSON, default=dict)
    checkpoint: Mapped[dict] = mapped_column(JSON, default=dict)


class PaymentChecklist(Base):
    __tablename__ = "payment_checklist"
    __table_args__ = (
        UniqueConstraint("chat_id", "tag_id", "due_at", name="uq_checklist_tag_due"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_report_groups.chat_id", ondelete="CASCADE"))
    tag_id: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    body: Mapped[str]
    message_id: Mapped[int | None]
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    paid_by: Mapped[int | None]


class TelegramReportMessage(Base):
    __tablename__ = "telegram_report_messages"
    __table_args__ = (Index("ix_telegram_report_messages_chat", "chat_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("telegram_report_groups.chat_id", ondelete="CASCADE"))
    topic: Mapped[str]
    body: Mapped[str]
    checklist_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_checklist.id", name="fk_report_message_payment_checklist"),
    )


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        Index("uq_payment_processing", "status", unique=True, sqlite_where=text("status = 'processing'")),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    actor_id: Mapped[int]
    chat_id: Mapped[int]
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    payload: Mapped[dict] = mapped_column(JSON)
    progress: Mapped[dict] = mapped_column(JSON, default=dict)


class AutomaticSchedule(Base):
    __tablename__ = "automatic_schedules"
    __table_args__ = (
        Index("ix_automatic_schedules_due", "status", "due_at"),
        Index("uq_automatic_schedule_target", "target_key", "source_key", unique=True,
              sqlite_where=text("status IN ('active', 'arming', 'running')")),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    panel_id: Mapped[int] = mapped_column(ForeignKey("panels.id", ondelete="CASCADE"))
    target_key: Mapped[str]
    source_key: Mapped[str]
    actor_id: Mapped[int]
    chat_id: Mapped[int]
    status: Mapped[str]
    rule: Mapped[str]
    hours: Mapped[int | None]
    tariff: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    period_start: Mapped[datetime | None] = mapped_column(UTCDateTime())
    target: Mapped[dict] = mapped_column(JSON)
    baseline: Mapped[dict] = mapped_column(JSON)


class AutomaticRun(Base):
    __tablename__ = "automatic_runs"
    __table_args__ = (
        UniqueConstraint("schedule_id", "due_at", name="uq_automatic_run_schedule_due"),
        Index("ix_automatic_runs_reports", "reported", "due_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(UTCDateTime())
    period_start: Mapped[datetime] = mapped_column(UTCDateTime())
    chat_id: Mapped[int]
    tag_id: Mapped[int | None]
    tag_name: Mapped[str | None]
    status: Mapped[str]
    reported: Mapped[bool]
    result: Mapped[dict] = mapped_column(JSON)
