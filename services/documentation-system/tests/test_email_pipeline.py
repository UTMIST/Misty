from datetime import datetime, timezone
import logging
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from contracts.email import EmailDocWriteError
from src.api.app import create_app
from src.api.deps import (
    get_directory,
    get_email_doc_writer,
    get_embedder,
    get_embeddings,
    get_gmail_client,
    get_storage,
)
from src.api.hashing import generate_key
from src.api.routers.email_submissions import get_email_service
from src.config import Settings
from src.directory.http_client import HttpDirectoryClient
from src.email_submissions import EmailSubmissions
from src.fetch.email_docs import HttpEmailDocWriter
from src.storage.in_memory import InMemoryStorageAdapter
from tests.conftest import build_seed_sources
from tests.email_pipeline_cases import (
    ALICE_ID,
    BOB_ID,
    EmailPipelineCases,
    FakeEmailDocWriter,
    FakePipelineDirectory,
    SPONSOR_TEAM_ID,
    UNSYNCED_TEAM_ID,
    make_synthetic_forward,
    query_embedding,
)
from tests.email_submission_cases import Clock, FakeGmailClient, MAILBOX
from tests.fake_embedder import FakeEmbedder


class TestEmailPipelineInMemory(EmailPipelineCases):
    @pytest.fixture
    def adapter(self):
        return InMemoryStorageAdapter(build_seed_sources())


class _FakeQueryEmbeddings:
    def embed_query(self, query: str):
        return query_embedding(query)


def _issue_key(storage, name: str, scopes: list[str]) -> str:
    plain, prefix, key_hash = generate_key()
    storage.create_api_key(name=name, prefix=prefix, key_hash=key_hash, scopes=scopes, actor="test")
    return plain


def test_http_routes_end_to_end_sharing_search_revocation_and_removal(caplog):
    storage = InMemoryStorageAdapter(build_seed_sources())
    clock = Clock(datetime.now(timezone.utc).replace(microsecond=0))
    gmail = FakeGmailClient()
    directory = FakePipelineDirectory()
    writer = FakeEmailDocWriter(now=clock)
    embedder = FakeEmbedder()
    settings = Settings(_env_file=None, email_mailbox_identity=MAILBOX)
    svc = EmailSubmissions(
        storage,
        gmail,
        directory,
        settings,
        writer=writer,
        embedder=embedder,
        now=clock,
    )

    # Configure Discord channel 999888777 -> Sponsorship team on fake directory for POST /search.
    directory.get_channel_source_team_ids = lambda guild_id, channel_id: (
        frozenset({SPONSOR_TEAM_ID})
        if (guild_id, channel_id) == ("111222333", "999888777")
        else frozenset()
    )
    directory.get_active_team_ids = lambda person_id: (
        frozenset({SPONSOR_TEAM_ID}) if person_id == BOB_ID else frozenset()
    )
    directory.get_source_access_team_ids = lambda person_id: (
        frozenset({SPONSOR_TEAM_ID}) if person_id == BOB_ID else frozenset()
    )

    gmail.add(make_synthetic_forward("msg_http_1"))

    poller_key = _issue_key(storage, "email-poller", ["emails:write"])
    bot_key = _issue_key(
        storage,
        "discord-bot",
        ["docs:read", "emails:read", "emails:write", "act-as-user", "act-as-channel"],
    )

    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_gmail_client] = lambda: gmail
    app.dependency_overrides[get_directory] = lambda: directory
    app.dependency_overrides[get_email_doc_writer] = lambda: writer
    app.dependency_overrides[get_embedder] = lambda: embedder
    app.dependency_overrides[get_embeddings] = lambda: _FakeQueryEmbeddings()
    app.dependency_overrides[get_email_service] = lambda: svc

    caplog.set_level(logging.INFO, logger="documentation_system.audit")
    with TestClient(app) as client:
        # 1. Poll archives Doc & indexes inline.
        poll_resp = client.post("/email-submissions/poll", headers={"X-API-Key": poller_key})
        assert poll_resp.status_code == 200 and poll_resp.json()["accepted"] == 1

        alice_headers = {"X-API-Key": bot_key, "X-On-Behalf-Of": str(ALICE_ID)}
        bob_headers = {"X-API-Key": bot_key, "X-On-Behalf-Of": str(BOB_ID)}
        chan_headers = {
            "X-API-Key": bot_key,
            "X-Guild-ID": "111222333",
            "X-Channel-ID": "999888777",
        }

        items = client.get("/email-submissions", headers=alice_headers).json()
        assert len(items) == 1
        sub_id = items[0]["submission_id"]
        assert items[0]["search_status"] == "indexed"
        assert items[0]["confirmed_audience"]["private_to_submitter"] is True

        # 2. Private search works for Alice; channel search returns empty before explicit sharing.
        dm_hits = client.post(
            "/search", headers=alice_headers, json={"query": "CPSIF hardware prizes"}
        ).json()["results"]
        assert len(dm_hits) >= 1
        assert dm_hits[0]["url"] == items[0]["doc_url"]
        assert (
            client.post(
                "/search", headers=chan_headers, json={"query": "CPSIF hardware prizes"}
            ).json()["results"]
            == []
        )

        # 3. Unsynced team rejected with 409; poller key without act-as-user rejected with 403.
        assert (
            client.put(
                f"/email-submissions/{sub_id}/sharing",
                headers={"X-API-Key": poller_key},
                json={"team_ids": [str(SPONSOR_TEAM_ID)]},
            ).status_code
            == 403
        )
        assert (
            client.put(
                f"/email-submissions/{sub_id}/sharing",
                headers=alice_headers,
                json={"team_ids": [str(UNSYNCED_TEAM_ID)]},
            ).status_code
            == 409
        )

        # 4. Alice explicitly shares with Sponsorship -> channel search and Bob DM search now succeed!
        share_resp = client.put(
            f"/email-submissions/{sub_id}/sharing",
            headers=alice_headers,
            json={"team_ids": [str(SPONSOR_TEAM_ID)]},
        )
        assert share_resp.status_code == 200
        assert share_resp.json()["confirmed_audience"]["teams"] == [
            {"team_id": str(SPONSOR_TEAM_ID), "label": "Sponsorship"}
        ]
        assert (
            len(
                client.post(
                    "/search", headers=chan_headers, json={"query": "CPSIF hardware prizes"}
                ).json()["results"]
            )
            >= 1
        )
        assert (
            len(
                client.post(
                    "/search", headers=bob_headers, json={"query": "CPSIF hardware prizes"}
                ).json()["results"]
            )
            >= 1
        )

        # 5. Bob cannot remove Alice's submission (404); Alice removes it -> channel & DM search drop to []!
        assert (
            client.post(f"/email-submissions/{sub_id}/remove", headers=bob_headers).status_code
            == 404
        )
        rem_resp = client.post(f"/email-submissions/{sub_id}/remove", headers=alice_headers)
        assert rem_resp.status_code == 200
        assert rem_resp.json()["search_status"] == "removed"
        assert rem_resp.json()["doc_url"] is None
        assert (
            client.post(
                "/search", headers=chan_headers, json={"query": "CPSIF hardware prizes"}
            ).json()["results"]
            == []
        )
        assert (
            client.post(
                "/search", headers=alice_headers, json={"query": "CPSIF hardware prizes"}
            ).json()["results"]
            == []
        )

    audit = "\n".join(r.getMessage() for r in caplog.records)
    assert "CPSIF" not in audit
    assert "Acme Robotics" not in audit
    assert "alice.alias" not in audit


