"""add media_state and media_purged_at to materials for media retention tracking

Revision ID: 007_media_retention_state
Revises: 006_email_auth_verified
Create Date: 2026-12-05
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "007_media_retention_state"
down_revision: Union[str, None] = "006_email_auth_verified"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _existing_columns(bind, table_name: str) -> set[str]:
    return {col["name"] for col in sa.inspect(bind).get_columns(table_name)}


def upgrade() -> None:
    bind = op.get_bind()
    if "materials" not in _existing_tables(bind):
        return

    cols = _existing_columns(bind, "materials")
    with op.batch_alter_table("materials") as batch_op:
        if "media_state" not in cols:
            batch_op.add_column(sa.Column("media_state", sa.String(20), nullable=True))
        if "media_purged_at" not in cols:
            batch_op.add_column(sa.Column("media_purged_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if "materials" not in _existing_tables(bind):
        return

    cols = _existing_columns(bind, "materials")
    with op.batch_alter_table("materials") as batch_op:
        for col in ("media_purged_at", "media_state"):
            if col in cols:
                batch_op.drop_column(col)
