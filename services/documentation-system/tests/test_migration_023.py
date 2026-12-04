"""Migration 023 round-trip preserves email submissions and catalog data."""

from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, select

from contracts.email import EmailSubmission
from src.config import get_settings
from src.storage.postgres import PostgresStorageAdapter
from src.storage.schema import docs, email_submissions
from tests.chunk_storage_cases import make_doc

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
        with engine.connect() as conn:
            p_status = conn.execute(
                select(email_submissions.c.persistence_status).where(
                    email_submissions.c.submission_id == sub_id
                )
            ).scalar_one()
            assert p_status == "pending"

        command.upgrade(cfg, "head")
        cols_023 = {c["name"] for c in inspect(engine).get_columns("email_submissions")}
        assert {"google_document_id", "audience_team_ids", "removed_google_document_ids"}.issubset(
            cols_023
        )
        reloaded = adapter.get_email_submission(sub_id)
        assert reloaded is not None and reloaded.submission_id == sub_id
        assert adapter.get_doc(doc.id) == doc
    finally:
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(
                delete(email_submissions).where(email_submissions.c.submission_id == sub_id)
            )
            conn.execute(delete(docs).where(docs.c.id == doc.id))
        engine.dispose()
