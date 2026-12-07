"""add sync_tombstones and sync_peer_state for bidirectional sync

Revision ID: 008_sync_tables
Revises: 007_media_retention_state
Create Date: 2026-12-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "008_sync_tables"
down_revision: Union[str, None] = "007_media_retention_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    tables = _existing_tables(bind)

    if "sync_tombstones" not in tables:
        op.create_table(
            "sync_tombstones",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("entity_type", sa.String(length=20), nullable=False),
            sa.Column("entity_id", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.String(length=36), nullable=True),
            sa.Column("deleted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("entity_type", "entity_id", name="uq_sync_tombstone"),
        )
        op.create_index("ix_sync_tombstones_entity_type", "sync_tombstones", ["entity_type"])
        op.create_index("ix_sync_tombstones_entity_id", "sync_tombstones", ["entity_id"])
        op.create_index("ix_sync_tombstones_user_id", "sync_tombstones", ["user_id"])
        op.create_index("ix_sync_tombstones_deleted_at", "sync_tombstones", ["deleted_at"])

    if "sync_peer_state" not in tables:
        op.create_table(
            "sync_peer_state",
            sa.Column("peer_id", sa.String(length=120), primary_key=True),
            sa.Column("device_id", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("last_pull_cursor", sa.String(length=64), nullable=True),
            sa.Column("last_push_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_pull_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = _existing_tables(bind)
    if "sync_peer_state" in tables:
        op.drop_table("sync_peer_state")
    if "sync_tombstones" in tables:
        op.drop_index("ix_sync_tombstones_deleted_at", table_name="sync_tombstones")
        op.drop_index("ix_sync_tombstones_user_id", table_name="sync_tombstones")
        op.drop_index("ix_sync_tombstones_entity_id", table_name="sync_tombstones")
        op.drop_index("ix_sync_tombstones_entity_type", table_name="sync_tombstones")
        op.drop_table("sync_tombstones")
