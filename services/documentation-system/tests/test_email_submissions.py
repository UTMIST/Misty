from datetime import timedelta
import json
import logging
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from contracts.directory import DirectoryUnavailable
from contracts.email import GmailError
from src.api.app import create_app
from src.api.deps import get_directory, get_gmail_client, get_storage
from src.api.hashing import generate_key
from src.api.routers.email_submissions import get_email_service
from src.config import Settings
from src.directory.http_client import HttpDirectoryClient
from src.email_poll import run_poll
from src.email_submissions import EmailSubmissions
from src.fetch.gmail import HttpGmailClient
from src.storage.in_memory import InMemoryStorageAdapter
from tests.conftest import build_seed_sources
from tests.email_submission_cases import (
    ALICE_ID,
    BOB_ID,
    Clock,
    EmailSubmissionCases,
    FakeDirectory,
    FakeGmailClient,
    MAILBOX,
    make_candidate,
)

AUTH = {"X-API-Key": "dev-api-key-change-me"}


class TestEmailSubmissionsInMemory(EmailSubmissionCases):
    @pytest.fixture
    def adapter(self):
        return InMemoryStorageAdapter(build_seed_sources())


def _issue_key(storage, name: str, scopes: list[str]) -> str:
    plain, prefix, key_hash = generate_key()
    storage.create_api_key(name=name, prefix=prefix, key_hash=key_hash, scopes=scopes, actor="test")
    return plain


def test_api_visibility_submitter_isolation_and_pii_free_audit_logs(capsys, caplog):
    storage = InMemoryStorageAdapter(build_seed_sources())
    clock = Clock()
    gmail = FakeGmailClient()
    directory = FakeDirectory()
    settings = Settings(_env_file=None, email_mailbox_identity=MAILBOX)
    svc = EmailSubmissions(storage, gmail, directory, settings, now=clock)

    gmail.add(
        make_candidate(
            "msg_alice",
            thread_id="thr_a",
            sender="alice@utmist.ca",
            outer_message_id="<alice@utmist.ca>",
            subject="Fwd: Private Partnership Budget",
        )
    )
    gmail.add(
        make_candidate(
            "msg_bob",
            thread_id="thr_b",
            sender="bob@utmist.ca",
            outer_message_id="<bob@utmist.ca>",
            subject="Fwd: Bob Notes",
        )
    )

    poller_key = _issue_key(storage, "email-poller", ["emails:write"])
    member_key = _issue_key(storage, "discord-bot", ["emails:read", "act-as-user"])
    bare_read_key = _issue_key(storage, "bare-reader", ["emails:read"])
    admin_key = _issue_key(storage, "ops-admin", ["emails:admin"])

    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_gmail_client] = lambda: gmail
    app.dependency_overrides[get_directory] = lambda: directory
    app.dependency_overrides[get_email_service] = lambda: svc

    caplog.set_level(logging.INFO, logger="documentation_system.audit")
    capsys.readouterr()
    with TestClient(app) as client:
        # Guard lifecycle
        run_id = str(uuid4())
        assert (
            client.post(
                f"/email-submissions/poll-runs/{run_id}",
                headers={"X-API-Key": poller_key},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/email-submissions/poll-runs/{uuid4()}",
                headers={"X-API-Key": poller_key},
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/email-submissions/poll-runs/{run_id}",
                headers={"X-API-Key": poller_key},
            ).status_code
            == 200
        )

        # Poll intake
        poll_resp = client.post("/email-submissions/poll", headers={"X-API-Key": poller_key})
        assert poll_resp.status_code == 200
        assert poll_resp.json()["accepted"] == 2

        # Bare emails:read without X-On-Behalf-Of is rejected closed (403)
        assert (
            client.get("/email-submissions", headers={"X-API-Key": bare_read_key}).status_code
            == 403
        )
        # Admin without literal act-as-user cannot pass X-On-Behalf-Of
        assert (
            client.get(
                "/email-submissions",
                headers=AUTH | {"X-On-Behalf-Of": str(ALICE_ID)},
            ).status_code
            == 403
        )

        # Alice sees ONLY her own submission; Bob's UUID returns 404 (not 403)
        alice_list = client.get(
            "/email-submissions",
            headers={"X-API-Key": member_key, "X-On-Behalf-Of": str(ALICE_ID)},
        )
        assert alice_list.status_code == 200
        alice_items = alice_list.json()
        assert len(alice_items) == 1
        alice_sub_id = alice_items[0]["submission_id"]
        assert "pending_payload" not in alice_items[0]
        assert "verified_sender_email" not in alice_items[0]

        bob_items = client.get(
            "/email-submissions",
            headers={"X-API-Key": member_key, "X-On-Behalf-Of": str(BOB_ID)},
        ).json()
        bob_sub_id = bob_items[0]["submission_id"]

        assert (
            client.get(
                f"/email-submissions/{bob_sub_id}",
                headers={"X-API-Key": member_key, "X-On-Behalf-Of": str(ALICE_ID)},
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/email-submissions/{alice_sub_id}",
                headers={"X-API-Key": member_key, "X-On-Behalf-Of": str(ALICE_ID)},
            ).status_code
            == 200
        )

        # Operator emails:admin sees all submissions (still content-free) and can mark failed
        all_items = client.get("/email-submissions", headers={"X-API-Key": admin_key}).json()
        assert len(all_items) == 2

        fail_resp = client.post(
            f"/email-submissions/{alice_sub_id}/fail",
            headers={"X-API-Key": admin_key},
            json={"error_code": "doc_writer_denied"},
        )
        assert fail_resp.status_code == 200
        assert fail_resp.json()["status"] == "failed"
        assert fail_resp.json()["last_error"] == "doc_writer_denied"
        assert fail_resp.json()["failure_notice_status"] == "sent"

    audit_text = capsys.readouterr().out + "\n" + caplog.text
    assert "/email-submissions/poll" in audit_text
    assert "alice@utmist.ca" not in audit_text
    assert "Private Partnership Budget" not in audit_text
    assert "Room booked" not in audit_text


