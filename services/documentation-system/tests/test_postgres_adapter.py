from tests.reembed_integration_cases import ReembedIntegrationCases
from tests.doc_identity_cases import DocIdentityCases
from tests.google_identity_cases import GoogleIdentityCases
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event, local
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError

from contracts.storage import DuplicateActiveUrl
from contracts.types import MAX_CHUNK_CHARS, DocIngest, SourceGrant
from contracts.visibility import DENY, SEE_ALL, Actor
from src.config import get_settings
from src.content import content_hash
from src.ingest import ingest_doc
from src.storage.postgres import PostgresStorageAdapter
from tests.chunk_storage_cases import ChunkStorageCases, make_chunk, make_doc
from tests.ingestion_retrieval_cases import IngestionRetrievalCases
from tests.retrieval_cases import RetrievalCases
from tests.fake_embedder import FAKE_MODEL
from tests.email_pipeline_cases import EmailPipelineCases
from tests.email_submission_cases import EmailSubmissionCases
from tests.meeting_record_cases import MeetingRecordCases

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PG_TESTS") != "1", reason="set RUN_PG_TESTS=1 to run Postgres tests"
)


class TestDocChunks(ChunkStorageCases):
    pass


class TestEmailSubmissions(EmailSubmissionCases):
    pass


class TestEmailPipeline(EmailPipelineCases):
    pass


