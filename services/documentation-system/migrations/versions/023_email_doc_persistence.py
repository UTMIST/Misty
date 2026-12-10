"""Email-submission Google Doc archival, sharing, indexing, and removal tombstones.

Revision ID: 023
Revises: 022
Create Date: 2026-11-27
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "023"
down_revision = "022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "email_submissions",
        sa.Column("doc_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_email_submissions_doc_id",
        "email_submissions",
        "docs",
        ["doc_id"],
        ["id"],
    )
    op.add_column(
        "email_submissions",
        sa.Column("google_document_id", sa.Text(), nullable=True),
    )
    op.create_unique_constraint(
        "uq_email_submissions_google_doc_id",
        "email_submissions",
        ["google_document_id"],
    )
    op.add_column(
        "email_submissions",
        sa.Column("doc_url", sa.Text(), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column("create_attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column("create_lease_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "persistence_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column("next_reconcile_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "index_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "sharing_sync_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "submitter_share_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "audience_team_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "audience_team_labels",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "audience_group_emails",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column("google_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "google_deletions",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column(
            "removed_google_document_ids",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "email_submissions",
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "email_submissions",
        sa.Column("removed_by", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_email_submissions_reconcile",
        "email_submissions",
        ["next_attempt_at", "next_reconcile_at"],
    )
    # Schedule accepted pre-023 rows whose receipt already finished (leaving
    # next_attempt_at NULL) so retry_due() archives them immediately after upgrade.
    op.execute(
        sa.text(
            "UPDATE email_submissions "
            "SET next_attempt_at = COALESCE(next_attempt_at, created_at) "
            "WHERE status = 'accepted' "
            "AND persistence_status = 'pending' "
            "AND next_attempt_at IS NULL"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("UPDATE email_submissions SET status = 'failed' WHERE status = 'removed'"))
    op.execute(
        sa.text(
            "UPDATE email_submissions SET persistence_status = 'pending' "
            "WHERE persistence_status IN ('creating', 'create_uncertain', 'doc_created', 'shared', 'saved')"
        )
    )
    op.execute(
        sa.text(
            "UPDATE email_submissions SET persistence_status = 'failed' "
            "WHERE persistence_status IN ('inaccessible', 'removing', 'removed')"
        )
    )
    op.drop_index("ix_email_submissions_reconcile", table_name="email_submissions")
    op.drop_column("email_submissions", "removed_by")
    op.drop_column("email_submissions", "removed_at")
    op.drop_column("email_submissions", "removed_google_document_ids")
    op.drop_column("email_submissions", "google_deletions")
    op.drop_column("email_submissions", "google_deleted_at")
    op.drop_column("email_submissions", "audience_group_emails")
    op.drop_column("email_submissions", "audience_team_labels")
    op.drop_column("email_submissions", "audience_team_ids")
    op.drop_column("email_submissions", "submitter_share_active")
    op.drop_column("email_submissions", "sharing_sync_pending")
    op.drop_column("email_submissions", "index_pending")
    op.drop_column("email_submissions", "next_reconcile_at")
    op.drop_column("email_submissions", "persistence_attempts")
    op.drop_column("email_submissions", "create_lease_until")
    op.drop_column("email_submissions", "create_attempt_id")
    op.drop_column("email_submissions", "doc_url")
    op.drop_constraint("uq_email_submissions_google_doc_id", "email_submissions", type_="unique")
    op.drop_column("email_submissions", "google_document_id")
    op.drop_constraint("fk_email_submissions_doc_id", "email_submissions", type_="foreignkey")
    op.drop_column("email_submissions", "doc_id")
