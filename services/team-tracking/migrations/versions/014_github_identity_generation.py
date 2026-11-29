"""Fence verified GitHub identity deletion by link generation.

Revision ID: 014
Revises: 013
Create Date: 2026-11-28
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "verified_github_identities",
        sa.Column(
            "generation",
            UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("'00000000-0000-0000-0000-000000000000'::uuid"),
        ),
    )


def downgrade():
    op.drop_column("verified_github_identities", "generation")