def test_http_directory_and_email_doc_writer_clients_validate_and_sanitize():
    def dir_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/people/{ALICE_ID}":
            return httpx.Response(200, json={"id": str(ALICE_ID), "active": True})
        if request.url.path == "/teams/google-groups":
            return httpx.Response(
                200,
                json=[
                    {
                        "team_id": str(SPONSOR_TEAM_ID),
                        "group_email": "sponsorship@utmist.ca",
                        "group_name": "groups/1",
                        "status": "synced",
                    },
                    {
                        "team_id": str(UNSYNCED_TEAM_ID),
                        "group_email": "events@utmist.ca",
                        "group_name": "groups/2",
                        "status": "needs_external_members",
                    },
                ],
            )
        if request.url.path == f"/teams/{SPONSOR_TEAM_ID}":
            return httpx.Response(
                200,
                json={
                    "id": str(SPONSOR_TEAM_ID),
                    "slug": "sponsorship",
                    "label": "Sponsorship",
                    "active": True,
                },
            )
        if request.url.path == f"/teams/{UNSYNCED_TEAM_ID}":
            return httpx.Response(
                200,
                json={
                    "id": str(UNSYNCED_TEAM_ID),
                    "slug": "events",
                    "label": "Events",
                    "active": True,
                },
            )
        return httpx.Response(404)

    dclient = HttpDirectoryClient(
        "http://directory.local",
        "k",
        client=httpx.Client(transport=httpx.MockTransport(dir_handler)),
    )
    assert dclient.is_person_active(ALICE_ID) is True
    assert dclient.is_person_active(uuid4()) is False
    teams = dclient.resolve_teams_for_sharing([SPONSOR_TEAM_ID, UNSYNCED_TEAM_ID])
    assert teams[SPONSOR_TEAM_ID].synced_group_email == "sponsorship@utmist.ca"
    assert teams[UNSYNCED_TEAM_ID].synced_group_email is None

    def writer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/google/email-docs":
            return httpx.Response(
                503,
                json={"detail": {"code": "writer_not_configured", "uncertain": False}},
            )
        if request.url.path.endswith("/sharing"):
            return httpx.Response(502, text="sensitive upstream failure body")
        return httpx.Response(404)

    wclient = HttpEmailDocWriter(
        "http://connectors.local",
        "k",
        client=httpx.Client(transport=httpx.MockTransport(writer_handler)),
    )
    with pytest.raises(EmailDocWriteError) as e1:
        wclient.create(
            submission_id=uuid4(),
            attempt_id=uuid4(),
            title="t",
            html="<p>x</p>",
        )
    assert e1.value.code == "writer_not_configured" and e1.value.uncertain is False

    with pytest.raises(EmailDocWriteError) as e2:
        wclient.share("doc1", "alice@utmist.ca", [])
    assert e2.value.uncertain is True
    assert "sensitive upstream" not in str(e2.value)
