"""Migration 023 round-trip preserves email submissions and catalog data."""

from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, select, text

from contracts.email import EmailSubmission
from src.config import Settings, get_settings
from src.email_submissions import EmailSubmissions
from src.storage.postgres import PostgresStorageAdapter
from src.storage.schema import docs, email_submissions
from tests.chunk_storage_cases import make_doc
from tests.email_pipeline_cases import ALICE_ID, FakeEmailDocWriter, FakePipelineDirectory
from tests.email_submission_cases import Clock, MAILBOX
from tests.fake_embedder import FakeEmbedder

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PG_TESTS") != "1" or os.environ.get("RUN_PG_MIGRATION_TESTS") != "1",
    reason="requires disposable Postgres and both migration opt-ins",
)


def test_migration_023_round_trip_preserves_submissions_and_catalog():
    engine = create_engine(get_settings().database_url)
    cfg = Config("alembic.ini")
    cfg.set_main_option("script_location", "migrations")
    adapter = PostgresStorageAdapter(engine)
    doc = make_doc(adapter)
    now = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc)
    sub_id = uuid4()
    legacy_sub_id = uuid4()
    legacy_doc_id = None
    try:
        sub = EmailSubmission(
            submission_id=sub_id,
            mailbox_identity="misty@utmist.ca",
            gmail_message_id="msg_m023",
            gmail_thread_id="thr_m023",
            outer_message_id="<m023@utmist.ca>",
            submitter_person_id=uuid4(),
            submitter_label="Alice",
            verified_sender_email="alice@utmist.ca",
            auth_mechanism="dmarc_pass",
            received_at=now,
            subject="Fwd: Migration 023",
            persistence_status="saved",
            doc_id=doc.id,
            google_document_id="gdoc_m023",
            doc_url="https://docs.google.com/document/d/gdoc_m023/edit",
            created_at=now,
            updated_at=now,
            created_by="test",
            updated_by="test",
        )
        stored, created = adapter.put_email_submission(sub)
        assert created is True
        assert adapter.get_email_submission_by_google_id("gdoc_m023") == stored

        command.downgrade(cfg, "022")
        cols_022 = {c["name"] for c in inspect(engine).get_columns("email_submissions")}
        assert "google_document_id" not in cols_022
        assert "audience_team_ids" not in cols_022
        assert "sharing_sync_pending" not in cols_022
        with engine.begin() as conn:
            p_status = conn.execute(
                select(email_submissions.c.persistence_status).where(
                    email_submissions.c.submission_id == sub_id
                )
            ).scalar_one()
            assert p_status == "pending"

            # Insert an authentic pre-023 accepted row whose receipt already completed
            # (status='accepted', persistence_status='pending', receipt_status='sent', next_attempt_at=NULL).
            conn.execute(
                text(
                    """
                    INSERT INTO email_submissions (
                        submission_id, mailbox_identity, gmail_message_id, gmail_thread_id,
                        outer_message_id, submitter_person_id, submitter_label,
                        verified_sender_email, auth_mechanism, received_at, subject,
                        status, persistence_status, receipt_status, receipt_attempts,
                        failure_notice_status, failure_notice_attempts, next_attempt_at,
                        pending_payload, version, created_at, updated_at, created_by, updated_by
                    ) VALUES (
                        :submission_id, :mailbox_identity, 'msg_legacy_022', 'thr_legacy_022',
                        '<legacy-022@utmist.ca>', :submitter_person_id, 'Alice',
                        'alice@utmist.ca', 'dmarc_pass', :now, 'Fwd: Pre-023 Legacy Forward',
                        'accepted', 'pending', 'sent', 1,
                        'none', 0, NULL,
                        '{"forwarder_note": "Archive me on upgrade", "forwarded_body": "Legacy body text"}'::jsonb,
                        1, :now, :now, 'email-poller', 'email-poller'
                    )
                    """
                ),
                {
                    "submission_id": legacy_sub_id,
                    "mailbox_identity": MAILBOX,
                    "submitter_person_id": ALICE_ID,
                    "now": now,
                },
            )

        command.upgrade(cfg, "head")
        cols_023 = {c["name"] for c in inspect(engine).get_columns("email_submissions")}
        assert {
            "google_document_id",
            "audience_team_ids",
            "removed_google_document_ids",
            "sharing_sync_pending",
        }.issubset(cols_023)
        reloaded = adapter.get_email_submission(sub_id)
        assert reloaded is not None and reloaded.submission_id == sub_id
        assert adapter.get_doc(doc.id) == doc

        # Verify retry_due picks up and archives the upgraded pre-023 row!
        clock = Clock(now)
        writer = FakeEmailDocWriter(now=clock)
        directory = FakePipelineDirectory()
        embedder = FakeEmbedder()
        svc = EmailSubmissions(
            adapter,
            None,
            directory,
            Settings(_env_file=None, email_mailbox_identity=MAILBOX),
            writer=writer,
            embedder=embedder,
            now=clock,
        )
        retry = svc.retry_due(actor="email-poller")
        assert retry.succeeded >= 1
        upgraded_legacy = adapter.get_email_submission(legacy_sub_id)
        assert upgraded_legacy is not None
        assert upgraded_legacy.persistence_status == "saved"
        assert upgraded_legacy.search_status == "indexed"
        assert upgraded_legacy.pending_payload is None
        legacy_doc_id = upgraded_legacy.doc_id
    finally:
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(
                delete(email_submissions).where(
                    email_submissions.c.submission_id.in_([sub_id, legacy_sub_id])
                )
            )
            doc_ids = [doc.id] + ([legacy_doc_id] if legacy_doc_id is not None else [])
            conn.execute(delete(docs).where(docs.c.id.in_(doc_ids)))
        engine.dispose()