class TestMeetingRecords(MeetingRecordCases):
    def test_removal_waits_for_an_uncommitted_ordinary_ingest(self, flow, meeting_api, monkeypatch):
        records, writer, clock, original = flow
        client, headers = meeting_api
        writer.fail = "fetch"
        records.advance(original.meeting_id)
        writer.fail = None
        url = records.storage.get_meeting(original.meeting_id).doc_url
        inserted, release, purging = Event(), Event(), Event()
        removal_pid = []
        engine = records.storage._engine
        purge = records.storage.purge_meeting_catalog

        def observe_purge(*args, **kwargs):
            purging.set()
            return purge(*args, **kwargs)

        def pause_insert(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO docs "):
                inserted.set()
                assert release.wait(10), "test must release the uncommitted insertion"

        def observe_lock(conn, cursor, statement, parameters, context, executemany):
            if inserted.is_set() and "pg_advisory_xact_lock" in statement:
                removal_pid.append(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

        monkeypatch.setattr(records.storage, "purge_meeting_catalog", observe_purge)
        event.listen(engine, "after_cursor_execute", pause_insert)
        event.listen(engine, "before_cursor_execute", observe_lock)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                ingestion = pool.submit(client.post, "/docs", headers=headers, json={"url": url})
                try:
                    assert inserted.wait(5)
                    removal = pool.submit(
                        client.post,
                        f"/meeting-records/{original.meeting_id}/remove",
                        headers=headers,
                    )
                    assert purging.wait(5)
                    blocked = False
                    deadline = monotonic() + 5
                    while monotonic() < deadline:
                        if removal_pid:
                            with engine.connect() as observer:
                                blocked = observer.execute(
                                    text(
                                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                                    ),
                                    {"pid": removal_pid[0]},
                                ).scalar_one()
                            if blocked:
                                break
                        sleep(0.01)
                    assert blocked, "removal must wait on insertion's Google identity lock"
                finally:
                    release.set()
                created = ingestion.result(timeout=10)
                removed = removal.result(timeout=10)
                assert created.status_code == 201 and removed.status_code == 200
                doc_id = UUID(created.json()["doc"]["id"])
                assert records.storage.get_doc(doc_id).purged_at
                assert not records.storage.get_doc_content(doc_id)
                assert not records.storage.list_grants(doc_id)
                assert not records.storage.list_doc_chunks(doc_id)
        finally:
            release.set()
            event.remove(engine, "after_cursor_execute", pause_insert)
            event.remove(engine, "before_cursor_execute", observe_lock)


class TestRetrieval(RetrievalCases):
    def test_coverage_uses_one_statement_and_skips_observation_when_disabled(self, adapter):
        from contracts.retrieval import SearchIndexCoverage
        from tests.retrieval_cases import ALICE, embedding, seed

        seed(adapter)
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(adapter._engine, "before_cursor_execute", record)
        try:
            for measurement in (None, SearchIndexCoverage()):
                statements.clear()
                assert adapter.search_chunks(
                    query="CPSIF",
                    embedding=embedding(),
                    visibility=ALICE,
                    k=1,
                    min_cosine=0.3,
                    coverage=measurement,
                )
                assert len(statements) == 1
                assert ("serving_index" in statements[0]) == (measurement is not None)
                if measurement:
                    assert measurement.status == "complete"
        finally:
            event.remove(adapter._engine, "before_cursor_execute", record)


class TestIngestionRetrieval(IngestionRetrievalCases):
    def test_failed_insert_rolls_back_then_real_search_and_retry_recover(self, flow):
        doc = flow.ingest()
        before = flow.search()
        chunks = flow.store.list_doc_chunks(UUID(doc["id"]))
        flow.providers.documents[doc["url"]]["content"] = (
            "CPSIF replacement after storage recovery."
        )

        def fail_insert(conn, cursor, statement, parameters, context, executemany):
            # The real replacement has already deleted the old rows inside its
            # transaction. The API must keep the catalog write and roll back
            # the complete chunk replacement, then recover through /docs/index.
            if statement.startswith("INSERT INTO doc_chunks"):
                raise SQLAlchemyError("private insert diagnostics")

        engine = flow.store._engine
        event.listen(engine, "before_cursor_execute", fail_insert)
        try:
            flow.refetch(doc)
            assert flow.store.list_doc_chunks(UUID(doc["id"])) == chunks
            assert flow.search() == before
            result = flow.retry()
            assert result["failed"] == 1
            assert result["results"][0]["detail"] == "index write failed: SQLAlchemyError"
            assert flow.store.list_doc_chunks(UUID(doc["id"])) == chunks
        finally:
            event.remove(engine, "before_cursor_execute", fail_insert)
        assert flow.retry()["indexed"] == 1
        flow.citations(flow.search(), doc, "CPSIF replacement after storage recovery.")
        assert flow.retry()["attempted"] == 0

    @pytest.mark.parametrize("context", ["person", "channel"])
    def test_real_retrieval_sql_error_fails_closed_and_recovers(self, flow, context):
        doc = flow.ingest()

        def fail_search(conn, cursor, statement, parameters, context, executemany):
            if "eligible AS MATERIALIZED" in statement:
                raise SQLAlchemyError("private query diagnostics")

        engine = flow.store._engine
        event.listen(engine, "before_cursor_execute", fail_search)
        headers = flow.headers("channel") if context == "channel" else flow.headers()
        try:
            response = flow.client.post("/search", headers=headers, json={"query": "CPSIF"})
            assert response.status_code == 503
            assert response.json() == {"detail": "retrieval storage unavailable"}
        finally:
            event.remove(engine, "before_cursor_execute", fail_search)
        assert {h["doc_id"] for h in flow.search(context="channel")} == {doc["id"]}


@pytest.mark.parametrize("visibility", [SEE_ALL, DENY, None])
def test_retrieval_context_validation_precedes_database_access(adapter, monkeypatch, visibility):
    from tests.retrieval_cases import embedding

    def unexpected_connection():
        pytest.fail("unscoped retrieval must fail before opening a database connection")

    monkeypatch.setattr(adapter._engine, "connect", unexpected_connection)
    with pytest.raises(ValueError):
        adapter.search_chunks(
            query="CPSIF",
            embedding=embedding(),
            visibility=visibility,
            k=1,
            min_cosine=0.3,
        )


@pytest.mark.parametrize(
    "invalid",
    [
        make_chunk(2),
        make_chunk().model_copy(
            update={"chunk_text": "a" * (MAX_CHUNK_CHARS + 1), "end_offset": MAX_CHUNK_CHARS + 1}
        ),
    ],
)
def test_chunk_validation_precedes_database_access(adapter, monkeypatch, invalid):
    def unexpected_connection():
        pytest.fail("invalid chunks must fail before opening a database connection")

    monkeypatch.setattr(adapter._engine, "begin", unexpected_connection)
    with pytest.raises(ValueError):
        adapter.replace_doc_chunks(uuid4(), [invalid])


def test_chunk_insert_failure_rolls_back_replacement(adapter):
    doc = make_doc(adapter)
    original = [make_chunk()]
    adapter.replace_doc_chunks(doc.id, original)

    def fail_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO doc_chunks"):
            raise RuntimeError("simulated insert failure")

    event.listen(adapter._engine, "before_cursor_execute", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated insert failure"):
            adapter.replace_doc_chunks(doc.id, [make_chunk(text="replacement")])
    finally:
        event.remove(adapter._engine, "before_cursor_execute", fail_insert)
    assert adapter.list_doc_chunks(doc.id) == original


@pytest.mark.parametrize("already_indexed", [False, True])
def test_concurrent_chunk_replacements_never_mix_sets(adapter, already_indexed):
    doc = make_doc(adapter)
    if already_indexed:
        adapter.replace_doc_chunks(doc.id, [make_chunk()])
    sets = [[make_chunk(0), make_chunk(1)], [make_chunk(text="replacement")]]
    barrier = Barrier(2)

    def replace(chunks):
        barrier.wait(timeout=5)
        return adapter.replace_doc_chunks(doc.id, chunks)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(replace, chunks) for chunks in sets]
        assert all(future.result(timeout=10) for future in futures)
    assert adapter.list_doc_chunks(doc.id) in sets


@pytest.mark.parametrize("cleanup", ["retirement", "source_gone"])
def test_cleanup_rechecks_after_a_concurrent_commit(adapter, cleanup):
    doc = make_doc(adapter)
    chunks = [make_chunk()]
    adapter.upsert_doc_content(
        doc.id,
        content_text=chunks[0].chunk_text,
        content_hash=chunks[0].source_content_hash,
        fetched_at=None,
    )
    adapter.replace_doc_chunks(doc.id, chunks)
    expected = adapter.get_doc_content_meta(doc.id)
    if cleanup == "retirement":
        adapter.update_doc(doc.id, {"active": False}, actor="test")
    started = Event()
    worker_pid = []
    worker = local()
    refreshed_at = datetime.now(timezone.utc)

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if getattr(worker, "cleaning", False) and not worker_pid:
            worker_pid.append(conn.connection.driver_connection.info.backend_pid)
            started.set()

    def clean():
        worker.cleaning = True
        if cleanup == "retirement":
            return adapter.clear_doc_chunks_if_unindexable(doc.id)
        return adapter.delete_doc_content(doc.id, expected=expected)

    engine = adapter._engine
    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.begin() as conn:
                # Leave the newer state uncommitted while cleanup starts.
                if cleanup == "retirement":
                    conn.execute(
                        text("UPDATE docs SET active = true WHERE id = :id"), {"id": doc.id}
                    )
                else:
                    conn.execute(
                        text("UPDATE doc_content SET fetched_at = :at WHERE doc_id = :id"),
                        {"at": refreshed_at, "id": doc.id},
                    )
                future = pool.submit(clean)
                assert started.wait(5)
                blocked = False
                deadline = monotonic() + 5
                while not future.done() and monotonic() < deadline:
                    with engine.connect() as observer:
                        blocked = observer.execute(
                            text(
                                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": worker_pid[0]},
                        ).scalar_one()
                    if blocked:
                        break
                    sleep(0.01)
                assert blocked or future.done(), "cleanup never reached the database"
            assert future.result(timeout=5) is False
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)

    assert adapter.list_doc_chunks(doc.id) == chunks
    assert adapter.get_doc_content(doc.id) == chunks[0].chunk_text
    if cleanup == "retirement":
        assert adapter.get_doc(doc.id).active
    else:
        assert adapter.get_doc_content_meta(doc.id).fetched_at == refreshed_at


def test_old_title_writer_rechecks_after_new_title_and_index_commit(adapter):
    doc = make_doc(adapter)
    old = make_chunk()
    adapter.upsert_doc_content(
        doc.id, content_text=old.chunk_text, content_hash=old.source_content_hash, fetched_at=None
    )
    adapter.replace_doc_chunks(doc.id, [old])
    newer = make_chunk(source_title_hash=content_hash("Renamed"), embedding=[0.5] * 1536)
    started = Event()
    worker_pid = []
    worker = local()

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if getattr(worker, "indexing", False) and not worker_pid:
            worker_pid.append(conn.connection.driver_connection.info.backend_pid)
            started.set()

    def write_old():
        worker.indexing = True
        return adapter.replace_doc_chunks_if_current(
            doc.id, old.source_content_hash, [old], expected_title_hash=old.source_title_hash
        )

    engine = adapter._engine
    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE docs SET title = 'Renamed' WHERE id = :id"), {"id": doc.id}
                )
                adapter._write_chunks(conn, doc.id, [newer])
                future = pool.submit(write_old)
                assert started.wait(5)
                blocked = False
                deadline = monotonic() + 5
                while not future.done() and monotonic() < deadline:
                    with engine.connect() as observer:
                        blocked = observer.execute(
                            text(
                                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": worker_pid[0]},
                        ).scalar_one()
                    if blocked:
                        break
                    sleep(0.01)
                assert blocked, "old index writer did not wait for the document lock"
            assert future.result(timeout=5) is False
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)

    assert adapter.list_doc_chunks(doc.id) == [newer]
    assert doc.id not in adapter.list_docs_for_indexing(models=[FAKE_MODEL])


@pytest.fixture
def adapter(request):
    engine = create_engine(get_settings().database_url.get_secret_value(), future=True)
    request.addfinalizer(engine.dispose)
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE doc_grants, doc_tags, docs, api_keys, vocabulary_runs, "
                "email_outbound_sends, email_processed_messages, "
                "email_submissions, email_inbox_state, email_poll_run "
                "RESTART IDENTITY CASCADE"
            )
        )
    return PostgresStorageAdapter(engine)


