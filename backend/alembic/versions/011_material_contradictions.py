"""Card claims, self-conflict and confirmed contradictions (materials)

Revision ID: 011_material_contradictions
Revises: 010_mcp_oauth_agent_docs
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011_material_contradictions"
down_revision: Union[str, None] = "010_mcp_oauth_agent_docs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("materials")}
    if "claims" not in cols:
        op.add_column("materials", sa.Column("claims", sa.JSON(), nullable=True))
    if "self_conflict" not in cols:
        op.add_column("materials", sa.Column("self_conflict", sa.Text(), nullable=True))
    if "contradictions" not in cols:
        op.add_column("materials", sa.Column("contradictions", sa.JSON(), nullable=True))
    if "contradiction_scan" not in cols:
        op.add_column("materials", sa.Column("contradiction_scan", sa.JSON(), nullable=True))
    if "fact_check_result" not in cols:
        op.add_column("materials", sa.Column("fact_check_result", sa.JSON(), nullable=True))


def downgrade() -> None:
    # Data-keeping: columns are left in place so no saved card data is lost.
    pass
