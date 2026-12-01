"""Remember retired GitHub link generations.

Revision ID: 015
Revises: 014
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "retired_github_generations",
        sa.Column("person_id", UUID(as_uuid=True), sa.ForeignKey("people.id"), primary_key=True),
        sa.Column("generation", UUID(as_uuid=True), primary_key=True),
    )
    op.execute(
        "INSERT INTO retired_github_generations (person_id, generation) "
        "SELECT person_id, generation FROM verified_github_identities WHERE github_id IS NULL"
    )


def downgrade():
    op.drop_table("retired_github_generations")