def test_readiness_query(adapter):
    assert adapter.is_ready() is True


def test_source_refresh_guard_across_connections(adapter):
    from tests.source_refresh_guard_cases import assert_refresh_guard

    peer_engine = create_engine(get_settings().database_url.get_secret_value(), future=True)
    try:
        assert_refresh_guard(adapter, PostgresStorageAdapter(peer_engine))
    finally:
        peer_engine.dispose()


def _mk(adapter, url="https://x.com", tags=None):
    return adapter.create_doc(
        url=url,
        url_normalized=url,
        source_id="web",
        title="X",
        description=None,
        owning_team_id=None,
        owning_team_label=None,
        owning_person_id=None,
        owning_person_label=None,
        content_snapshot=None,
        fetched_at=None,
        tags=tags or [],
        actor="tester",
    )


def test_create_get_and_dedup_lookup(adapter):
    d = _mk(adapter, tags=["a"])
    assert adapter.get_doc(d.id).tags == ["a"]
    assert adapter.get_doc_by_normalized_url("https://x.com").id == d.id


def test_soft_delete_and_filters(adapter):
    d = _mk(adapter)
    adapter.update_doc(d.id, {"active": False}, actor="t")
    assert adapter.list_docs(active_only=True) == []


def test_tag_add_remove_and_filter(adapter):
    d = _mk(adapter, tags=["x"])
    assert adapter.list_docs(tag="x")[0].id == d.id
    adapter.remove_tag(d.id, "x")
    assert adapter.list_docs(tag="x") == []


def test_sources_seeded(adapter):
    assert adapter.get_source("gdocs").url_patterns == ["docs.google.com/document"]


def test_api_key_roundtrip(adapter):
    k = adapter.create_api_key(
        name="bot", prefix="pfx98765", key_hash="h", scopes=["docs:read"], actor="cli"
    )
    assert adapter.get_api_key_hash("pfx98765") == "h"
    adapter.revoke_api_key(k.id, actor="cli")
    assert adapter.get_api_key_hash("pfx98765") is None


def test_add_tag_idempotent(adapter):
    d = _mk(adapter, tags=["x"])
    assert adapter.add_tag(d.id, "x") is True  # duplicate — must not raise
    assert adapter.get_doc(d.id).tags == ["x"]  # still exactly one
    assert adapter.add_tag(d.id, "y") is True
    assert set(adapter.get_doc(d.id).tags) == {"x", "y"}


def test_second_active_dup_insert_is_rejected(adapter):
    # Bug #11: the partial unique index (url_normalized WHERE active) forbids a
    # second active row for the same URL. create_doc surfaces this as
    # DuplicateActiveUrl (on_conflict_do_nothing -> no RETURNING row).
    _mk(adapter, url="https://dup.com")
    with pytest.raises(DuplicateActiveUrl):
        _mk(adapter, url="https://dup.com")


