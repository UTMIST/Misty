"""SQLAlchemy Core Table definitions for the gateway's api_keys store.

This module defines TABLES, not ORM classes. All queries in
PostgresStorageAdapter use core-style expressions against these tables.
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID

metadata = MetaData()

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("name", Text, nullable=False, unique=True),
    Column("prefix", Text, nullable=False, unique=True),
    Column("key_hash", Text, nullable=False),
    Column("scopes", ARRAY(Text), nullable=False, server_default=text("ARRAY[]::text[]")),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("last_used_at", DateTime(timezone=True), nullable=True),
)

login_challenges = Table(
    "login_challenges",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("owner", Text, nullable=False),
    Column("email", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
    Column("person_id", UUID(as_uuid=True), nullable=True),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("redeemed", Boolean, nullable=False, server_default=text("false")),
    Index("ix_login_challenges_owner_email", "owner", "email"),
)

login_limits = Table(
    "login_limits",
    metadata,
    Column("bucket", Text, primary_key=True),
    Column("count", Integer, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
)

# MCP sign-in (#440). Only SHA-256 hashes of the browser handle, authorization
# code and tokens are stored, so a database copy cannot be used to sign in.
mcp_auth_requests = Table(
    "mcp_auth_requests",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("handle_hash", Text, nullable=False, unique=True),
    Column("client_id", Text, nullable=False),
    Column("redirect_uri", Text, nullable=False),
    Column("redirect_uri_provided_explicitly", Boolean, nullable=False),
    Column("code_challenge", Text, nullable=False),
    Column("state", Text, nullable=True),
    Column("resource", Text, nullable=False),
    Column("challenge_id", UUID(as_uuid=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
)

mcp_sessions = Table(
    "mcp_sessions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("person_id", UUID(as_uuid=True), nullable=False, index=True),
    Column("client_id", Text, nullable=False),
    Column("environment", Text, nullable=False),
    Column("resource", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
    Column("code_hash", Text, nullable=True, unique=True),
    Column("redirect_uri", Text, nullable=True),
    Column(
        "redirect_uri_provided_explicitly", Boolean, nullable=False, server_default=text("true")
    ),
    Column("code_challenge", Text, nullable=True),
    Column("code_expires_at", DateTime(timezone=True), nullable=True),
    Column("access_hash", Text, nullable=True, unique=True),
    Column("access_expires_at", DateTime(timezone=True), nullable=True),
    Column("refresh_hash", Text, nullable=True, unique=True),
)

# Every refresh token a session has rotated away, kept until the session ends
# so reuse of any of them, however old, can be traced to its session.
mcp_spent_refresh = Table(
    "mcp_spent_refresh",
    metadata,
    Column("refresh_hash", Text, primary_key=True),
    Column(
        "session_id",
        UUID(as_uuid=True),
        ForeignKey("mcp_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("spent_at", DateTime(timezone=True), nullable=False),
)
