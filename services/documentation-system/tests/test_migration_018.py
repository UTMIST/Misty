"""Source URL backfill changes display links only and restores exact originals."""

import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, insert, inspect, select, text, update

from contracts.meeting import MeetingRecord

from src.content import content_hash
from tests.chunk_storage_cases import make_chunk
from src.config import get_settings
from src.storage.schema import doc_source_url_backfill, doc_tags, docs, meeting_records
from src.storage.postgres import PostgresStorageAdapter
from src.meeting_records import MeetingRecords
from tests.meeting_record_cases import Directory, Writer, payload

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PG_TESTS") != "1" or os.environ.get("RUN_PG_MIGRATION_TESTS") != "1",
    reason="requires disposable Postgres with both migration-test flags enabled",
)


def test_migration_018_round_trip_preserves_identity_and_unrelated_data():
    engine = create_engine(get_settings().database_url.get_secret_value())
    cfg = Config("alembic.ini")
    cfg.set_main_option("script_location", "migrations")
    rows, expected = [], {}
    adapter = PostgresStorageAdapter(engine)
    meeting_id = uuid4()

    def add(source, url, normalized, replacement=None, active=True):
        doc_id = uuid4()
        rows.append(
            dict(
                id=doc_id,
                source_id=source,
                url=url,
                url_normalized=normalized,
                title="Preserved title",
                active=active,
                created_by="migration-test",
                updated_by="migration-test",
            )
        )
        expected[doc_id] = replacement or url
        return doc_id

    def stored_meeting():
        # Read the columns actually present in the historical revision.
        with engine.connect() as conn:
            row = (
                conn.execute(
                    text("SELECT * FROM meeting_records WHERE meeting_id = :id"), {"id": meeting_id}
                )
                .mappings()
                .one()
            )
        return MeetingRecord.model_validate(dict(row))

    try:
        pending, _ = MeetingRecords(adapter, Writer(), Directory(), get_settings()).accept(
            meeting_id, payload(), actor="meeting-key"
        )
        command.downgrade(cfg, "017")
        for source, path in (
            ("gdocs", "document"),
            ("gsheets", "spreadsheets"),
            ("gslides", "presentation"),
            ("gdrive", None),
        ):
            for suffix, active in (("", True), ("/view?usp=sharing#section", False)):
                file_id = uuid4().hex
                normalized = f"https://drive.google.com/file/d/{file_id}"
                preferred = (
                    f"https://docs.google.com/{path}/d/{file_id}/edit"
                    if path
                    else normalized + "/view"
                )
                add(source, normalized + suffix, normalized, preferred, active)

        for source in ("gdocs", "gsheets", "gslides", "gdrive"):
            for query in (
                "resourcekey=0-key",
                "usp=sharing&resourcekey=0-key",
                "ResourceKey=0-key",
            ):
                identity = f"https://drive.google.com/file/d/{uuid4().hex}"
                add(source, identity + "/view?" + query, identity)

        # Editor/manual/non-Google links and unrecognizable or conflicting keys stay intact.
        for source, url, normalized in (
            (
                "gdocs",
                "https://docs.google.com/document/d/manual/edit?usp=sharing",
                "https://drive.google.com/file/d/manual",
            ),
            ("web", "https://drive.google.com/file/d/web", "https://drive.google.com/file/d/web"),
            (
                "gdocs",
                "https://drive.google.com.evil.test/file/d/evil",
                "https://drive.google.com/file/d/evil",
            ),
            (
                "gdocs",
                "https://drive.google.com/file/d/wrong",
                "https://drive.google.com/file/d/other",
            ),
            ("gsheets", "https://drive.google.com/file/d/unknown", "https://example.test/unknown"),
            (
                "gdrive",
                "https://docs.google.com/forms/d/form/edit",
                "https://drive.google.com/file/d/form",
            ),
        ):
            add(source, url, normalized)

        with engine.begin() as conn:
            conn.execute(insert(docs), rows)
            conn.execute(insert(doc_tags).values(doc_id=rows[0]["id"], tag="preserved"))
        chunk = make_chunk(source_title_hash=content_hash("Preserved title"))
        adapter.upsert_doc_content(
            rows[0]["id"],
            content_text=chunk.chunk_text,
            content_hash=chunk.source_content_hash,
            fetched_at=None,
        )
        adapter.replace_doc_chunks(rows[0]["id"], [chunk])
        assert adapter.replace_doc_chunks_if_current(
            rows[0]["id"],
            chunk.source_content_hash,
            [chunk.model_copy(update={"embedding_model": "text-embedding-3-large"})],
            expected_title_hash=chunk.source_title_hash,
        )
        chunks = adapter.list_doc_chunks(rows[0]["id"])
        assert len(chunks) == 2
        with engine.connect() as conn:
            original = {r.id: dict(r._mapping) for r in conn.execute(select(docs))}
            tags = conn.execute(select(doc_tags)).all()

        for _ in range(2):
            command.upgrade(cfg, "head")
            assert stored_meeting() == pending
            assert adapter.list_doc_chunks(rows[0]["id"]) == chunks
            with engine.connect() as conn:
                upgraded = {r.id: dict(r._mapping) for r in conn.execute(select(docs))}
                assert upgraded == {
                    doc_id: {**row, "url": expected.get(doc_id, row["url"])}
                    for doc_id, row in original.items()
                }
                assert conn.execute(select(doc_tags)).all() == tags
            command.downgrade(cfg, "017")
            assert stored_meeting() == pending
            assert adapter.list_doc_chunks(rows[0]["id"]) == chunks
            assert "doc_source_url_backfill" not in inspect(engine).get_table_names()
            with engine.connect() as conn:
                assert {r.id: dict(r._mapping) for r in conn.execute(select(docs))} == original
                assert conn.execute(select(doc_tags)).all() == tags

        command.upgrade(cfg, "head")
        edited_id, deleted_id = rows[0]["id"], rows[1]["id"]
        new_id = add(
            "gdocs",
            "https://docs.google.com/document/d/new/edit",
            "https://drive.google.com/file/d/new",
        )
        with engine.begin() as conn:
            conn.execute(
                update(docs).where(docs.c.id == edited_id).values(url="https://example.test/edited")
            )
            conn.execute(delete(docs).where(docs.c.id == deleted_id))
            assert (
                conn.execute(
                    select(doc_source_url_backfill).where(
                        doc_source_url_backfill.c.doc_id == deleted_id
                    )
                ).first()
                is None
            )
            conn.execute(insert(docs).values(**rows[-1]))
        command.downgrade(cfg, "017")
        with engine.connect() as conn:
            assert (
                conn.execute(select(docs.c.url).where(docs.c.id == edited_id)).scalar_one()
                == "https://example.test/edited"
            )
            assert (
                conn.execute(select(docs.c.url).where(docs.c.id == new_id)).scalar_one()
                == rows[-1]["url"]
            )
    finally:
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(delete(meeting_records).where(meeting_records.c.meeting_id == meeting_id))
            conn.execute(delete(docs).where(docs.c.id.in_([row["id"] for row in rows])))
        engine.dispose()
