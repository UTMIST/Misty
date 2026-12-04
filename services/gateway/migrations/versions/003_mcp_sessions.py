"""MCP sign-in: pending authorizations, sessions and spent refresh tokens (hashes only).

Revision ID: 003
Revises: 002
Create Date: 2026-12-01
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_auth_requests",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("handle_hash", sa.Text, nullable=False, unique=True),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("redirect_uri", sa.Text, nullable=False),
        sa.Column("redirect_uri_provided_explicitly", sa.Boolean, nullable=False),
        sa.Column("code_challenge", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=True),
        sa.Column("resource", sa.Text, nullable=False),
        sa.Column("challenge_id", UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_mcp_auth_requests_expires_at", "mcp_auth_requests", ["expires_at"])
    op.create_table(
        "mcp_sessions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("person_id", UUID(as_uuid=True), nullable=False),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("environment", sa.Text, nullable=False),
        sa.Column("resource", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("code_hash", sa.Text, nullable=True, unique=True),
        sa.Column("redirect_uri", sa.Text, nullable=True),
        sa.Column(
            "redirect_uri_provided_explicitly",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("code_challenge", sa.Text, nullable=True),
        sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("access_hash", sa.Text, nullable=True, unique=True),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_hash", sa.Text, nullable=True, unique=True),
    )
    op.create_index("ix_mcp_sessions_person_id", "mcp_sessions", ["person_id"])
    op.create_index("ix_mcp_sessions_expires_at", "mcp_sessions", ["expires_at"])
    op.create_table(
        "mcp_spent_refresh",
        sa.Column("refresh_hash", sa.Text, primary_key=True),
        sa.Column(
            "session_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("spent_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_mcp_spent_refresh_session_id", "mcp_spent_refresh", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_mcp_spent_refresh_session_id", table_name="mcp_spent_refresh")
    op.drop_table("mcp_spent_refresh")
    op.drop_index("ix_mcp_sessions_expires_at", table_name="mcp_sessions")
    op.drop_index("ix_mcp_sessions_person_id", table_name="mcp_sessions")
    op.drop_table("mcp_sessions")
    op.drop_index("ix_mcp_auth_requests_expires_at", table_name="mcp_auth_requests")
    op.drop_table("mcp_auth_requests")
