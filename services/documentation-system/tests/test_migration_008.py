"""Real pgvector schema, database constraints, and reversible upgrade coverage."""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, inspect, insert, select, text
from sqlalchemy.exc import DBAPIError

from contracts.types import SourceGrant
from src.config import get_settings
from src.storage.postgres import PostgresStorageAdapter
from src.storage.schema import doc_chunks, docs
from tests.chunk_storage_cases import make_chunk, make_doc

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PG_TESTS") != "1", reason="set RUN_PG_TESTS=1 to run Postgres tests"
)
destructive_migration = pytest.mark.skipif(
    os.environ.get("RUN_PG_MIGRATION_TESTS") != "1",
    reason="set RUN_PG_MIGRATION_TESTS=1 only against a disposable database cluster",
)


@pytest.fixture
def engine():
    engine = create_engine(get_settings().database_url.get_secret_value())
    yield engine
    engine.dispose()


def _alembic_cfg():
    cfg = Config("alembic.ini")
    cfg.set_main_option("script_location", "migrations")
    return cfg


@destructive_migration
def test_migration_008_round_trip_preserves_existing_catalog_and_content(engine):
    cfg = _alembic_cfg()
    adapter = PostgresStorageAdapter(engine)
    doc = None
    try:
        doc = make_doc(adapter)
        chunk = make_chunk()
        adapter.upsert_doc_content(
            doc.id,
            content_text=chunk.chunk_text,
            content_hash=chunk.source_content_hash,
            fetched_at=None,
        )
        now = datetime.now(timezone.utc)
        adapter.replace_source_grants(
            doc.id,
            origin="google_drive",
            grants=[
                SourceGrant(
                    grantee_type="person",
                    grantee_id=uuid4(),
                    source_permission_id="preserved-permission",
                    source_principal="reader@example.com",
                    source_role="reader",
                )
            ],
            synced_at=now,
            expires_at=now + timedelta(hours=1),
            actor="sync",
        )
        source_grants = adapter.list_grants(doc.id)
        command.downgrade(cfg, "007")
        command.upgrade(cfg, "head")
        assert adapter.get_doc_content(doc.id) == chunk.chunk_text
        adapter.replace_doc_chunks(doc.id, [chunk])
        assert adapter.list_doc_chunks(doc.id) == [chunk]

        command.downgrade(cfg, "007")
        assert "doc_chunks" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
                ).scalar_one_or_none()
                == "vector"
            )
        assert adapter.get_doc_content(doc.id) == chunk.chunk_text

        assert adapter.list_grants(doc.id) == source_grants
        command.upgrade(cfg, "head")
        assert adapter.list_doc_chunks(doc.id) == []
        assert adapter.get_doc(doc.id) is not None
        assert adapter.list_grants(doc.id) == source_grants
    finally:
        command.upgrade(cfg, "head")
        if doc is not None:
            with engine.begin() as conn:
                conn.execute(delete(docs).where(docs.c.id == doc.id))


@destructive_migration
def test_migration_008_preserves_vector_owned_by_another_role(engine, monkeypatch):
    # Use a disposable database so its extension and schema can have different
    # owners without changing the main test database's privileges or objects.
    name = f"migration_008_{uuid4().hex}"
    admin_engine = create_engine(engine.url.set(database=name))
    migration_url = engine.url.set(database=name, username=name, password="migration@test/only")
    migration_engine = create_engine(migration_url)
    cfg = _alembic_cfg()
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.execute(text(f"CREATE ROLE {name} LOGIN PASSWORD 'migration@test/only'"))
        try:
            admin.execute(text(f"CREATE DATABASE {name} OWNER {name}"))
            with admin_engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION vector"))
                conn.execute(text("CREATE TABLE external_vectors (embedding vector(3))"))
                conn.execute(text("INSERT INTO external_vectors VALUES ('[1,2,3]')"))
                extension_owner = conn.execute(
                    text("SELECT extowner FROM pg_extension WHERE extname = 'vector'")
                ).scalar_one()

            monkeypatch.setenv("DATABASE_URL", migration_url.render_as_string(hide_password=False))
            get_settings.cache_clear()
            with migration_engine.connect() as conn:
                role = conn.execute(
                    text("SELECT oid, rolsuper FROM pg_roles WHERE rolname = current_user")
                ).one()
                assert role.oid != extension_owner
                assert role.rolsuper is False

            command.upgrade(cfg, "head")
            assert "doc_chunks" in inspect(migration_engine).get_table_names()
            command.downgrade(cfg, "007")
            assert "doc_chunks" not in inspect(migration_engine).get_table_names()
            with admin_engine.connect() as conn:
                assert (
                    conn.execute(
                        text("SELECT extowner FROM pg_extension WHERE extname = 'vector'")
                    ).scalar_one()
                    == extension_owner
                )
                assert (
                    conn.execute(text("SELECT embedding::text FROM external_vectors")).scalar_one()
                    == "[1,2,3]"
                )
            command.upgrade(cfg, "head")
            assert "doc_chunks" in inspect(migration_engine).get_table_names()
        finally:
            get_settings.cache_clear()
            migration_engine.dispose()
            admin_engine.dispose()
            admin.execute(text(f"DROP DATABASE IF EXISTS {name}"))
            admin.execute(text(f"DROP ROLE {name}"))


