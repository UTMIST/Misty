"""SQLAlchemy Core Table definitions for the team-tracking base schema.

This module defines TABLES, not ORM classes. All queries in
PostgresStorageAdapter use core-style expressions against these tables.
"""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, JSONB, UUID
from sqlalchemy.dialects.postgresql import ExcludeConstraint

metadata = MetaData()

people = Table(
    "people",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("display_name", Text, nullable=False),
    Column("primary_email", CITEXT, nullable=False, unique=True),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("access_level", Text, nullable=False, server_default=text("'member'")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

teams = Table(
    "teams",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("slug", Text, nullable=False, unique=True),
    Column("label", Text, nullable=False),
    Column("description", Text, nullable=True),
    Column("parent_id", UUID(as_uuid=True), ForeignKey("teams.id"), nullable=True),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

role_kinds = Table(
    "role_kinds",
    metadata,
    Column("id", Text, primary_key=True),  # slug PK
    Column("label", Text, nullable=False),
    Column("description", Text, nullable=True),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

team_memberships = Table(
    "team_memberships",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False),
    Column(
        "role_kind_id",
        Text,
        ForeignKey("role_kinds.id"),
        nullable=False,
        server_default=text("'member'"),
    ),
    Column("is_team_admin", Boolean, nullable=False, server_default=text("false")),
    Column("started_at", Date, nullable=False, server_default=text("CURRENT_DATE")),
    Column("ended_at", Date, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index("ix_team_memberships_team_ended", "team_id", "ended_at"),
    Index("ix_team_memberships_person_ended", "person_id", "ended_at"),
    Index("ix_team_memberships_dates", "started_at", "ended_at"),
    # Temporal non-overlap: a person cannot have two memberships in the same team
    # whose active date ranges overlap. Enforced with a gist EXCLUDE constraint
    # backed by btree_gist. daterange upper bound is exclusive, so ending someone
    # and re-adding them on the same day is allowed. Created in migration 007;
    # the extension + backfill live there (declaring it here keeps the model in
    # sync but does NOT create the btree_gist extension by itself).
    ExcludeConstraint(
        ("person_id", "="),
        ("team_id", "="),
        (text("daterange(started_at, COALESCE(ended_at, 'infinity'::date))"), "&&"),
        name="team_memberships_no_overlap",
        using="gist",
    ),
)

recruitment_roles = Table(
    "recruitment_roles",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

recruitment_grants = Table(
    "recruitment_grants",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("role_id", UUID(as_uuid=True), ForeignKey("recruitment_roles.id"), nullable=False),
    Column("granted_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("revoked_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index(
        "uq_recruitment_grants_current",
        "person_id",
        "role_id",
        unique=True,
        postgresql_where=text("revoked_at IS NULL"),
    ),
)

cms_roles = Table(
    "cms_roles",
    metadata,
    Column("id", Text, primary_key=True),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

cms_grants = Table(
    "cms_grants",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("role_id", Text, ForeignKey("cms_roles.id"), nullable=False),
    Column("granted_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("revoked_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index(
        "uq_cms_grants_current",
        "person_id",
        "role_id",
        unique=True,
        postgresql_where=text("revoked_at IS NULL"),
    ),
)

compute_bans = Table(
    "compute_bans",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("reason", Text, nullable=False),
    Column("banned_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("lifted_at", DateTime(timezone=True), nullable=True),
    Column("lifted_by_person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index(
        "uq_compute_bans_current",
        "person_id",
        unique=True,
        postgresql_where=text("lifted_at IS NULL"),
    ),
)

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

providers = Table(
    "providers",
    metadata,
    Column("id", Text, primary_key=True),  # slug PK
    Column("label", Text, nullable=False),
    Column("description", Text, nullable=True),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

person_identifiers = Table(
    "person_identifiers",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), nullable=False),
    Column("provider", Text, ForeignKey("providers.id"), nullable=False),
    Column("external_id", Text, nullable=False),
    Column("handle", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    # One account per provider per person (except email, which is multi-valued);
    # and one account maps to one person. The (provider, external_id) unique
    # index also powers the reverse lookup, so no separate Index is needed.
    UniqueConstraint("provider", "external_id", name="uq_person_identifiers_provider_external"),
)

Index(
    "uq_person_identifiers_person_provider",
    person_identifiers.c.person_id,
    person_identifiers.c.provider,
    unique=True,
    postgresql_where=text("provider <> 'email'"),
)

# Teams whose documents may inform answers in a Discord channel. Current state,
# like person_identifiers: a replace deletes the old rows. The composite PK
# also serves the (guild_id, channel_id) lookup.
channel_team_access = Table(
    "channel_team_access",
    metadata,
    Column("guild_id", Text, primary_key=True),
    Column("channel_id", Text, primary_key=True),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
)

# Each team's managed Google Group and its last sync outcome. Google is the
# authority for who is actually in the group; this row records the mapping
# and whether the last reconcile converged.
team_google_groups = Table(
    "team_google_groups",
    metadata,
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), primary_key=True),
    Column("group_email", Text, nullable=False),
    Column("group_name", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("last_error", Text, nullable=True),
    Column("last_synced_at", DateTime(timezone=True), nullable=True),
    Column("rejected_additions", ARRAY(Text), nullable=False, server_default=text("'{}'")),
    Column("roster_checked_at", DateTime(timezone=True), nullable=True),
    Column("pending_changes", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    CheckConstraint(
        "status IN ('synced', 'needs_external_members', 'failed')",
        name="ck_team_google_groups_status",
    ),
)


team_github_mappings = Table(
    "team_github_mappings",
    metadata,
    Column("attempt_id", UUID(as_uuid=True), nullable=True),
    Column("team_id", UUID(as_uuid=True), ForeignKey("teams.id"), primary_key=True),
    Column("organization_id", Text, nullable=False),
    Column("github_team_id", Text, nullable=True),
    Column("slug", Text),
    Column("name", Text),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    UniqueConstraint("organization_id", "github_team_id", name="uq_github_team_identity"),
    CheckConstraint(
        "status IN ('pending', 'retryable', 'active', 'inactive')", name="ck_github_mapping_status"
    ),
)


verified_github_identities = Table(
    "verified_github_identities",
    metadata,
    Column(
        "generation",
        UUID(as_uuid=True),
        nullable=False,
        server_default=text("'00000000-0000-0000-0000-000000000000'::uuid"),
    ),
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), primary_key=True),
    Column("github_id", Text, nullable=True, unique=True),
    Column("login", Text, nullable=True),
    Column("verified_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_by", Text, nullable=False),
)


retired_github_generations = Table(
    "retired_github_generations",
    metadata,
    Column("person_id", UUID(as_uuid=True), ForeignKey("people.id"), primary_key=True),
    Column("generation", UUID(as_uuid=True), primary_key=True),
)