def test_http_directory_active_member_uses_post_search_without_emails_in_url():
    seen_requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append((request.method, str(request.url.path), body))
        assert request.method == "POST"
        assert request.url.path == "/people/search"
        assert body.get("active_only") is True
        email = body.get("email")
        if email in {"retired@utmist.ca", "outsider@external.example"}:
            return httpx.Response(
                200,
                json={"matches": [], "has_more": False, "needs_disambiguation": False},
            )
        if email == "alias@utoronto.ca":
            return httpx.Response(
                200,
                json={
                    "matches": [
                        {
                            "id": str(ALICE_ID),
                            "display_name": "Alice Chen",
                            "primary_email": "alice@utmist.ca",
                            "active": True,
                        }
                    ],
                    "has_more": False,
                    "needs_disambiguation": False,
                },
            )
        if email == "ambiguous@utmist.ca":
            return httpx.Response(
                200,
                json={
                    "matches": [
                        {
                            "id": str(ALICE_ID),
                            "display_name": "Alice Chen",
                            "primary_email": "alice@utmist.ca",
                            "active": True,
                        },
                        {
                            "id": str(BOB_ID),
                            "display_name": "Bob Li",
                            "primary_email": "bob@utmist.ca",
                            "active": True,
                        },
                    ],
                    "has_more": False,
                    "needs_disambiguation": True,
                },
            )
        if email == "outage@utmist.ca":
            return httpx.Response(503, json={"detail": "down"})
        return httpx.Response(404)

    client = HttpDirectoryClient(
        "http://directory.local",
        "key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert client.get_active_member_by_verified_email("retired@utmist.ca") is None
    assert client.get_active_member_by_verified_email("outsider@external.example") is None
    member = client.get_active_member_by_verified_email("alias@utoronto.ca")
    assert member is not None and member.person_id == ALICE_ID
    with pytest.raises(DirectoryUnavailable):
        client.get_active_member_by_verified_email("ambiguous@utmist.ca")
    with pytest.raises(DirectoryUnavailable):
        client.get_active_member_by_verified_email("outage@utmist.ca")
    # Confirm no email address ever appeared in a URL path.
    assert all(path == "/people/search" for _, path, _ in seen_requests)


def test_http_gmail_client_normalizes_errors_without_leaking_upstream_text():
    seen_receipt_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages/list"):
            return httpx.Response(
                503,
                json={"detail": {"code": "gmail_not_configured", "uncertain": False}},
            )
        if request.url.path.endswith("/reply"):
            return httpx.Response(502, text="raw upstream body with private address")
        if request.url.path.endswith("/receipt-check"):
            seen_receipt_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                502,
                json={"detail": {"code": "receipt_check_inconclusive", "uncertain": True}},
            )
        return httpx.Response(404)

    gclient = HttpGmailClient(
        "http://connectors.local",
        "key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(GmailError) as exc1:
        gclient.list_messages(after_epoch_s=0, page_token=None, page_size=10)
    assert exc1.value.code == "gmail_not_configured" and exc1.value.uncertain is False

    with pytest.raises(GmailError) as exc2:
        gclient.send_reply(
            thread_id="thr_1",
            to_email="alice@utmist.ca",
            subject="Re: Hi",
            body_text="Receipt",
            in_reply_to=None,
            receipt_id=uuid4(),
        )
    assert exc2.value.uncertain is True
    assert "private address" not in str(exc2.value)

    rid = uuid4()
    with pytest.raises(GmailError) as exc3:
        gclient.check_receipt(thread_id="thr_1", receipt_id=rid, sent_after_epoch_s=1700000000)
    assert exc3.value.code == "receipt_check_inconclusive" and exc3.value.uncertain is True
    assert seen_receipt_payloads == [
        {
            "thread_id": "thr_1",
            "receipt_id": str(rid),
            "sent_after_epoch_s": 1700000000,
        }
    ]


def test_422_validation_errors_strip_submitted_input():
    storage = InMemoryStorageAdapter(build_seed_sources())
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    with TestClient(app) as client:
        resp = client.post(
            f"/email-submissions/{uuid4()}/fail",
            headers=AUTH,
            json={"error_code": "SECRET_MARKER_" + ("x" * 150)},
        )
        assert resp.status_code == 422
        assert all("input" not in err for err in resp.json()["detail"])
        assert "SECRET_MARKER_" not in resp.text


def test_email_poll_runner_checks_scopes_acquires_guard_and_pings_monitor():
    events: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            events.append("poll")
            return httpx.Response(
                200,
                headers={"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")},
                json={
                    "listed": 2,
                    "accepted": 1,
                    "duplicates": 0,
                    "rejected_oversize": 0,
                    "ignored_non_inbox": 0,
                    "ignored_loop": 1,
                    "rejected_unauthenticated": 0,
                    "ignored_unknown_sender": 0,
                    "directory_deferred": 0,
                    "inspect_failed": 0,
                    "receipts_attempted": 1,
                    "receipts_sent": 1,
                    "receipts_suppressed": 0,
                    "receipts_failed": 0,
                    "expired_cleaned": 0,
                    "complete": True,
                },
            )
        return httpx.Response(404)

    def monitor_handler(request: httpx.Request) -> httpx.Response:
        events.append(f"monitor:{request.url.path}")
        return httpx.Response(200, text="OK")

    code, summary = run_poll(
        ["--require-monitor"],
        env={
            "DOCS_BASE_URL": "http://docs.local",
            "DOCS_API_KEY": "doc_test_secret",
            "EMAIL_POLL_MONITOR_URL": "https://hc-ping.com/11111111-1111-1111-1111-111111111111",
        },
        http_client=httpx.Client(transport=httpx.MockTransport(api_handler)),
        monitor_client=httpx.Client(transport=httpx.MockTransport(monitor_handler)),
    )
    assert code == 0
    assert summary["outcome"] == "completed"
    assert summary["accepted"] == 1
    assert summary["guard_released"] is True
    assert events == [
        "POST:guard",
        "monitor:/11111111-1111-1111-1111-111111111111/start",
        "poll",
        "DELETE:guard",
        "monitor:/11111111-1111-1111-1111-111111111111",
    ]
    assert "doc_test_secret" not in json.dumps(summary)
    assert "hc-ping.com" not in json.dumps(summary)


