"""Add CMS roles and grant history.

Revision ID: 017
Revises: 016
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def _audit_columns():
    return (
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("updated_by", sa.Text, nullable=False),
    )


def upgrade() -> None:
    op.create_table(
        "cms_roles",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("team_id", UUID(as_uuid=True), sa.ForeignKey("teams.id"), nullable=False),
        *_audit_columns(),
    )
    op.create_table(
        "cms_grants",
        sa.Column(
            "id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), nullable=False),
        sa.Column("role_id", sa.Text, sa.ForeignKey("cms_roles.id"), nullable=False),
        sa.Column(
            "granted_by_person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), nullable=False
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "revoked_by_person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), nullable=True
        ),
        *_audit_columns(),
    )
    op.create_index(
        "uq_cms_grants_current",
        "cms_grants",
        ["person_id", "role_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("cms_grants")
    op.drop_table("cms_roles")
