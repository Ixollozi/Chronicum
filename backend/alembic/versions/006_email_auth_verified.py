"""verified email normalization and unique index for email+password backup login

Revision ID: 006_email_auth_verified
Revises: 005_revoked_tokens
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006_email_auth_verified"
down_revision: Union[str, None] = "005_revoked_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _existing_columns(bind, table_name: str) -> set[str]:
    return {col["name"] for col in sa.inspect(bind).get_columns(table_name)}


def _existing_indexes(bind, table_name: str) -> set[str]:
    return {idx["name"] for idx in sa.inspect(bind).get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    false_default = sa.text("false") if is_pg else sa.text("0")
    true_literal = "TRUE" if is_pg else "1"

    if "users" not in _existing_tables(bind):
        return

    u_cols = _existing_columns(bind, "users")
    with op.batch_alter_table("users") as batch_op:
        if "email_norm" not in u_cols:
            batch_op.add_column(sa.Column("email_norm", sa.String(320), nullable=True))
        if "email_verified" not in u_cols:
            batch_op.add_column(
                sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=false_default)
            )

    bind.execute(
        sa.text(
            f"UPDATE users SET email_norm = LOWER(TRIM(email)), email_verified = {true_literal} "
            "WHERE google_sub IS NOT NULL AND email IS NOT NULL AND TRIM(email) != '' "
            "AND email_norm IS NULL"
        )
    )

    if "ix_users_email_norm" not in _existing_indexes(bind, "users"):
        op.create_index("ix_users_email_norm", "users", ["email_norm"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    if "users" not in _existing_tables(bind):
        return

    if "ix_users_email_norm" in _existing_indexes(bind, "users"):
        op.drop_index("ix_users_email_norm", table_name="users")

    u_cols = _existing_columns(bind, "users")
    with op.batch_alter_table("users") as batch_op:
        for col in ("email_verified", "email_norm"):
            if col in u_cols:
                batch_op.drop_column(col)