def test_email_poll_runner_releases_guard_on_completed_failures_and_resumes_pagination():
    base_env = {
        "DOCS_BASE_URL": "http://docs.local",
        "DOCS_API_KEY": "doc_test_secret",
        "EMAIL_POLL_MONITOR_URL": "https://hc-ping.com/11111111-1111-1111-1111-111111111111",
    }

    def empty_batch(**overrides):
        return {
            "listed": 0,
            "accepted": 0,
            "duplicates": 0,
            "rejected_oversize": 0,
            "ignored_non_inbox": 0,
            "ignored_loop": 0,
            "rejected_unauthenticated": 0,
            "ignored_unknown_sender": 0,
            "directory_deferred": 0,
            "inspect_failed": 0,
            "receipts_attempted": 0,
            "receipts_sent": 0,
            "receipts_suppressed": 0,
            "receipts_failed": 0,
            "expired_cleaned": 0,
            "complete": True,
            "next_page_token": None,
        } | overrides

    # 1. Completed HTTP 502 releases guard so the next run is not locked out.
    events_502: list[str] = []

    # 1. Completed API 502 error (attested with X-Misty-Email-Poll-Completed) releases the guard.
    events_502: list[str] = []

    def handler_502(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_502.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            rid = request.url.params.get("run_id", "")
            return httpx.Response(
                502,
                json={"detail": {"code": "gmail_503", "uncertain": True}},
                headers={"X-Misty-Email-Poll-Completed": rid},
            )
        return httpx.Response(404)

    mon_502: list[str] = []
    code, summary = run_poll(
        ["--require-monitor"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_502)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: (mon_502.append(r.url.path), httpx.Response(200, text="OK"))[1]
            )
        ),
    )
    assert code == 2
    assert summary["guard_released"] is True
    assert events_502 == ["POST:guard", "DELETE:guard"]
    assert mon_502[-1].endswith("/fail")

    # 1b. Generic proxy JSON 502 (even with "detail", lacking completion header) retains the guard.
    events_proxy_502: list[str] = []

    def handler_proxy_502(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_proxy_502.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(502, json={"detail": "Bad Gateway"})
        return httpx.Response(404)

    code, summary = run_poll(
        [],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_proxy_502)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert summary["guard_released"] is False
    assert events_proxy_502 == ["POST:guard"]

    # 2. Max-batches exhaustion also releases the guard.
    events_max: list[str] = []

    def handler_max(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_max.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(
                200,
                headers={"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")},
                json=empty_batch(listed=25, complete=False, has_more=True, next_page_token="page2"),
            )
        return httpx.Response(404)

    code, summary = run_poll(
        ["--max-batches", "1"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_max)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert summary["guard_released"] is True
    assert events_max == ["POST:guard", "DELETE:guard"]

    # 3. Uncertain transport timeout retains the guard (API may still be executing).
    events_to: list[str] = []

    def handler_to(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_to.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(404)

    code, summary = run_poll(
        [],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_to)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert summary["guard_released"] is False
    assert events_to == ["POST:guard"]

    # 4. Guard release failure after a drained run pings /fail and exits nonzero.
    mon_rel: list[str] = []

    def handler_rel_fail(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            if request.method == "POST":
                return httpx.Response(200, json={"run_id": str(uuid4())})
            return httpx.Response(500)
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(
                200,
                headers={"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")},
                json=empty_batch(listed=1, accepted=1, complete=True),
            )
        return httpx.Response(404)

    code, summary = run_poll(
        ["--require-monitor"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_rel_fail)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: (mon_rel.append(r.url.path), httpx.Response(200, text="OK"))[1]
            )
        ),
    )
    assert code == 2
    assert summary["guard_released"] is False
    assert "release" in summary["error"]
    assert mon_rel[-1].endswith("/fail")

    # 5. Runner lets API own cursor across batches until drained.
    poll_calls = 0

    def handler_paged(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            assert "page_token" not in request.url.params
            hdrs = {"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")}
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(
                    200,
                    headers=hdrs,
                    json=empty_batch(
                        listed=125, complete=False, has_more=True, next_page_token="125"
                    ),
                )
            return httpx.Response(
                200,
                headers=hdrs,
                json=empty_batch(
                    listed=1, accepted=1, complete=True, has_more=False, next_page_token=None
                ),
            )
        return httpx.Response(404)

    code, summary = run_poll(
        [],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_paged)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 0
    assert summary["batches"] == 2 and summary["accepted"] == 1 and summary["drained"] is True
    assert poll_calls == 2

    # 6. Proxy 504 timeout retains the guard (API may still be executing).
    events_504: list[str] = []

    def handler_504(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_504.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(504, text="<html>Gateway Timeout</html>")
        return httpx.Response(404)

    code, summary = run_poll(
        [],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_504)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert summary["guard_released"] is False
    assert events_504 == ["POST:guard"]

    # 7. Progressing partial page repeating the same page_token drains cleanly (e.g. 20 msgs, batch 3).
    remaining = 20

    def handler_partial(request: httpx.Request) -> httpx.Response:
        nonlocal remaining
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            hdrs = {"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")}
            take = min(3, remaining)
            remaining -= take
            if remaining > 0:
                return httpx.Response(
                    200,
                    headers=hdrs,
                    json=empty_batch(
                        listed=20,
                        accepted=take,
                        complete=False,
                        has_more=True,
                        next_page_token="page2",
                    ),
                )
            return httpx.Response(
                200,
                headers=hdrs,
                json=empty_batch(
                    listed=20,
                    accepted=take,
                    complete=True,
                    has_more=False,
                    next_page_token=None,
                ),
            )
        return httpx.Response(404)

    code, summary = run_poll(
        ["--batch-size", "3"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_partial)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 0
    assert summary["accepted"] == 20
    assert summary["drained"] is True

    # 8. Repeating the same page_token with zero progress fails as stalled.
    def handler_stalled(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(
                200,
                headers={"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")},
                json=empty_batch(listed=5, complete=False, has_more=True, next_page_token="page2"),
            )
        return httpx.Response(404)

    code, summary = run_poll(
        ["--batch-size", "3"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_stalled)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert "stalled" in summary["error"]
    assert summary["guard_released"] is True

    # 9. A 200 {} without matching completion header must retain the guard and ping /fail.
    events_no_hdr: list[str] = []
    mon_no_hdr: list[str] = []

    def handler_200_no_hdr(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_no_hdr.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    code, summary = run_poll(
        ["--require-monitor"],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_200_no_hdr)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: (mon_no_hdr.append(r.url.path), httpx.Response(200, text="OK"))[1]
            )
        ),
    )
    assert code == 2
    assert summary["drained"] is False
    assert summary["guard_released"] is False
    assert events_no_hdr == ["POST:guard"]
    assert mon_no_hdr[-1].endswith("/fail")

    # 10. Malformed 200 response with matching completion header fails the run but releases the guard.
    events_bad_200: list[str] = []

    def handler_bad_200(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.url.path.startswith("/email-submissions/poll-runs/"):
            events_bad_200.append(f"{request.method}:guard")
            return httpx.Response(200, json={"run_id": str(uuid4())})
        if request.url.path == "/email-submissions/poll":
            return httpx.Response(
                200,
                headers={"X-Misty-Email-Poll-Completed": request.url.params.get("run_id", "")},
                text="not-json",
            )
        return httpx.Response(404)

    code, summary = run_poll(
        [],
        env=base_env,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_bad_200)),
        monitor_client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text="OK"))
        ),
    )
    assert code == 2
    assert summary["guard_released"] is True
    assert events_bad_200 == ["POST:guard", "DELETE:guard"]


