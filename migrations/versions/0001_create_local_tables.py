"""create local tables

Revision ID: 0001
Revises: None
Create Date: 2026-12-10 23:06:42.087510
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0001'
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'bot_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('monitoring_interval', sa.Integer(), nullable=False),
        sa.Column('notifications_enabled', sa.Boolean(), nullable=False),
        sa.Column('traffic_unit_mode', sa.String(), nullable=False),
        sa.Column('request_timeout', sa.Double(), nullable=False),
        sa.Column('max_concurrent_requests', sa.Integer(), nullable=False),
        sa.Column('failure_threshold', sa.Integer(), nullable=False),
        sa.Column('display_timezone', sa.String(), nullable=False),
        sa.CheckConstraint("traffic_unit_mode IN ('decimal', 'binary')", name='ck_bot_settings_unit_mode'),
        sa.CheckConstraint('failure_threshold > 0', name='ck_bot_settings_failure_threshold'),
        sa.CheckConstraint('id = 1', name='ck_bot_settings_singleton'),
        sa.CheckConstraint('max_concurrent_requests > 0', name='ck_bot_settings_concurrency'),
        sa.CheckConstraint('monitoring_interval > 0', name='ck_bot_settings_monitoring_interval'),
        sa.CheckConstraint('request_timeout > 0', name='ck_bot_settings_request_timeout'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'panels',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('panel_type', sa.String(), nullable=False),
        sa.Column('panel_version', sa.String(), nullable=False),
        sa.Column('base_url', sa.String(), nullable=False),
        sa.Column('encrypted_username', sa.LargeBinary(), nullable=False),
        sa.Column('encrypted_password', sa.LargeBinary(), nullable=False),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('last_checked_at', sa.DateTime(), nullable=True),
        sa.Column('last_online_at', sa.DateTime(), nullable=True),
        sa.Column('last_error', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('online', 'offline', 'authentication_failed', 'timeout', 'unknown')", name='ck_panels_status'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'tariffs',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('panel_id', sa.Integer(), nullable=False),
        sa.Column('tariff_number', sa.Integer(), nullable=False),
        sa.Column('tariff_name', sa.String(), nullable=False),
        sa.Column('price_per_gb', sa.Integer(), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False),
        sa.CheckConstraint('is_enabled = 0 OR price_per_gb > 0', name='ck_tariffs_enabled_price'),
        sa.CheckConstraint('price_per_gb >= 0', name='ck_tariffs_price'),
        sa.CheckConstraint('tariff_number BETWEEN 1 AND 3', name='ck_tariffs_number'),
        sa.ForeignKeyConstraint(['panel_id'], ['panels.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('panel_id', 'tariff_number', name='uq_tariffs_panel_number'),
    )
    op.create_table(
        'traffic_sources',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('panel_id', sa.Integer(), nullable=False),
        sa.Column('source_type', sa.String(), nullable=False),
        sa.Column('source_identifier', sa.String(), nullable=False),
        sa.Column('source_display_name', sa.String(), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False),
        sa.CheckConstraint("source_type IN ('outbound', 'admin')", name='ck_traffic_sources_type'),
        sa.ForeignKeyConstraint(['panel_id'], ['panels.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('panel_id', 'source_type', 'source_identifier', name='uq_traffic_sources_identity'),
    )


def downgrade() -> None:
    op.drop_table('traffic_sources')
    op.drop_table('tariffs')
    op.drop_table('panels')
    op.drop_table('bot_settings')
