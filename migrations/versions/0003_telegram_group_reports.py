"""Persist Telegram report destinations, checkpoints, and pending deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_report_groups",
        sa.Column("chat_id", sa.Integer(), primary_key=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("topics", sa.JSON(), nullable=False),
        sa.Column("checkpoint", sa.JSON(), nullable=False),
    )
    op.create_index(
        "uq_telegram_report_active", "telegram_report_groups", ["active"],
        unique=True, sqlite_where=sa.text("active = 1"),
    )
    op.create_table(
        "telegram_report_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("telegram_report_groups.chat_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("topic", sa.String(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
    )
    op.create_index("ix_telegram_report_messages_chat", "telegram_report_messages", ["chat_id", "id"])


def downgrade() -> None:
    op.drop_table("telegram_report_messages")
    op.drop_table("telegram_report_groups")
