"""Match dashboard traffic units and retire unsettled decimal-basis amounts."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_settings = sa.table("bot_settings", sa.column("traffic_unit_mode", sa.String()))
_payments = sa.table("payments", sa.column("status", sa.String()))
_messages = sa.table("telegram_report_messages", sa.column("topic", sa.String()))
_REPORT_TOPICS = ("hourly", "daily", "finance")
_ARCHIVE_PREFIX = "legacy_"


def upgrade() -> None:
    op.execute(_settings.update().values(traffic_unit_mode="binary"))
    op.execute(_payments.update().where(_payments.c.status == "pending").values(status="expired"))
    # Rendered reports contain rounded values, so preserve old bodies without delivering them.
    op.execute(_messages.update().where(_messages.c.topic.in_(_REPORT_TOPICS)).values(
        topic=sa.literal(_ARCHIVE_PREFIX) + _messages.c.topic,
    ))


def downgrade() -> None:
    op.execute(_settings.update().values(traffic_unit_mode="decimal"))
    # The previous release can only send messages formatted with its own basis.
    op.execute(_payments.update().where(_payments.c.status == "pending").values(status="expired"))
    op.execute(_messages.delete().where(_messages.c.topic.in_(_REPORT_TOPICS)))
    archived = tuple(_ARCHIVE_PREFIX + topic for topic in _REPORT_TOPICS)
    op.execute(_messages.update().where(_messages.c.topic.in_(archived)).values(
        topic=sa.func.substr(_messages.c.topic, len(_ARCHIVE_PREFIX) + 1),
    ))
