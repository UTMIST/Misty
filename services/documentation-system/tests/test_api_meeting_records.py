from datetime import timedelta
from uuid import uuid4
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.deps import get_directory, get_fetchers, get_meeting_writer, get_storage
from src.api.hashing import generate_key
from src.api.routers.meeting_records import get_records
from src.config import Settings
from src.content import content_hash
from src.fetch.meeting import HttpMeetingWriter
from src.meeting_records import MeetingRecords
from src.storage.in_memory import InMemoryStorageAdapter
from tests.conftest import build_seed_sources
from tests.meeting_record_cases import Directory, Writer, NOW, payload
from tests.chunk_storage_cases import make_chunk
from tests.fake_embedder import FakeEmbedder

AUTH = {"X-API-Key": "dev-api-key-change-me"}


@pytest.fixture
def flow():
    storage = InMemoryStorageAdapter(build_seed_sources())
    writer = Writer()
    directory = Directory()
    records = MeetingRecords(
        storage,
        writer,
        directory,
        Settings(_env_file=None),
        embedder=FakeEmbedder(),
        now=lambda: NOW,
    )
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_records] = lambda: records
    app.dependency_overrides[get_directory] = lambda: directory
    app.dependency_overrides[get_fetchers] = lambda: SimpleNamespace(meeting_writer=writer)
    with TestClient(app) as client:
        yield client, records, writer


def test_accept_replay_conflict_status_and_attested_actor(flow):
    client, records, writer = flow
    path = f"/meeting-records/{uuid4()}"
    response = client.put(path, headers=AUTH, json=payload().model_dump(mode="json"))
    assert response.status_code == 202
    assert "transcript" not in response.text and "pending_payload" not in response.text
    current = client.get(path, headers=AUTH).json()
    assert current["persistence_status"] == "saved" and current["doc_id"]
    assert current["created_by"] == "env-bootstrap"
    assert client.put(path, headers=AUTH, json=payload().model_dump(mode="json")).status_code == 200
    changed = payload().model_dump(mode="json") | {"summary": "different"}
    assert client.put(path, headers=AUTH, json=changed).status_code == 409
    assert len(writer.created) == 1


def test_default_coordinator_wiring_indexes_after_acceptance(flow):
    client, records, writer = flow
    del client.app.dependency_overrides[get_records]
    client.app.dependency_overrides[get_meeting_writer] = lambda: writer
    meeting_id = uuid4()
    response = client.put(
        f"/meeting-records/{meeting_id}", headers=AUTH, json=payload().model_dump(mode="json")
    )
    assert response.status_code == 202
    saved = records.storage.get_meeting(meeting_id)
    assert saved.persistence_status == "saved" and not saved.index_pending
    assert records.storage.list_doc_chunks(saved.doc_id)


def test_scope_and_validation_before_external_work(flow):
    client, records, writer = flow
    key, prefix, digest = generate_key()
    records.storage.create_api_key(
        name="read-only", prefix=prefix, key_hash=digest, scopes=["meetings:read"], actor="admin"
    )
    path = f"/meeting-records/{uuid4()}"
    assert (
        client.put(
            path, headers={"X-API-Key": key}, json=payload().model_dump(mode="json")
        ).status_code
        == 403
    )
    assert (
        client.put(
            path, headers=AUTH, json=payload().model_dump(mode="json") | {"actor": "forged"}
        ).status_code
        == 422
    )
    assert not writer.created and not records.storage.list_meetings()


