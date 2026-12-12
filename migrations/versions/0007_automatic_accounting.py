"""Persist automatic accounting schedules and each attempted settlement."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "automatic_schedules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("panel_id", sa.Integer(), sa.ForeignKey("panels.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_key", sa.String(), nullable=False),
        sa.Column("source_key", sa.String(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("rule", sa.String(), nullable=False),
        sa.Column("hours", sa.Integer()),
        sa.Column("tariff", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("period_start", sa.DateTime()),
        sa.Column("target", sa.JSON(), nullable=False),
        sa.Column("baseline", sa.JSON(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_automatic_schedules_due", "automatic_schedules", ["status", "due_at"])
    op.create_index("uq_automatic_schedule_target", "automatic_schedules", ["target_key", "source_key"],
                    unique=True, sqlite_where=sa.text("status IN ('active', 'arming', 'running')"))
    op.create_table(
        "automatic_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("schedule_id", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("period_start", sa.DateTime(), nullable=False),
        sa.Column("chat_id", sa.Integer(), nullable=False),
        sa.Column("tag_id", sa.Integer()),
        sa.Column("tag_name", sa.String()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("reported", sa.Boolean(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.UniqueConstraint("schedule_id", "due_at", name="uq_automatic_run_schedule_due"),
    )
    op.create_index("ix_automatic_runs_reports", "automatic_runs", ["reported", "due_at"])


def downgrade() -> None:
    op.drop_table("automatic_runs")
    op.drop_table("automatic_schedules")
