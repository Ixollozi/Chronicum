"""revoked session JWTs for single-token logout

Revision ID: 005_revoked_tokens
Revises: 004_password_auth_isolation
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_revoked_tokens"
down_revision: Union[str, None] = "004_password_auth_isolation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    now_default = sa.text("now()") if is_pg else sa.text("CURRENT_TIMESTAMP")
    inspector = sa.inspect(bind)
    if "revoked_tokens" in inspector.get_table_names():
        return
    op.create_table(
        "revoked_tokens",
        sa.Column("token_key", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), server_default=now_default),
    )
    op.create_index("ix_revoked_tokens_user_id", "revoked_tokens", ["user_id"])
    op.create_index("ix_revoked_tokens_expires_at", "revoked_tokens", ["expires_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if "revoked_tokens" in sa.inspect(bind).get_table_names():
        op.drop_index("ix_revoked_tokens_expires_at", table_name="revoked_tokens")
        op.drop_index("ix_revoked_tokens_user_id", table_name="revoked_tokens")
        op.drop_table("revoked_tokens")