def test_migration_008_vector_keyword_storage_and_cascade(engine):
    adapter = PostgresStorageAdapter(engine)
    doc = make_doc(adapter)
    try:
        chunk = make_chunk(text="CPSIF grants for UTMIST 😀")
        adapter.replace_doc_chunks(doc.id, [chunk])
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT vector_dims(embedding) AS width, "
                    "embedding <=> embedding AS distance, "
                    "search_vector @@ plainto_tsquery('simple', 'CPSIF UTMIST') AS matches "
                    "FROM doc_chunks WHERE doc_id = :id"
                ),
                {"id": doc.id},
            ).one()
            assert row.width == 1536
            assert row.distance == pytest.approx(0, abs=1e-6)
            assert row.matches is True
            indexes = (
                conn.execute(text("SELECT indexdef FROM pg_indexes WHERE tablename = 'doc_chunks'"))
                .scalars()
                .all()
            )
            assert any("USING gin (search_vector)" in definition for definition in indexes)
            assert not any("USING hnsw" in d or "USING ivfflat" in d for d in indexes)

        # Generated keyword metadata must follow the current chunk text.
        adapter.replace_doc_chunks(doc.id, [make_chunk(text="EigenAI")])
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT search_vector @@ plainto_tsquery('simple', 'CPSIF') "
                        "FROM doc_chunks WHERE doc_id = :id"
                    ),
                    {"id": doc.id},
                ).scalar_one()
                is False
            )
    finally:
        with engine.begin() as conn:
            conn.execute(delete(docs).where(docs.c.id == doc.id))
    with engine.connect() as conn:
        assert conn.execute(select(doc_chunks).where(doc_chunks.c.doc_id == doc.id)).first() is None


@pytest.mark.parametrize(
    "changes",
    [
        {"ordinal": -1},
        {"end_offset": 1},
        {"dimensions": 3072},
        {"embedding_model": " "},
        {"source_content_hash": "invalid"},
    ],
)
def test_migration_008_constraints_backstop_raw_inserts(engine, changes):
    doc = make_doc(PostgresStorageAdapter(engine))
    try:
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(
                    insert(doc_chunks).values(
                        doc_id=doc.id, **{**make_chunk().model_dump(), **changes}
                    )
                )
    finally:
        with engine.begin() as conn:
            conn.execute(delete(docs).where(docs.c.id == doc.id))


def test_migration_008_vector_width_and_document_fk_are_enforced(engine):
    doc = make_doc(PostgresStorageAdapter(engine))
    values = {"doc_id": doc.id, **make_chunk().model_dump()}
    try:
        # Bypass the Python VECTOR bind validator to test the actual SQL type.
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(
                    insert(doc_chunks).values(**{**values, "embedding": text("'[1,2]'::vector")})
                )
        with engine.begin() as conn:
            conn.execute(delete(docs).where(docs.c.id == doc.id))
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(insert(doc_chunks).values(**values))
    finally:
        with engine.begin() as conn:
            conn.execute(delete(docs).where(docs.c.id == doc.id))
