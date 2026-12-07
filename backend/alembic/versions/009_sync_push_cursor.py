"""add last_push_cursor to sync_peer_state for incremental auto-sync

Revision ID: 009_sync_push_cursor
Revises: 008_sync_tables
Create Date: 2026-12-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "009_sync_push_cursor"
down_revision: Union[str, None] = "008_sync_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("sync_peer_state")} if "sync_peer_state" in sa.inspect(bind).get_table_names() else set()
    if "sync_peer_state" in sa.inspect(bind).get_table_names() and "last_push_cursor" not in cols:
        op.add_column("sync_peer_state", sa.Column("last_push_cursor", sa.String(length=64), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if "sync_peer_state" not in sa.inspect(bind).get_table_names():
        return
    cols = {c["name"] for c in sa.inspect(bind).get_columns("sync_peer_state")}
    if "last_push_cursor" in cols:
        op.drop_column("sync_peer_state", "last_push_cursor")
