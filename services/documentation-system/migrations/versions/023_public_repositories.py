"""Enroll public GitHub repositories and reserve daily Q&A spending.

Revision ID: 023
Revises: 022
"""

from alembic import op
import sqlalchemy as sa

revision = "023"
down_revision = "022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "public_repositories",
        sa.Column("repository_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("organization_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("generation", sa.UUID(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
    )
    op.create_table(
        "repository_daily_spend",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("reserved_cents", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("repository_daily_spend")
    op.drop_table("public_repositories")
