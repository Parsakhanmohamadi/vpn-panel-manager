"""Persist payment checklist entries and link their report messages."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

LINK = "fk_report_message_payment_checklist"


def upgrade() -> None:
    op.create_table(
        "payment_checklist",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("telegram_report_groups.chat_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("tag_id", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("message_id", sa.Integer()),
        sa.Column("paid_at", sa.DateTime()),
        sa.Column("paid_by", sa.Integer()),
        sa.UniqueConstraint("chat_id", "tag_id", "due_at", name="uq_checklist_tag_due"),
        sqlite_autoincrement=True,
    )
    with op.batch_alter_table("telegram_report_messages") as batch:
        batch.add_column(sa.Column("checklist_id", sa.Integer(), sa.ForeignKey("payment_checklist.id", name=LINK)))


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM telegram_report_messages WHERE topic = 'checklist'"))
    with op.batch_alter_table("telegram_report_messages") as batch:
        batch.drop_constraint(LINK, type_="foreignkey")
        batch.drop_column("checklist_id")
    op.drop_table("payment_checklist")