def test_get_by_normalized_url_prefers_active_over_inactive(adapter):
    # Bug #5: a soft-removed row must not shadow the live active row.
    first = _mk(adapter, url="https://dup.com")
    adapter.update_doc(first.id, {"active": False}, actor="t")  # soft-remove
    live = _mk(adapter, url="https://dup.com")  # now allowed again (index is partial)
    got = adapter.get_doc_by_normalized_url("https://dup.com")
    assert got is not None and got.id == live.id


def test_reingest_allowed_after_soft_remove(adapter):
    # The partial index exempts inactive rows, so a URL can be re-catalogued.
    first = _mk(adapter, url="https://re.com")
    adapter.update_doc(first.id, {"active": False}, actor="t")
    second = _mk(adapter, url="https://re.com")  # must not raise
    assert second.id != first.id


def test_ingest_race_fallback_merges_into_existing(adapter):
    # Simulate the read-then-insert race deterministically: the dedup read in
    # ingest step 1 sees nothing (row not yet visible), but create_doc in step 5
    # hits the unique index. create_doc raises DuplicateActiveUrl and ingest
    # falls back to merging into the now-existing active row (created=False).
    from test_ingest import FakeDirectory, FakeFetchers
    from contracts.fetcher import FetchResult

    winner = _mk(adapter, url="https://race.com", tags=["existing"])

    class _RaceAdapter:
        """Delegates to the real adapter but hides the existing active row from
        the FIRST dedup lookup, forcing ingest down the create/conflict path."""

        def __init__(self, real):
            self._real = real
            self._hidden = True

        def get_doc_by_normalized_url(self, url_normalized):
            if self._hidden:
                self._hidden = False  # only the initial dedup read is blinded
                return None
            return self._real.get_doc_by_normalized_url(url_normalized)

        def __getattr__(self, name):
            return getattr(self._real, name)

    race = _RaceAdapter(adapter)
    result = ingest_doc(
        DocIngest(url="https://race.com", tags=["new"]),
        storage=race,
        fetchers=FakeFetchers(result=FetchResult(title="R")),
        directory=FakeDirectory(),
        actor="bot",
    )
    assert result.created is False
    assert result.doc.id == winner.id
    assert set(result.doc.tags) == {"existing", "new"}  # merged, not duplicated
    # Still exactly one active row for the URL.
    active = [
        d for d in adapter.list_docs(active_only=True) if d.url_normalized == "https://race.com"
    ]
    assert len(active) == 1