@pytest.mark.parametrize("operation", ["ingest", "refetch", "refresh"])
@pytest.mark.parametrize("confirmed", [False, True])
def test_owner_404_preserves_content_and_grant_ttl_until_independently_confirmed(
    flow, operation, confirmed
):
    client, records, writer = flow
    r, _ = records.accept(uuid4(), payload(), actor="meeting")
    records.advance(r.meeting_id)
    r = records.storage.get_meeting(r.meeting_id)
    before = records.storage.get_doc(r.doc_id)
    grants = records.storage.list_grants(r.doc_id)
    chunks = [
        make_chunk(text="The current Google body", source_title_hash=content_hash(before.title))
    ]
    records.storage.replace_doc_chunks(r.doc_id, chunks)
    # Due for source-access refresh without waiting in real time.
    records.storage.update_doc(
        r.doc_id,
        {
            "source_access_attempted_at": NOW - timedelta(days=1000),
            "source_access_synced_at": NOW - timedelta(days=1000),
        },
        actor="test",
    )
    writer.fail = "fetch"
    writer.state = "trashed" if confirmed else "inaccessible"
    if operation == "ingest":
        response = client.post("/docs", headers=AUTH, json={"url": r.doc_url})
        assert response.status_code in {200, 201}
    elif operation == "refetch":
        assert client.post(f"/docs/{r.doc_id}/refetch", headers=AUTH).status_code == 502
    else:
        assert client.post("/docs/source-access/refresh-due", headers=AUTH).status_code == 200
    doc = records.storage.get_doc(r.doc_id)
    if confirmed:
        assert doc.purged_at and not doc.active
        assert not records.storage.get_doc_content(r.doc_id)
        assert records.storage.list_grants(r.doc_id) == []
        assert records.storage.list_doc_chunks(r.doc_id) == []
    else:
        assert doc.content_snapshot == before.content_snapshot
        assert records.storage.get_doc_content(r.doc_id) == "The current Google body"
        assert records.storage.list_grants(r.doc_id) == grants
        assert records.storage.list_doc_chunks(r.doc_id) == chunks
        assert records.storage.get_meeting(r.meeting_id).persistence_status == "inaccessible"


@pytest.mark.parametrize("trusted, expected", [(True, "synthetic"), (False, "member")])
def test_delivery_listing_only_exposes_bounded_attested_origin(
    flow, monkeypatch, trusted, expected
):
    client, records, _ = flow
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setenv("TELEMETRY_TRAFFIC", "member")
    monkeypatch.setenv("TELEMETRY_TRUSTED_TRAFFIC_KEYS", "meeting-service")
    token, prefix, hashed = generate_key()
    records.storage.create_api_key(
        name="meeting-service" if trusted else "other-client",
        prefix=prefix,
        key_hash=hashed,
        scopes=["meetings:write"],
        actor="admin",
    )
    headers = {
        "X-API-Key": token,
        "traceparent": "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01",
        "x-misty-traffic": "synthetic",
    }
    meeting_id = uuid4()
    response = client.put(
        f"/meeting-records/{meeting_id}", headers=headers, json=payload().model_dump(mode="json")
    )
    assert response.status_code == 202
    query = "/meeting-records?persistence_status=saved&delivery_status=pending"
    [plain] = client.get(query, headers=AUTH).json()
    assert "delivery_traffic" not in plain
    query += "&include_delivery_traffic=true"
    assert client.get(query).status_code == 401
    assert client.get(query, headers=headers).status_code == 403
    [delivery] = client.get(query, headers=AUTH).json()
    assert delivery == {**plain, "delivery_traffic": expected}
    assert "accept_traceparent" not in delivery and "accept_traffic" not in delivery
    assert headers["traceparent"] not in str(delivery)
    records.now = lambda: records.storage.get_meeting(meeting_id).created_at + timedelta(days=30)
    assert client.get(query, headers=AUTH).json() == [plain]


def test_ambiguous_retry_preserves_delivery_receipt_and_cannot_reopen_posted(flow):
    client, records, _ = flow
    record, _ = records.accept(uuid4(), payload(), actor="meeting")
    records.advance(record.meeting_id)
    path = f"/meeting-records/{record.meeting_id}/delivery"

    def update(status, message=None):
        return client.patch(
            path, headers=AUTH, json={"status": status, "discord_message_id": message}
        )

    assert update("posted", " ").status_code == 422
    # A history lookup recovers the receipt, but the title refresh needs a retry.
    assert update("pending", "original").json()["discord_message_id"] == "original"
    assert update("pending", "stale").json()["discord_message_id"] == "original"
    for stale_id in ("stale", None):
        assert update("failed", stale_id).json()["discord_message_id"] == "original"
    retry = update("pending")
    assert retry.status_code == 200
    assert retry.json()["delivery_status"] == "pending"
    assert retry.json()["discord_message_id"] == "original"
    assert update("pending").json()["version"] == retry.json()["version"]
    assert update("posted", "confirmed").status_code == 200
    assert update("pending", "stale").status_code == 409
    # A worker read pending before its peer posted. Its delayed failure sees
    # the committed receipt, and repeated acknowledgments are idempotent.
    version = records.storage.get_meeting(record.meeting_id).version
    for response in (update("failed"), update("posted", "confirmed")):
        assert response.status_code == 200
        assert response.json()["delivery_status"] == "posted"
        assert response.json()["version"] == version
    assert update("posted", "different").status_code == 409
    final = records.storage.get_meeting(record.meeting_id)
    assert (final.delivery_status, final.discord_message_id) == ("posted", "confirmed")