def test_run_poll_recovers_deferred_first_message_across_two_scheduled_runs():
    """End-to-end run_poll regression: 51 forwards, msg #1 deferred in run 1, recovered in run 2."""
    storage = InMemoryStorageAdapter()
    gmail = FakeGmailClient()
    directory = FakeDirectory()
    clock = Clock()
    for idx in range(51):
        gmail.add(
            make_candidate(
                f"msg_{idx}",
                thread_id=f"thr_{idx}",
                sender="alice@utmist.ca",
                outer_message_id=f"<m-{idx}@utmist.ca>",
                received_at=clock() - timedelta(minutes=60 - idx),
            )
        )
    # Fail directory ONLY on the very first lookup (msg_0) during run 1.
    orig_lookup = directory.get_active_member_by_verified_email
    fail_once = {"remaining": 1}

    def flaky_lookup(email: str):
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise DirectoryUnavailable("transient outage on first message")
        return orig_lookup(email)

    directory.get_active_member_by_verified_email = flaky_lookup  # type: ignore[method-assign]

    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_gmail_client] = lambda: gmail
    app.dependency_overrides[get_directory] = lambda: directory
    app.dependency_overrides[get_email_service] = lambda: EmailSubmissions(
        storage,
        gmail,
        directory,
        Settings(email_mailbox_identity=MAILBOX),
        now=clock,
    )

    env = {"DOCS_BASE_URL": "http://testserver", "DOCS_API_KEY": "dev-api-key-change-me"}
    with TestClient(app) as client:
        # Run 1: hits max-batches=1 after deferring msg_0 and accepting 24 messages (saving cursor).
        code1, sum1 = run_poll(
            ["--batch-size", "25", "--max-pages", "1", "--max-batches", "1"],
            env=env,
            http_client=client,
        )
        assert code1 == 2
        assert sum1["directory_deferred"] == 1
        assert sum1["accepted"] == 24
        assert not storage.is_email_message_processed(MAILBOX, "msg_0")

        # Run 2: drains remaining pages, restarts from page 1, recovers msg_0, and drains cleanly.
        code2, sum2 = run_poll(
            ["--batch-size", "25", "--max-pages", "1"],
            env=env,
            http_client=client,
        )
        assert code2 == 0
        assert sum2["drained"] is True
        assert sum2["accepted"] == 27
        assert storage.is_email_message_processed(MAILBOX, "msg_0")
        assert len(storage.list_email_submissions()) == 51


