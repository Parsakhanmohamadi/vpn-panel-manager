"""Store PasarGuard tags on admin IDs, independently from panel tags."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_payments = sa.table("payments", sa.column("status", sa.String()), sa.column("payload", sa.JSON()))
_runs = sa.table(
    "automatic_runs", sa.column("reported", sa.Boolean()), sa.column("result", sa.JSON()),
    sa.column("tag_id", sa.Integer()), sa.column("tag_name", sa.String()),
)


def _expire_pasarguard_tag_quotes() -> None:
    rows = sa.func.json_each(_payments.c.payload, "$.rows").table_valued("value")
    includes_pasarguard = sa.select(1).select_from(rows).where(
        sa.func.json_extract(rows.c.value, "$.kind") == "pasarguard",
    ).correlate(_payments).exists()
    op.execute(_payments.update().where(
        _payments.c.status == "pending", sa.func.json_extract(_payments.c.payload, "$.tag_id").is_not(None),
        includes_pasarguard,
    ).values(status="expired"))


def upgrade() -> None:
    op.create_table(
        "pasarguard_admin_tags",
        sa.Column("panel_id", sa.Integer(), sa.ForeignKey("panels.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("admin_id", sa.Integer(), primary_key=True),
        sa.Column("tag_id", sa.Integer(), sa.ForeignKey("panel_tags.id", ondelete="CASCADE"), nullable=False),
        sa.CheckConstraint("admin_id > 0", name="ck_pasarguard_admin_tags_admin_id"),
    )
    op.create_index("ix_pasarguard_admin_tags_tag_id", "pasarguard_admin_tags", ["tag_id"])
    # The former panel tag cannot establish which administrators belonged to the tag.
    _expire_pasarguard_tag_quotes()
    op.execute(_runs.update().where(
        _runs.c.reported.is_(False), sa.func.json_extract(_runs.c.result, "$.source") != "*",
    ).values(tag_id=None, tag_name=None))


def downgrade() -> None:
    _expire_pasarguard_tag_quotes()
    op.drop_table("pasarguard_admin_tags")
