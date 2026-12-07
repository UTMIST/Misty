"""SQLAlchemy Core Table definitions for the documentation-system schema."""

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Computed,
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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID

metadata = MetaData()

source_refresh_run = Table(
    "source_refresh_run",
    metadata,
    Column("singleton", Boolean, primary_key=True),
    Column("run_id", UUID(as_uuid=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    CheckConstraint("singleton", name="ck_source_refresh_run_singleton"),
)

vocabulary_runs = Table(
    "vocabulary_runs",
    metadata,
    Column("week", Date, primary_key=True),
    Column("completed_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("embedding_model", Text, nullable=False),
    Column("snapshot_id", Text, nullable=False),
    Column("rule_versions", JSONB, nullable=False),
    Column("candidates", JSONB, nullable=False),
    Column("additions", JSONB, nullable=False),
    Column("removals", JSONB, nullable=False),
)

sources = Table(
    "sources",
    metadata,
    Column("id", Text, primary_key=True),  # slug PK
    Column("label", Text, nullable=False),
    Column("url_patterns", ARRAY(Text), nullable=False, server_default=text("ARRAY[]::text[]")),
    Column("requires_auth", Boolean, nullable=False, server_default=text("false")),
    Column("has_api", Boolean, nullable=False, server_default=text("false")),
    Column("content_fetch_enabled", Boolean, nullable=False, server_default=text("false")),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
)

docs = Table(
    "docs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("url", Text, nullable=False),
    Column("url_normalized", Text, nullable=False),
    Column("title", Text, nullable=True),
    Column(
        "source_id", Text, ForeignKey("sources.id"), nullable=False, server_default=text("'web'")
    ),
    Column("description", Text, nullable=True),
    Column("owning_team_id", UUID(as_uuid=True), nullable=True),
    Column("owning_team_label", Text, nullable=True),
    Column("owning_person_id", UUID(as_uuid=True), nullable=True),
    Column("owning_person_label", Text, nullable=True),
    Column("content_snapshot", Text, nullable=True),
    Column("fetched_at", DateTime(timezone=True), nullable=True),
    Column("purged_at", DateTime(timezone=True), nullable=True),
    Column("source_access_synced_at", DateTime(timezone=True), nullable=True),
    Column("source_access_attempted_at", DateTime(timezone=True), nullable=True),
    Column("active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index("ix_docs_url_normalized", "url_normalized"),
    # At most one active doc per normalized URL. Enforces the dedup invariant at
    # the DB level so a concurrent read-then-insert can't create two active
    # rows for the same URL (bug #11). Inactive (soft-removed) rows are exempt,
    # so a URL can be re-catalogued after removal. Mirrors migration 004.
    Index(
        "uq_docs_url_normalized_active",
        "url_normalized",
        unique=True,
        postgresql_where=text("active"),
    ),
    Index("ix_docs_owning_team", "owning_team_id"),
    Index("ix_docs_owning_person", "owning_person_id"),
    Index("ix_docs_source", "source_id"),
)

# Migration-owned rollback data; application adapters never read or write it.
doc_source_url_backfill = Table(
    "doc_source_url_backfill",
    metadata,
    Column(
        "doc_id", UUID(as_uuid=True), ForeignKey("docs.id", ondelete="CASCADE"), primary_key=True
    ),
    Column("original_url", Text, nullable=False),
    Column("replacement_url", Text, nullable=False),
)

doc_tags = Table(
    "doc_tags",
    metadata,
    Column("doc_id", UUID(as_uuid=True), ForeignKey("docs.id", ondelete="CASCADE"), nullable=False),
    Column("tag", Text, nullable=False),
    UniqueConstraint("doc_id", "tag", name="uq_doc_tags_doc_tag"),
    Index("ix_doc_tags_tag", "tag"),
)

doc_grants = Table(
    "doc_grants",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("doc_id", UUID(as_uuid=True), ForeignKey("docs.id", ondelete="CASCADE"), nullable=False),
    Column("grantee_type", Text, nullable=False),
    Column("grantee_id", UUID(as_uuid=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    Column("origin", Text, nullable=False, server_default=text("'manual'")),
    Column("source_permission_id", Text, nullable=True),
    Column("source_principal", Text, nullable=True),
    Column("source_role", Text, nullable=True),
    Column("source_inherited", Boolean, nullable=False, server_default=text("false")),
    Column("source_expires_at", DateTime(timezone=True), nullable=True),
    Column(
        "source_inherited_from",
        ARRAY(Text),
        nullable=False,
        server_default=text("ARRAY[]::text[]"),
    ),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    CheckConstraint(
        "(grantee_type = 'org' AND grantee_id IS NULL) OR "
        "(grantee_type IN ('person', 'team') AND grantee_id IS NOT NULL)",
        name="ck_doc_grants_grantee_shape",
    ),
    Index("ix_doc_grants_doc", "doc_id"),
    Index(
        "uq_doc_grants_manual_grantee",
        "doc_id",
        "grantee_type",
        "grantee_id",
        unique=True,
        postgresql_where=text("origin = 'manual' AND grantee_id IS NOT NULL"),
    ),
    Index(
        "uq_doc_grants_org",
        "doc_id",
        unique=True,
        postgresql_where=text("origin = 'manual' AND grantee_type = 'org'"),
    ),
    Index(
        "uq_doc_grants_source_permission",
        "doc_id",
        "origin",
        "source_permission_id",
        "grantee_type",
        "grantee_id",
        unique=True,
        postgresql_where=text("origin <> 'manual'"),
    ),
)

doc_content = Table(
    "doc_content",
    metadata,
    Column(
        "doc_id",
        UUID(as_uuid=True),
        ForeignKey("docs.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("content_text", Text, nullable=False),
    # sha256 hex of content_text — cheap change detection so a future RAG layer
    # re-embeds only when the text actually changed.
    Column("content_hash", Text, nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
)

doc_chunks = Table(
    "doc_chunks",
    metadata,
    Column(
        "doc_id", UUID(as_uuid=True), ForeignKey("docs.id", ondelete="CASCADE"), primary_key=True
    ),
    # One complete set per (doc, model): during a re-embed (#209) the target
    # model's set is built beside the one search serves (migration 017).
    Column("embedding_model", Text, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("chunk_text", Text, nullable=False),
    Column("start_offset", Integer, nullable=False),
    Column("end_offset", Integer, nullable=False),
    Column("source_content_hash", Text, nullable=False),
    # NULL on pre-fingerprint chunks: keep them available but queue a refresh.
    Column("source_title_hash", Text, nullable=True),
    Column("embedding", VECTOR(1536), nullable=False),
    Column("dimensions", Integer, nullable=False),
    Column(
        "search_vector",
        TSVECTOR,
        Computed("to_tsvector('simple'::regconfig, chunk_text)", persisted=True),
        nullable=False,
    ),
    CheckConstraint("ordinal >= 0", name="ck_doc_chunks_ordinal"),
    CheckConstraint(
        "start_offset >= 0 AND end_offset > start_offset "
        "AND char_length(chunk_text) = end_offset - start_offset",
        name="ck_doc_chunks_offsets",
    ),
    CheckConstraint("source_content_hash ~ '^[0-9a-f]{64}$'", name="ck_doc_chunks_content_hash"),
    CheckConstraint("source_title_hash ~ '^[0-9a-f]{64}$'", name="ck_doc_chunks_title_hash"),
    CheckConstraint("embedding_model ~ '[^[:space:]]'", name="ck_doc_chunks_model"),
    CheckConstraint("dimensions = 1536", name="ck_doc_chunks_dimensions"),
    # Exact vector scans initially (#208); the PK serves per-document reads.
    Index("ix_doc_chunks_search_vector", "search_vector", postgresql_using="gin"),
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


meeting_records = Table(
    "meeting_records",
    metadata,
    Column("failed_at", DateTime(timezone=True), nullable=True),
    Column("meeting_id", UUID(as_uuid=True), primary_key=True),
    Column("payload_hash", Text, nullable=False),
    Column("accept_traceparent", Text, nullable=True),
    Column("accept_traffic", Text, nullable=True),
    Column("version", Integer, nullable=False),
    Column("doc_id", UUID(as_uuid=True), ForeignKey("docs.id"), nullable=True),
    Column("google_document_id", Text, nullable=True, unique=True),
    Column("google_deleted_at", DateTime(timezone=True), nullable=True),
    Column("google_deletions", JSONB, nullable=False, server_default=text("'{}'")),
    Column("removed_google_document_ids", ARRAY(Text), nullable=False, server_default=text("'{}'")),
    Column("index_pending", Boolean, nullable=False, server_default=text("false")),
    Column("doc_url", Text, nullable=True),
    Column("guild_id", Text, nullable=True),
    Column("text_channel_id", Text, nullable=True),
    Column("voice_channel_id", Text, nullable=True),
    Column("requester_discord_id", Text, nullable=True),
    Column("title", Text, nullable=True),
    Column("summary", Text, nullable=True),
    Column("last_error", Text, nullable=True),
    Column("discord_message_id", Text, nullable=True),
    Column("removed_by", Text, nullable=True),
    Column("requester_person_id", UUID(as_uuid=True), nullable=True),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("ended_at", DateTime(timezone=True), nullable=True),
    Column("generated_at", DateTime(timezone=True), nullable=True),
    Column("create_lease_until", DateTime(timezone=True), nullable=True),
    Column("next_reconcile_at", DateTime(timezone=True), nullable=True),
    Column("next_attempt_at", DateTime(timezone=True), nullable=True),
    Column("removed_at", DateTime(timezone=True), nullable=True),
    Column("participants", JSONB, nullable=False),
    Column("decisions", JSONB, nullable=False),
    Column("action_items", JSONB, nullable=False),
    Column("audience_team_ids", ARRAY(UUID(as_uuid=True)), nullable=False),
    Column("audience_group_emails", ARRAY(Text), nullable=False),
    Column("pending_payload", JSONB(none_as_null=True), nullable=True),
    Column("persistence_status", Text, nullable=False),
    Column("create_attempt_id", UUID(as_uuid=True), nullable=True),
    Column("attempts", Integer, nullable=False),
    Column("delivery_status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Index("ix_meeting_records_due", "next_attempt_at", "next_reconcile_at"),
)

email_poll_run = Table(
    "email_poll_run",
    metadata,
    Column("singleton", Boolean, primary_key=True),
    Column("run_id", UUID(as_uuid=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("created_by", Text, nullable=False),
    CheckConstraint("singleton", name="ck_email_poll_run_singleton"),
)

email_inbox_state = Table(
    "email_inbox_state",
    metadata,
    Column("mailbox_identity", Text, primary_key=True),
    Column("watermark_at", DateTime(timezone=True), nullable=False),
    Column("scan_after_at", DateTime(timezone=True), nullable=True),
    Column("scan_started_at", DateTime(timezone=True), nullable=True),
    Column("scan_page_token", Text, nullable=True),
    Column("scan_had_failures", Boolean, nullable=False, server_default=text("false")),
    Column(
        "scan_deferred_ids",
        ARRAY(Text),
        nullable=False,
        server_default=text("ARRAY[]::text[]"),
    ),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Column("updated_by", Text, nullable=False),
)

email_submissions = Table(
    "email_submissions",
    metadata,
    Column("submission_id", UUID(as_uuid=True), primary_key=True),
    Column("version", Integer, nullable=False),
    Column("mailbox_identity", Text, nullable=False),
    Column("gmail_message_id", Text, nullable=False),
    Column("gmail_thread_id", Text, nullable=False),
    Column("outer_message_id", Text, nullable=True),
    Column("submitter_person_id", UUID(as_uuid=True), nullable=False),
    Column("submitter_label", Text, nullable=True),
    Column("verified_sender_email", Text, nullable=False),
    Column("auth_mechanism", Text, nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("subject", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("persistence_status", Text, nullable=False),
    Column("doc_id", UUID(as_uuid=True), ForeignKey("docs.id"), nullable=True),
    Column("google_document_id", Text, nullable=True, unique=True),
    Column("doc_url", Text, nullable=True),
    Column("create_attempt_id", UUID(as_uuid=True), nullable=True),
    Column("create_lease_until", DateTime(timezone=True), nullable=True),
    Column("persistence_attempts", Integer, nullable=False, server_default=text("0")),
    Column("next_reconcile_at", DateTime(timezone=True), nullable=True),
    Column("index_pending", Boolean, nullable=False, server_default=text("false")),
    Column("sharing_sync_pending", Boolean, nullable=False, server_default=text("false")),
    Column("submitter_share_active", Boolean, nullable=False, server_default=text("true")),
    Column(
        "audience_team_ids", ARRAY(UUID(as_uuid=True)), nullable=False, server_default=text("'{}'")
    ),
    Column("audience_team_labels", ARRAY(Text), nullable=False, server_default=text("'{}'")),
    Column("audience_group_emails", ARRAY(Text), nullable=False, server_default=text("'{}'")),
    Column("google_deleted_at", DateTime(timezone=True), nullable=True),
    Column("google_deletions", JSONB, nullable=False, server_default=text("'{}'")),
    Column(
        "removed_google_document_ids",
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'"),
    ),
    Column("removed_at", DateTime(timezone=True), nullable=True),
    Column("removed_by", Text, nullable=True),
    Column("delimiter_detected", Boolean, nullable=False, server_default=text("false")),
    Column("truncated", Boolean, nullable=False, server_default=text("false")),
    Column("omitted_attachment_count", Integer, nullable=False, server_default=text("0")),
    Column("warnings", ARRAY(Text), nullable=False, server_default=text("ARRAY[]::text[]")),
    Column("pending_payload", JSONB(none_as_null=True), nullable=True),
    Column("failed_at", DateTime(timezone=True), nullable=True),
    Column("receipt_status", Text, nullable=False),
    Column("receipt_attempt_id", UUID(as_uuid=True), nullable=True),
    Column("receipt_lease_until", DateTime(timezone=True), nullable=True),
    Column("receipt_attempts", Integer, nullable=False, server_default=text("0")),
    Column("receipt_sent_at", DateTime(timezone=True), nullable=True),
    Column("receipt_gmail_message_id", Text, nullable=True),
    Column("failure_notice_status", Text, nullable=False, server_default=text("'none'")),
    Column("failure_notice_attempt_id", UUID(as_uuid=True), nullable=True),
    Column("failure_notice_lease_until", DateTime(timezone=True), nullable=True),
    Column("failure_notice_attempts", Integer, nullable=False, server_default=text("0")),
    Column("failure_notice_sent_at", DateTime(timezone=True), nullable=True),
    Column("failure_notice_gmail_message_id", Text, nullable=True),
    Column("next_attempt_at", DateTime(timezone=True), nullable=True),
    Column("last_error", Text, nullable=True),
    Column("notification_last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    UniqueConstraint(
        "mailbox_identity",
        "gmail_message_id",
        name="uq_email_submissions_mailbox_gmail_msg",
    ),
    Index(
        "uq_email_submissions_submitter_outer_msgid",
        "mailbox_identity",
        "submitter_person_id",
        "outer_message_id",
        unique=True,
        postgresql_where=text("outer_message_id IS NOT NULL"),
    ),
    Index("ix_email_submissions_submitter", "submitter_person_id", "created_at"),
    Index("ix_email_submissions_due", "next_attempt_at"),
    Index("ix_email_submissions_reconcile", "next_attempt_at", "next_reconcile_at"),
)

email_processed_messages = Table(
    "email_processed_messages",
    metadata,
    Column("mailbox_identity", Text, primary_key=True),
    Column("gmail_message_id", Text, primary_key=True),
    Column("outcome", Text, nullable=False),
    Column(
        "submission_id",
        UUID(as_uuid=True),
        ForeignKey("email_submissions.submission_id", ondelete="SET NULL"),
        nullable=True,
    ),
    Column("processed_at", DateTime(timezone=True), nullable=False),
    Index("ix_email_processed_messages_at", "processed_at"),
)

email_outbound_sends = Table(
    "email_outbound_sends",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("person_id", UUID(as_uuid=True), nullable=False),
    Column("sent_at", DateTime(timezone=True), nullable=False),
    Index("ix_email_outbound_sends_sent_at", "sent_at"),
    Index("ix_email_outbound_sends_person_sent_at", "person_id", "sent_at"),
)
