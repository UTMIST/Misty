"""Persist GitHub membership sync approval and reconciliation status.

Revision ID: 019
Revises: 018
Create Date: 2026-12-08
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "team_github_membership_sync",
        sa.Column(
            "team_id",
            UUID(as_uuid=True),
            sa.ForeignKey("team_github_mappings.team_id"),
            primary_key=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("reviewed_fingerprint", sa.Text()),
        sa.Column(
            "approved_add_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("first_write", JSONB()),
        sa.Column("retry_cursor", JSONB()),
        sa.Column(
            "protected_github_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("run", JSONB()),
        sa.Column("updated_by", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("team_github_membership_sync")
