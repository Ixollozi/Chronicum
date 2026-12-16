"""MCP OAuth clients/codes and cloud skills/rules (agent_docs)

Revision ID: 010_mcp_oauth_agent_docs
Revises: 009_sync_push_cursor
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010_mcp_oauth_agent_docs"
down_revision: Union[str, None] = "009_sync_push_cursor"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    tables = _existing_tables(bind)

    if "oauth_clients" not in tables:
        op.create_table(
            "oauth_clients",
            sa.Column("client_id", sa.String(length=512), primary_key=True),
            sa.Column("client_name", sa.String(length=200), nullable=False),
            sa.Column("redirect_uris", sa.JSON(), nullable=True),
            sa.Column("kind", sa.String(length=10), nullable=False, server_default="dcr"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    if "oauth_codes" not in tables:
        op.create_table(
            "oauth_codes",
            sa.Column("code_hash", sa.String(length=64), primary_key=True),
            sa.Column("client_id", sa.String(length=512), nullable=False),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("redirect_uri", sa.Text(), nullable=False),
            sa.Column("code_challenge", sa.String(length=128), nullable=False),
            sa.Column("resource", sa.Text(), nullable=True),
            sa.Column("scope", sa.String(length=200), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_oauth_codes_user_id", "oauth_codes", ["user_id"])

    if "agent_docs" not in tables:
        op.create_table(
            "agent_docs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(length=10), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("files", sa.JSON(), nullable=True),
            sa.Column("content_hash", sa.String(length=64), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("source", sa.String(length=120), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("user_id", "kind", "name", name="uq_agent_doc"),
        )
        op.create_index("ix_agent_docs_user_id", "agent_docs", ["user_id"])
        op.create_index("ix_agent_docs_updated_at", "agent_docs", ["updated_at"])


def downgrade() -> None:
    bind = op.get_bind()
    tables = _existing_tables(bind)
    if "agent_docs" in tables:
        op.drop_index("ix_agent_docs_updated_at", table_name="agent_docs")
        op.drop_index("ix_agent_docs_user_id", table_name="agent_docs")
        op.drop_table("agent_docs")
    if "oauth_codes" in tables:
        op.drop_index("ix_oauth_codes_user_id", table_name="oauth_codes")
        op.drop_table("oauth_codes")
    if "oauth_clients" in tables:
        op.drop_table("oauth_clients")