def test_run_poll_persistent_inspection_failures_do_not_starve_healthy_messages():
    """With batch_size=3, 3 persistent inspect failures must not starve healthy messages behind them."""
    storage = InMemoryStorageAdapter()
    gmail = FakeGmailClient()
    directory = FakeDirectory()
    clock = Clock()
    for idx in range(5):
        mid = f"msg_p_{idx}"
        gmail.add(
            make_candidate(
                mid,
                thread_id=f"thr_p_{idx}",
                sender="alice@utmist.ca",
                outer_message_id=f"<pp-{idx}@utmist.ca>",
                received_at=clock() - timedelta(minutes=10 - idx),
            )
        )
    gmail.fail_inspect.update({"msg_p_0", "msg_p_1", "msg_p_2"})

    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_gmail_client] = lambda: gmail
    app.dependency_overrides[get_directory] = lambda: directory
    app.dependency_overrides[get_email_service] = lambda: EmailSubmissions(
        storage,
        gmail,
        directory,
        Settings(email_mailbox_identity=MAILBOX),
        now=clock,
    )

    env = {"DOCS_BASE_URL": "http://testserver", "DOCS_API_KEY": "dev-api-key-change-me"}
    with TestClient(app) as client:
        code, summary = run_poll(
            ["--batch-size", "3", "--max-pages", "1"],
            env=env,
            http_client=client,
        )
    assert code == 2
    assert summary["inspect_failed"] == 3
    assert summary["accepted"] == 2
    assert storage.is_email_message_processed(MAILBOX, "msg_p_3")
    assert storage.is_email_message_processed(MAILBOX, "msg_p_4")
    assert not storage.is_email_message_processed(MAILBOX, "msg_p_0")


