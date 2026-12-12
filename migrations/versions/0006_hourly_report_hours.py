"""Allow a separate reporting interval for Telegram hourly reports."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bot_settings",
        sa.Column(
            "hourly_report_hours", sa.Integer(),
            sa.CheckConstraint("hourly_report_hours BETWEEN 1 AND 24", name="ck_bot_settings_hourly_report_hours"),
            nullable=False, server_default="3",
        ),
    )


def downgrade() -> None:
    op.drop_column("bot_settings", "hourly_report_hours")
