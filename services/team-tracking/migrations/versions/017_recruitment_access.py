"""Add department-scoped recruitment grants.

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


def upgrade() -> None:
    op.create_table(
        "recruitment_access",
        sa.Column("person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), primary_key=True),
        sa.Column("department_id", sa.Text(), primary_key=True),
        sa.Column(
            "changed_by_person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), nullable=False
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(department_id) <= 64 AND department_id ~ '^[a-z0-9]+(-[a-z0-9]+)*$'",
            name="recruitment_access_department_id_format",
        ),
    )


def downgrade() -> None:
    op.drop_table("recruitment_access")
