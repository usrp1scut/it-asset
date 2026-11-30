"""drop assets.needs_review — 信息缺口改为按数据实时推导

Revision ID: a7c3e1f9b2d4
Revises: f6a7b8c9d0e1
Create Date: 2026-11-30

"""
import sqlalchemy as sa
from alembic import op

revision = "a7c3e1f9b2d4"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_assets_needs_review", table_name="assets")
    op.drop_column("assets", "needs_review")


def downgrade() -> None:
    op.add_column(
        "assets",
        sa.Column("needs_review", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_assets_needs_review", "assets", ["needs_review"], unique=False)