def test_peer_posts_between_delivery_read_and_versioned_write(flow, monkeypatch):
    client, records, _ = flow
    record, _ = records.accept(uuid4(), payload(), actor="meeting")
    records.advance(record.meeting_id)
    storage = records.storage
    change = storage.change_meeting

    def raced(snapshot, changes, **kwargs):
        change(snapshot, {"delivery_status": "posted", "discord_message_id": "peer"}, actor="peer")
        return change(snapshot, changes, **kwargs)

    monkeypatch.setattr(storage, "change_meeting", raced)
    reply = client.patch(
        f"/meeting-records/{record.meeting_id}/delivery", headers=AUTH, json={"status": "failed"}
    )
    assert reply.status_code == 200
    assert reply.json()["delivery_status"] == "posted"
    assert storage.get_meeting(record.meeting_id).discord_message_id == "peer"


def test_malformed_create_receipt_retains_lease_and_prevents_second_create(flow):
    client, records, _ = flow
    creates = []

    def connector(request):
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json=[])
        creates.append(request.url.path)
        return httpx.Response(200, content=b"null")

    with httpx.Client(transport=httpx.MockTransport(connector)) as transport:
        records.writer = HttpMeetingWriter("http://fixture", "key", client=transport)
        path = f"/meeting-records/{uuid4()}"
        client.put(path, headers=AUTH, json=payload().model_dump(mode="json")).raise_for_status()
        current = client.post(path + "/retry", headers=AUTH).json()
        assert creates == ["/google/docs"]
        assert current["persistence_status"] == "create_uncertain"


def test_remove_requires_positive_connector_delete_receipt(flow):
    client, records, _ = flow
    path = f"/meeting-records/{uuid4()}"
    client.put(path, headers=AUTH, json=payload().model_dump(mode="json")).raise_for_status()
    replies = iter([{"status": "inaccessible"}, {"status": "deleted"}])

    def connector(request):
        if request.method == "DELETE":
            return httpx.Response(200, json=next(replies))
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(connector)) as transport:
        records.writer = HttpMeetingWriter("http://fixture", "key", client=transport)
        response = client.post(path + "/remove", headers=AUTH).json()
        assert response["persistence_status"] == "removing"
        assert set(response["google_deletions"].values()) == {"pending"}
        assert client.post(path + "/remove", headers=AUTH).json()["persistence_status"] == "removed"


@pytest.mark.parametrize("receipt", [[], {"status": []}])
def test_refetch_keeps_content_when_owner_status_receipt_is_malformed(flow, receipt):
    client, records, _ = flow
    record, _ = records.accept(uuid4(), payload(), actor="meeting")
    records.advance(record.meeting_id)
    doc_id = records.storage.get_meeting(record.meeting_id).doc_id

    def connector(request):
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json=receipt)
        return httpx.Response(404, json={"detail": {"code": "google_404"}})

    with httpx.Client(transport=httpx.MockTransport(connector)) as transport:
        writer = HttpMeetingWriter("http://fixture", "key", client=transport)
        client.app.dependency_overrides[get_fetchers] = lambda: SimpleNamespace(
            meeting_writer=writer
        )
        assert client.post(f"/docs/{doc_id}/refetch", headers=AUTH).status_code == 502
        assert records.storage.get_meeting(record.meeting_id).persistence_status == "inaccessible"
        assert records.storage.get_doc_content(doc_id)
