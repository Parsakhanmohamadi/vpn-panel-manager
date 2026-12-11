"""Add optional panel categories."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "panel_tags",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("normalized_name", sa.String(), nullable=False, unique=True),
    )
    op.execute("ALTER TABLE panels ADD COLUMN tag_id INTEGER REFERENCES panel_tags(id)")
    op.create_index("ix_panels_tag_id", "panels", ["tag_id"])
    op.create_table(
        "payments",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("chat_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
    )
    op.create_index("uq_payment_processing", "payments", ["status"], unique=True,
                    sqlite_where=sa.text("status = 'processing'"))


def downgrade() -> None:
    op.drop_table("payments")
    op.drop_index("ix_panels_tag_id", table_name="panels")
    op.execute("ALTER TABLE panels DROP COLUMN tag_id")
    op.drop_table("panel_tags")