def test_discovery_insert_waits_for_uncommitted_manual_alias(adapter):
    from contracts.fetcher import FetchResult
    from tests.test_ingest import FakeDirectory, FakeFetchers

    inserted, release, discovery_started = Event(), Event(), Event()
    worker = local()
    discovery_pid = []

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if (
            getattr(worker, "name", None) == "discovery"
            and not discovery_pid
            and "pg_advisory_xact_lock" in statement
        ):
            discovery_pid.append(conn.connection.driver_connection.info.backend_pid)
            discovery_started.set()

    def after_execute(conn, cursor, statement, parameters, context, executemany):
        if (
            getattr(worker, "name", None) == "manual"
            and context.isinsert
            and context.compiled.statement.table.name == "docs"
        ):
            inserted.set()
            assert release.wait(10), "manual insert was not released"

    def manual():
        worker.name = "manual"
        return GoogleIdentityCases.make(adapter, "https://docs.google.com/document/d/race/edit")

    def discovery():
        worker.name = "discovery"
        return ingest_doc(
            DocIngest(url="https://drive.google.com/file/d/race", source_id="gdocs"),
            storage=adapter,
            fetchers=FakeFetchers(result=FetchResult(permissions=[])),
            directory=FakeDirectory(),
            actor="discovery",
            refresh_existing=False,
        )

    engine = adapter._engine
    event.listen(engine, "before_cursor_execute", before_execute)
    event.listen(engine, "after_cursor_execute", after_execute)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(manual)
            try:
                assert inserted.wait(5)
                second = executor.submit(discovery)
                assert discovery_started.wait(5)
                # Different URL aliases bypass the active-URL unique index.
                # The file-identity lock must wait for the uncommitted writer.
                blocked = False
                deadline = monotonic() + 5
                while not second.done() and monotonic() < deadline:
                    with engine.connect() as conn:
                        blocked = conn.execute(
                            text(
                                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": discovery_pid[0]},
                        ).scalar_one()
                    if blocked:
                        break
                    sleep(0.01)
            finally:
                release.set()
            winner = first.result(timeout=5)
            result = second.result(timeout=5)
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
        event.remove(engine, "after_cursor_execute", after_execute)
    assert blocked is True
    assert result.created is False
    assert result.doc.id == winner.id
    assert len(adapter.list_docs(active_only=False)) == 1


_P1 = UUID("11111111-1111-1111-1111-111111111111")
_T1 = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


def test_grants_and_visibility_pg(adapter):
    d = _mk(adapter, url="https://g.com")
    assert adapter.add_grant(d.id, grantee_type="person", grantee_id=_P1, actor="t") is True
    actor = Actor(person_id=_P1, team_ids=frozenset({_T1}))
    assert adapter.get_doc(d.id, visibility=actor).id == d.id
    other = Actor(person_id=UUID(int=9), team_ids=frozenset())
    assert adapter.get_doc(d.id, visibility=other) is None
    assert adapter.list_docs(visibility=DENY) == []
    assert len(adapter.list_docs(visibility=SEE_ALL)) >= 1


def test_org_grant_partial_unique_pg(adapter):
    d = _mk(adapter, url="https://o.com")
    assert adapter.add_grant(d.id, grantee_type="org", grantee_id=None, actor="t") is True
    assert (
        adapter.add_grant(d.id, grantee_type="org", grantee_id=None, actor="t") is True
    )  # idempotent
    assert len(adapter.list_grants(d.id)) == 1


def test_concurrent_source_grant_replacements_never_leave_union_pg(adapter):
    doc = _mk(adapter, url="https://concurrent-source-grants.com")
    assert adapter.list_grants(doc.id) == []
    now = datetime.now(timezone.utc)
    first_deleted, second_started, second_deleted = Event(), Event(), Event()
    release_first, release_second = Event(), Event()
    snapshot = local()
    second_pid = []

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if getattr(snapshot, "name", None) == "second" and not second_pid:
            second_pid.append(conn.connection.driver_connection.info.backend_pid)
            second_started.set()

    def after_execute(conn, cursor, statement, parameters, context, executemany):
        if not context.isdelete or context.compiled.statement.table.name != "doc_grants":
            return
        if getattr(snapshot, "name", None) == "first":
            first_deleted.set()
            assert release_first.wait(10), "first replacement was not released"
        elif getattr(snapshot, "name", None) == "second":
            second_deleted.set()
            assert release_second.wait(10), "second replacement was not released"

    def replace(name, person_id, synced_at):
        snapshot.name = name
        return adapter.replace_source_grants(
            doc.id,
            origin="google_drive",
            grants=[
                SourceGrant(
                    grantee_type="person",
                    grantee_id=person_id,
                    source_permission_id=name,
                    source_principal=f"{name}@example.com",
                    source_role="reader",
                )
            ],
            synced_at=synced_at,
            expires_at=synced_at + timedelta(hours=48),
            actor=name,
        )

    engine = adapter._engine
    event.listen(engine, "before_cursor_execute", before_execute)
    event.listen(engine, "after_cursor_execute", after_execute)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(replace, "first", _P1, now)
            try:
                assert first_deleted.wait(5)
                second = executor.submit(replace, "second", UUID(int=2), now + timedelta(minutes=1))
                assert second_started.wait(5)
                # Wait until B either blocks on A's document lock or (without the
                # fix) deletes the empty grant set before A has inserted anything.
                blocked = False
                deadline = monotonic() + 5
                while not second_deleted.is_set() and monotonic() < deadline:
                    with engine.connect() as conn:
                        blocked = conn.execute(
                            text(
                                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": second_pid[0]},
                        ).scalar_one()
                    if blocked:
                        break
                    sleep(0.01)
                assert blocked or second_deleted.is_set(), "second replacement never reached DB"
                release_first.set()
                assert first.result(timeout=5) is True
                release_second.set()
                assert second.result(timeout=5) is True
            finally:
                release_first.set()
                release_second.set()
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
        event.remove(engine, "after_cursor_execute", after_execute)

    assert [grant.grantee_id for grant in adapter.list_grants(doc.id)] == [UUID(int=2)]
    assert adapter.get_doc(doc.id).source_access_synced_at == now + timedelta(minutes=1)
    assert blocked is True


def test_replace_source_grants_preserves_manual_and_revokes_old_source_rows_pg(adapter):
    d = _mk(adapter, url="https://source-grants.com")
    now = datetime.now(timezone.utc)
    adapter.add_grant(d.id, grantee_type="person", grantee_id=_P1, actor="admin")
    adapter.replace_source_grants(
        d.id,
        origin="google_drive",
        grants=[
            SourceGrant(
                grantee_type="team",
                grantee_id=_T1,
                source_permission_id="permission-1",
                source_principal="team@example.com",
                source_role="reader",
                source_inherited_from=["folder-1"],
            )
        ],
        synced_at=now,
        expires_at=now + timedelta(hours=48),
        actor="sync",
    )
    ordinary_member = Actor(person_id=uuid4(), team_ids=frozenset({_T1}))
    synced_member = Actor(
        person_id=ordinary_member.person_id,
        team_ids=frozenset({_T1}),
        source_team_ids=frozenset({_T1}),
    )
    assert adapter.get_doc(d.id, visibility=ordinary_member) is None
    assert adapter.get_doc(d.id, visibility=synced_member) is not None
    adapter.replace_source_grants(
        d.id,
        origin="google_drive",
        grants=[],
        synced_at=now,
        expires_at=now + timedelta(hours=48),
        actor="sync",
    )
    grants = adapter.list_grants(d.id)
    assert [(g.origin, g.grantee_type, g.grantee_id) for g in grants] == [("manual", "person", _P1)]


def test_list_docs_batched_tag_hydration_matches_per_doc(adapter):
    """list_docs hydrates tags via a single batched query; the tags attached to
    each doc must be identical (same values, same tag-sorted order) to what
    get_doc returns per-doc, across a multi-doc, multi-tag catalog — including
    docs with no tags."""
    d1 = _mk(adapter, url="https://one.com", tags=["gamma", "alpha", "beta"])
    d2 = _mk(adapter, url="https://two.com", tags=["zeta"])
    d3 = _mk(adapter, url="https://three.com", tags=[])
    listed = {d.id: d for d in adapter.list_docs(active_only=True)}
    for doc_id in (d1.id, d2.id, d3.id):
        assert listed[doc_id].tags == adapter.get_doc(doc_id).tags
    assert listed[d1.id].tags == ["alpha", "beta", "gamma"]  # tag-sorted
    assert listed[d3.id].tags == []


def test_pg_list_docs_has_content_selects_exactly_the_contentless(adapter):
    """Postgres parity for the in-memory has_content partition: the correlated
    EXISTS must agree with the in-memory row-presence check, or backfill
    discovery finds a different set in prod than the fast suite proves."""
    with_text = _mk(adapter, url="https://has.com")
    without_text = _mk(adapter, url="https://missing.com")
    adapter.upsert_doc_content(with_text.id, content_text="body", content_hash="h", fetched_at=None)
    assert [d.id for d in adapter.list_docs(has_content=False)] == [without_text.id]
    assert [d.id for d in adapter.list_docs(has_content=True)] == [with_text.id]


def test_pg_list_docs_has_content_none_does_not_filter(adapter):
    with_text = _mk(adapter, url="https://has.com")
    without_text = _mk(adapter, url="https://missing.com")
    adapter.upsert_doc_content(with_text.id, content_text="body", content_hash="h", fetched_at=None)
    assert {d.id for d in adapter.list_docs()} == {with_text.id, without_text.id}


def test_pg_list_docs_has_content_keys_on_content_row_not_snapshot(adapter):
    """A content_snapshot with no doc_content row must still read as
    contentless — same rule the in-memory adapter enforces."""
    doc = _mk(adapter, url="https://snapshot-only.com")
    adapter.update_doc(doc.id, {"content_snapshot": "preview"}, actor="t")
    listed = adapter.list_docs(has_content=False)
    assert [d.id for d in listed] == [doc.id]
    assert listed[0].content_snapshot == "preview"


def test_pg_list_docs_has_content_composes_with_visibility(adapter):
    """The EXISTS clause is ANDed with the visibility clause, so the filter
    cannot be used to enumerate docs the actor cannot see."""
    mine = _mk(adapter, url="https://mine.com")
    _mk(adapter, url="https://not-mine.com")
    adapter.add_grant(mine.id, grantee_type="person", grantee_id=_P1, actor="t")
    actor = Actor(person_id=_P1, team_ids=frozenset())
    assert [d.id for d in adapter.list_docs(has_content=False, visibility=actor)] == [mine.id]
    assert adapter.list_docs(has_content=False, visibility=DENY) == []
    assert len(adapter.list_docs(has_content=False, visibility=SEE_ALL)) == 2


def test_pg_list_docs_has_content_composes_with_other_filters(adapter):
    _mk(adapter, url="https://untagged.com")
    tagged = _mk(adapter, url="https://tagged.com", tags=["x"])
    assert [d.id for d in adapter.list_docs(has_content=False, tag="x")] == [tagged.id]
    adapter.upsert_doc_content(tagged.id, content_text="body", content_hash="h", fetched_at=None)
    assert adapter.list_docs(has_content=False, tag="x") == []


def test_pg_upsert_doc_content_round_trips(adapter):
    doc = _mk(adapter)
    adapter.upsert_doc_content(
        doc.id, content_text="full body", content_hash="hash1", fetched_at=None
    )
    assert adapter.get_doc_content(doc.id) == "full body"


def test_pg_upsert_doc_content_updates_on_conflict(adapter):
    doc = _mk(adapter)
    adapter.upsert_doc_content(doc.id, content_text="first", content_hash="hash1", fetched_at=None)
    adapter.upsert_doc_content(doc.id, content_text="second", content_hash="hash2", fetched_at=None)
    assert adapter.get_doc_content(doc.id) == "second"


def test_pg_get_doc_content_none_when_absent(adapter):
    doc = _mk(adapter)
    assert adapter.get_doc_content(doc.id) is None


def test_pg_get_doc_content_withheld_from_stranger(adapter):
    doc = _mk(adapter)
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    stranger = Actor(person_id=uuid4(), team_ids=frozenset())
    assert adapter.get_doc_content(doc.id, visibility=stranger) is None


def test_pg_get_doc_content_returned_to_granted_actor(adapter):
    doc = _mk(adapter)
    person_id = uuid4()
    adapter.add_grant(doc.id, grantee_type="person", grantee_id=person_id, actor="test")
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    granted = Actor(person_id=person_id, team_ids=frozenset())
    assert adapter.get_doc_content(doc.id, visibility=granted) == "secret"


def test_pg_get_doc_content_denied_context_withholds(adapter):
    from contracts.visibility import DENY

    doc = _mk(adapter)
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    assert adapter.get_doc_content(doc.id, visibility=DENY) is None


def test_pg_get_doc_content_scoped_to_requested_doc(adapter):
    visible = _mk(adapter, url="https://visible.com")
    secret = _mk(adapter, url="https://secret.com")
    person_id = uuid4()
    adapter.add_grant(visible.id, grantee_type="person", grantee_id=person_id, actor="t")
    adapter.upsert_doc_content(secret.id, content_text="secret", content_hash="h", fetched_at=None)
    actor = Actor(person_id=person_id, team_ids=frozenset())
    # The actor can see `visible` but NOT `secret`. A cross join would leak
    # `secret`'s content because *some* doc is visible to this actor.
    assert adapter.get_doc_content(secret.id, visibility=actor) is None


def test_pg_get_doc_content_meta_round_trips_hash_and_fetched_at(adapter):
    from datetime import datetime, timezone

    doc = _mk(adapter)
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    adapter.upsert_doc_content(
        doc.id, content_text="full body", content_hash="hash1", fetched_at=now
    )
    meta = adapter.get_doc_content_meta(doc.id)
    assert meta is not None
    assert meta.content_hash == "hash1"
    assert meta.fetched_at == now


def test_pg_get_doc_content_meta_none_when_absent(adapter):
    doc = _mk(adapter)
    assert adapter.get_doc_content_meta(doc.id) is None


def test_pg_get_doc_content_meta_withheld_from_stranger(adapter):
    doc = _mk(adapter)
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    stranger = Actor(person_id=uuid4(), team_ids=frozenset())
    assert adapter.get_doc_content_meta(doc.id, visibility=stranger) is None


def test_pg_get_doc_content_meta_returned_to_granted_actor(adapter):
    doc = _mk(adapter)
    person_id = uuid4()
    adapter.add_grant(doc.id, grantee_type="person", grantee_id=person_id, actor="test")
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    granted = Actor(person_id=person_id, team_ids=frozenset())
    meta = adapter.get_doc_content_meta(doc.id, visibility=granted)
    assert meta is not None
    assert meta.content_hash == "h"


def test_pg_get_doc_content_meta_denied_context_withholds(adapter):
    from contracts.visibility import DENY

    doc = _mk(adapter)
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="h", fetched_at=None)
    assert adapter.get_doc_content_meta(doc.id, visibility=DENY) is None


def test_pg_get_doc_content_meta_scoped_to_requested_doc(adapter):
    visible = _mk(adapter, url="https://visible-meta.com")
    secret = _mk(adapter, url="https://secret-meta.com")
    person_id = uuid4()
    adapter.add_grant(visible.id, grantee_type="person", grantee_id=person_id, actor="t")
    adapter.upsert_doc_content(secret.id, content_text="secret", content_hash="h", fetched_at=None)
    actor = Actor(person_id=person_id, team_ids=frozenset())
    # The actor can see `visible` but NOT `secret`. A cross join would leak
    # `secret`'s content metadata because *some* doc is visible to this actor.
    assert adapter.get_doc_content_meta(secret.id, visibility=actor) is None


@pytest.mark.parametrize("owner_field", ["owning_person_id", "owning_team_id"])
def test_ownership_requires_valid_grant_and_source_revocation_hides_doc(adapter, owner_field):
    doc = _mk(adapter)
    adapter.update_doc(
        doc.id, {owner_field: _P1 if owner_field == "owning_person_id" else _T1}, actor="t"
    )
    adapter.upsert_doc_content(doc.id, content_text="secret", content_hash="hash", fetched_at=None)
    actor = Actor(_P1, frozenset({_T1}))
    assert adapter.get_doc(doc.id, visibility=actor) is None
    assert adapter.list_docs(visibility=actor) == []
    assert adapter.get_doc_content(doc.id, visibility=actor) is None
    assert adapter.get_doc_content_meta(doc.id, visibility=actor) is None

    now = datetime.now(timezone.utc)
    grant = SourceGrant(
        grantee_type="person",
        grantee_id=_P1,
        source_permission_id="p1",
        source_principal="one@example.com",
        source_role="reader",
    )
    for grants, visible in [([grant], True), ([], False)]:
        adapter.replace_source_grants(
            doc.id,
            origin="google_drive",
            grants=grants,
            synced_at=now,
            expires_at=now + timedelta(hours=48),
            actor="sync",
        )
        assert (adapter.get_doc(doc.id, visibility=actor) is not None) is visible
        assert bool(adapter.list_docs(visibility=actor)) is visible
        assert (adapter.get_doc_content(doc.id, visibility=actor) is not None) is visible
        assert (adapter.get_doc_content_meta(doc.id, visibility=actor) is not None) is visible

    adapter.add_grant(doc.id, grantee_type="person", grantee_id=_P1, actor="admin")
    assert adapter.get_doc(doc.id, visibility=actor) is not None


class TestGoogleIdentity(GoogleIdentityCases):
    pass


class TestDocIdentity(DocIdentityCases):
    pass


class TestReembedIntegration(ReembedIntegrationCases):
    pass


def test_email_submission_storage_error_omits_private_mail_parameters(adapter):
    import traceback

    from contracts.email import EmailStorageError, EmailSubmission

    now = datetime.now(timezone.utc)
    sub = EmailSubmission(
        submission_id=uuid4(),
        mailbox_identity="misty@utmist.ca",
        gmail_message_id="msg_lock_timeout",
        gmail_thread_id="thr_lock_timeout",
        outer_message_id="<lock-timeout@utoronto.ca>",
        submitter_person_id=uuid4(),
        submitter_label="Private Member",
        verified_sender_email="secret-sender@utoronto.ca",
        auth_mechanism="dmarc_pass",
        received_at=now,
        subject="Confidential Sponsor Subject",
        pending_payload={"forwarder_note": "TOP-SECRET-FORWARDER-NOTE", "forwarded_body": "BODY"},
        created_at=now,
        updated_at=now,
        created_by="email-poller",
        updated_by="email-poller",
    )

    blocker = create_engine(get_settings().database_url.get_secret_value(), future=True)
    timed = create_engine(
        get_settings().database_url.get_secret_value(),
        future=True,
        connect_args={"options": "-c lock_timeout=50ms"},
    )
    try:
        with blocker.begin() as conn:
            # EXCLUSIVE allows the preliminary SELECT (ACCESS SHARE) to finish
            # and blocks the INSERT (ROW EXCLUSIVE) carrying private mail fields.
            conn.execute(text("LOCK TABLE email_submissions IN EXCLUSIVE MODE"))
            timed_adapter = PostgresStorageAdapter(timed)
            try:
                timed_adapter.put_email_submission(sub)
                pytest.fail("expected EmailStorageError on Postgres lock timeout")
            except EmailStorageError as exc:
                tb = traceback.format_exc()
                assert exc.__cause__ is None
                assert exc.__suppress_context__ is True
                for secret in (
                    "secret-sender@utoronto.ca",
                    "Confidential Sponsor Subject",
                    "TOP-SECRET-FORWARDER-NOTE",
                ):
                    assert secret not in str(exc)
                    assert secret not in tb
    finally:
        timed.dispose()
        blocker.dispose()


def test_catalog_email_submission_storage_error_omits_private_content_parameters(adapter):
    import traceback

    from contracts.email import EmailStorageError, EmailSubmission
    from contracts.fetcher import FetchResult

    now = datetime.now(timezone.utc)
    person_id = uuid4()
    stored, _ = adapter.put_email_submission(
        EmailSubmission(
            submission_id=uuid4(),
            mailbox_identity="misty@utmist.ca",
            gmail_message_id="msg_cat_lock",
            gmail_thread_id="thr_cat_lock",
            outer_message_id="<cat-lock@utoronto.ca>",
            submitter_person_id=person_id,
            submitter_label="Private Member",
            verified_sender_email="secret-catalog@utoronto.ca",
            auth_mechanism="dmarc_pass",
            received_at=now,
            subject="Confidential Catalog Subject",
            google_document_id="gdoc_cat_lock_1",
            doc_url="https://docs.google.com/document/d/gdoc_cat_lock_1/edit",
            pending_payload={"forwarded_body": "TOP-SECRET-PENDING-PAYLOAD-999"},
            created_at=now,
            updated_at=now,
            created_by="email-poller",
            updated_by="email-poller",
        )
    )
    grant = SourceGrant(
        grantee_type="person",
        grantee_id=person_id,
        source_permission_id="user:secret",
        source_principal="secret-catalog@utoronto.ca",
        source_role="reader",
    )
    fetch_res = FetchResult(
        title="Confidential Catalog Title",
        content="TOP-SECRET-EMAIL-ARCHIVE-BODY-999",
        content_snapshot="TOP-SECRET-EMAIL-ARCHIVE-BODY-999",
    )

    blocker = create_engine(get_settings().database_url, future=True)
    timed = create_engine(
        get_settings().database_url,
        future=True,
        connect_args={"options": "-c lock_timeout=50ms"},
    )
    try:
        with blocker.begin() as conn:
            # Lock doc_content so catalog_email_submission fails specifically while
            # binding content_text into INSERT INTO doc_content ...
            conn.execute(text("LOCK TABLE doc_content IN EXCLUSIVE MODE"))
            timed_adapter = PostgresStorageAdapter(timed)
            try:
                timed_adapter.catalog_email_submission(
                    stored,
                    fetch_res,
                    [grant],
                    expires_at=now + timedelta(hours=48),
                    actor="email-records",
                )
                pytest.fail("expected EmailStorageError on doc_content lock timeout")
            except EmailStorageError as exc:
                tb = traceback.format_exc()
                assert exc.__cause__ is None
                assert exc.__suppress_context__ is True
                for secret in (
                    "TOP-SECRET-EMAIL-ARCHIVE-BODY-999",
                    "TOP-SECRET-PENDING-PAYLOAD-999",
                    "Confidential Catalog Subject",
                    "secret-catalog@utoronto.ca",
                ):
                    assert secret not in str(exc)
                    assert secret not in tb
    finally:
        timed.dispose()
        blocker.dispose()


def test_refetch_and_reingest_content_storage_error_omits_private_body(adapter):
    import traceback

    from contracts.fetcher import FetchResult, SourcePermission
    from contracts.storage import ContentStorageError
    from src.api.routers.docs import _refetch_doc_source
    from src.fetch.registry import FetcherRegistry
    from tests.email_pipeline_cases import FakePipelineDirectory

    url = "https://docs.google.com/document/d/gdoc_refetch_secret/edit"
    doc = adapter.create_doc(
        url=url,
        url_normalized=url,
        title="Private Forward",
        description=None,
        source_id="gdocs",
        owning_team_id=None,
        owning_team_label=None,
        owning_person_id=None,
        owning_person_label=None,
        content_snapshot=None,
        fetched_at=None,
        tags=[],
        actor="test",
    )
    secret_body = "TOP-SECRET-REFETCH-EMAIL-BODY-777"

    class _FakeFetchers(FetcherRegistry):
        def __init__(self):
            super().__init__({})

        def fetch_for(self, source_id, url):
            return FetchResult(
                title="Private Forward",
                content=secret_body,
                content_snapshot=secret_body,
                permissions=[
                    SourcePermission(
                        permission_id="u1",
                        principal_type="user",
                        principal="alice@utmist.ca",
                        role="reader",
                    )
                ],
            )

    blocker = create_engine(get_settings().database_url, future=True)
    timed = create_engine(
        get_settings().database_url,
        future=True,
        connect_args={"options": "-c lock_timeout=50ms"},
    )
    try:
        with blocker.begin() as conn:
            conn.execute(text("LOCK TABLE doc_content IN EXCLUSIVE MODE"))
            timed_adapter = PostgresStorageAdapter(timed)
            try:
                _refetch_doc_source(
                    doc,
                    storage=timed_adapter,
                    fetchers=_FakeFetchers(),
                    directory=FakePipelineDirectory(),
                    actor="refetch-test",
                    source_access_max_age_hours=48,
                )
                pytest.fail("expected ContentStorageError on doc_content lock timeout")
            except ContentStorageError as exc:
                tb = traceback.format_exc()
                assert exc.__cause__ is None
                assert exc.__suppress_context__ is True
                assert secret_body not in str(exc)
                assert secret_body not in tb

            res = ingest_doc(
                DocIngest(url=doc.url),
                storage=timed_adapter,
                fetchers=_FakeFetchers(),
                directory=FakePipelineDirectory(),
                actor="reingest-test",
            )
            assert any("content storage unavailable" in w for w in res.warnings)
            assert secret_body not in " ".join(res.warnings)
    finally:
        timed.dispose()
        blocker.dispose()
