"""password auth, multi-user isolation, recovery codes, settings, daily quotas

Revision ID: 004_password_auth_isolation
Revises: 003_sync_full_schema
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "004_password_auth_isolation"
down_revision: Union[str, None] = "003_sync_full_schema"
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
    now_default = sa.text("now()") if is_pg else sa.text("CURRENT_TIMESTAMP")
    false_default = sa.text("false") if is_pg else sa.text("0")

    tables = _existing_tables(bind)

    if "users" in tables:
        u_cols = _existing_columns(bind, "users")
        u_idx = _existing_indexes(bind, "users")
        with op.batch_alter_table("users") as batch_op:
            batch_op.alter_column("google_sub", existing_type=sa.String(64), nullable=True)
            batch_op.alter_column("email", existing_type=sa.String(320), nullable=True)
            if "username" not in u_cols:
                batch_op.add_column(sa.Column("username", sa.String(64), nullable=True))
            if "username_norm" not in u_cols:
                batch_op.add_column(sa.Column("username_norm", sa.String(64), nullable=True))
            if "password_hash" not in u_cols:
                batch_op.add_column(sa.Column("password_hash", sa.String(512), nullable=True))
            if "is_owner" not in u_cols:
                batch_op.add_column(
                    sa.Column("is_owner", sa.Boolean(), nullable=False, server_default=false_default)
                )
            if "failed_login_count" not in u_cols:
                batch_op.add_column(
                    sa.Column("failed_login_count", sa.Integer(), nullable=False, server_default="0")
                )
            if "locked_until" not in u_cols:
                batch_op.add_column(sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
            if "password_updated_at" not in u_cols:
                batch_op.add_column(sa.Column("password_updated_at", sa.DateTime(timezone=True), nullable=True))

        u_idx_after = _existing_indexes(bind, "users")
        if "ix_users_username_norm" not in u_idx_after:
            op.create_index("ix_users_username_norm", "users", ["username_norm"], unique=True)
        if "ix_users_is_owner" not in u_idx_after:
            op.create_index("ix_users_is_owner", "users", ["is_owner"])

    if "user_recovery_codes" not in tables:
        op.create_table(
            "user_recovery_codes",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("code_hash", sa.String(512), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=now_default),
        )
        op.create_index("ix_user_recovery_codes_user_id", "user_recovery_codes", ["user_id"])

    if "user_settings" not in tables:
        op.create_table(
            "user_settings",
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("key", sa.String(100), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
        )

    if "user_daily_usage" not in tables:
        op.create_table(
            "user_daily_usage",
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("day", sa.String(10), primary_key=True),
            sa.Column("materials_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("llm_calls_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("upload_bytes", sa.Integer(), nullable=False, server_default="0"),
        )

    for tbl in ("api_keys", "corrections", "search_feedback"):
        if tbl in tables:
            cols = _existing_columns(bind, tbl)
            if "user_id" not in cols:
                op.add_column(tbl, sa.Column("user_id", sa.String(36), nullable=True))
            idx_name = f"ix_{tbl}_user_id"
            if idx_name not in _existing_indexes(bind, tbl):
                op.create_index(idx_name, tbl, ["user_id"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = _existing_tables(bind)

    for tbl in ("search_feedback", "corrections", "api_keys"):
        if tbl in tables:
            idx_name = f"ix_{tbl}_user_id"
            if idx_name in _existing_indexes(bind, tbl):
                op.drop_index(idx_name, table_name=tbl)
            if "user_id" in _existing_columns(bind, tbl):
                with op.batch_alter_table(tbl) as batch_op:
                    batch_op.drop_column("user_id")

    for tbl in ("user_daily_usage", "user_settings", "user_recovery_codes"):
        if tbl in tables:
            op.drop_table(tbl)

    if "users" in tables:
        for idx_name in ("ix_users_is_owner", "ix_users_username_norm"):
            if idx_name in _existing_indexes(bind, "users"):
                op.drop_index(idx_name, table_name="users")
        u_cols = _existing_columns(bind, "users")
        with op.batch_alter_table("users") as batch_op:
            for col in (
                "password_updated_at",
                "locked_until",
                "failed_login_count",
                "is_owner",
                "password_hash",
                "username_norm",
                "username",
            ):
                if col in u_cols:
                    batch_op.drop_column(col)