@pytest.mark.parametrize(
    ("header_mode", "expect_released"),
    [
        ("matching", True),
        ("missing", False),
        ("mismatched", False),
    ],
)
def test_run_poll_invalid_200_body_releases_guard_only_when_completion_attested(
    header_mode: str, expect_released: bool
):
    """A rolling-version 200 with invalid body releases the guard only if run_id completion was attested."""
    guard_events: list[str] = []
    monitor_events: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api-keys/self":
            return httpx.Response(200, json={"name": "poller", "scopes": ["emails:write"]})
        if request.method == "POST" and "/poll-runs/" in request.url.path:
            guard_events.append("acquire")
            return httpx.Response(200, json={"run_id": request.url.path.rsplit("/", 1)[-1]})
        if request.method == "DELETE" and "/poll-runs/" in request.url.path:
            guard_events.append("release")
            return httpx.Response(200, json={"run_id": request.url.path.rsplit("/", 1)[-1]})
        if request.method == "POST" and request.url.path.endswith("/poll"):
            run_id = request.url.params.get("run_id", "")
            headers: dict[str, str] = {}
            if header_mode == "matching":
                headers["X-Misty-Email-Poll-Completed"] = run_id
            elif header_mode == "mismatched":
                headers["X-Misty-Email-Poll-Completed"] = str(uuid4())
            # Simulate a rolling-version API adding an extra counter field rejected by StrictModel.
            return httpx.Response(
                200,
                headers=headers,
                json={"listed": 1, "complete": True, "has_more": False, "unexpected_counter": 1},
            )
        return httpx.Response(404)

    def monitor_handler(request: httpx.Request) -> httpx.Response:
        monitor_events.append(request.url.path)
        return httpx.Response(200)

    env = {
        "DOCS_BASE_URL": "http://docs.local",
        "DOCS_API_KEY": "doc_test_key",
        "EMAIL_POLL_MONITOR_URL": "https://hc-ping.com/11111111-1111-1111-1111-111111111111",
    }
    with (
        httpx.Client(transport=httpx.MockTransport(api_handler)) as api_client,
        httpx.Client(transport=httpx.MockTransport(monitor_handler)) as mon_client,
    ):
        code, summary = run_poll(
            ["--require-monitor"],
            env=env,
            http_client=api_client,
            monitor_client=mon_client,
        )

    assert code == 2
    assert summary["error"] is not None
    assert any(u.endswith("/fail") for u in monitor_events)
    if expect_released:
        assert guard_events == ["acquire", "release"]
    else:
        assert guard_events == ["acquire"]
