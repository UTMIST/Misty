from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from platform_auth import key_store_from_config

from contracts.email_docs import CreateEmailDoc, EmailDocWriteError
from src.api.app import create_app
from src.api.deps import get_email_doc_writer, get_key_store
from src.api.hashing import generate_key
from src.sources.email_docs_google import FOLDER, SUBMISSION_TAG, GoogleEmailDocWriter
from src.sources.google import GOOGLE_DOC

ADMIN = {"id": "owner", "type": "user", "emailAddress": "infra@utmist.ca", "role": "owner"}
AUTH = {"X-API-Key": "dev-api-key-change-me"}


class Request:
    def __init__(self, value):
        self.value = value

    def execute(self, **kwargs):
        return self.value() if callable(self.value) else self.value


class Drive:
    def __init__(self):
        self.created = []
        self.perms = {"email-root": [ADMIN], "doc": [ADMIN]}
        self.canonical_emails = {}
        self.drop_creates = False
        self.inject_on_readback = None
        self.deleted = []
        self.revoked = []
        self.list_perm_kwargs = []
        self.pages = None
        self.trashed = False
        self.exported = 0
        self.tag = "sub-1"
        self.seq = 0

    def files(self):
        return Files(self)

    def permissions(self):
        return Permissions(self)


class Files:
    def __init__(self, drive):
        self.d = drive

    def get(self, *, fileId, **kwargs):
        if fileId == "missing":
            import httplib2
            from googleapiclient.errors import HttpError

            def _raise_404():
                raise HttpError(httplib2.Response({"status": "404"}), b"not found")

            return Request(_raise_404)
        return Request(
            {
                "id": fileId,
                "name": "[Forwarded Email] Sponsor Update",
                "mimeType": GOOGLE_DOC if fileId != "email-root" else FOLDER,
                "appProperties": {SUBMISSION_TAG: self.d.tag} if self.d.tag else {},
                "trashed": self.d.trashed if fileId != "email-root" else False,
            }
        )

    def list(self, **kwargs):
        if self.d.pages:
            return Request(self.d.pages[kwargs.get("pageToken")])
        return Request({"files": []})

    def create(self, **kwargs):
        self.d.created.append(kwargs)
        return Request({"id": "doc"})

    def export(self, **kwargs):
        assert kwargs["mimeType"] == "text/plain"
        self.d.exported += 1
        return Request(b"Archived forwarded email body")

    def delete(self, *, fileId, **kwargs):
        self.d.deleted.append(fileId)
        return Request({})


class Permissions:
    def __init__(self, drive):
        self.d = drive

    def list(self, *, fileId, **kwargs):
        self.d.list_perm_kwargs.append((fileId, kwargs))
        include_published = kwargs.get("includePermissionsForView") == "published"
        visible = [
            p for p in self.d.perms[fileId] if include_published or p.get("view") != "published"
        ]
        return Request({"permissions": visible})

    def create(self, *, fileId, body, sendNotificationEmail=True, **kwargs):
        assert sendNotificationEmail is False
        if not self.d.drop_creates:
            stored = dict(body)
            raw_email = (stored.get("emailAddress") or "").lower()
            canonical = self.d.canonical_emails.get(raw_email, raw_email)
            if raw_email in self.d.canonical_emails:
                stored["emailAddress"] = canonical
            # Match real Google Drive: creating a permission for a principal already
            # present on the file returns the existing permission ID idempotently.
            for existing in self.d.perms[fileId]:
                if (
                    existing.get("type") == stored.get("type")
                    and (existing.get("emailAddress") or "").lower() == canonical
                    and existing.get("role") == stored.get("role")
                ):
                    return Request({"id": existing["id"]})
            self.d.seq += 1
            pid = f"perm-{self.d.seq}"
            self.d.perms[fileId].append(stored | {"id": pid})
            if self.d.inject_on_readback is not None:
                self.d.perms[fileId].append(dict(self.d.inject_on_readback))
                self.d.inject_on_readback = None
            return Request({"id": pid})
        self.d.seq += 1
        return Request({"id": f"perm-{self.d.seq}"})

    def delete(self, *, fileId, permissionId, **kwargs):
        self.d.revoked.append(permissionId)
        self.d.perms[fileId] = [p for p in self.d.perms[fileId] if p["id"] != permissionId]
        return Request({})


def make_writer(drive, *, admins=()):
    return GoogleEmailDocWriter(
        root_folder_id="email-root",
        admin_emails=["infra@utmist.ca", *admins],
        drive=drive,
    )


def make_body():
    return CreateEmailDoc(
        submission_id=uuid4(),
        attempt_id=uuid4(),
        title="[Forwarded Email · 2026-11-26] Sponsor Commitment",
        html="<html><body><h1>Sponsor Commitment</h1><p>Confirmed $5,000.</p></body></html>",
    )


def test_create_share_revoke_fetch_status_and_delete_lifecycle():
    drive = Drive()
    w = make_writer(drive)
    req = make_body()
    created = w.create(req)
    assert created.document_id == "doc"
    assert created.url == "https://docs.google.com/document/d/doc/edit"
    assert len(drive.created) == 1
    doc_req = drive.created[0]
    assert doc_req["body"]["mimeType"] == GOOGLE_DOC
    assert doc_req["body"]["parents"] == ["email-root"]
    assert doc_req["body"]["appProperties"] == {
        "misty_email_submission_id": str(req.submission_id),
        "misty_attempt_id": str(req.attempt_id),
    }

    # Initial private share: only submitter user reader + admin owner.
    perms = w.share("doc", "alice@utmist.ca", [])
    assert {(p.principal_type, p.principal, p.role) for p in perms} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "alice@utmist.ca", "reader"),
    }

    # Explicit team sharing adds synced group reader without duplicating submitter.
    perms = w.share("doc", "alice@utmist.ca", ["sponsorship@utmist.ca", "events@utmist.ca"])
    assert {(p.principal_type, p.principal, p.role) for p in perms} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "alice@utmist.ca", "reader"),
        ("group", "sponsorship@utmist.ca", "reader"),
        ("group", "events@utmist.ca", "reader"),
    }

    # Revoking one team removes only that group; revoking departed submitter removes user share.
    perms = w.share("doc", None, ["sponsorship@utmist.ca"])
    assert {(p.principal_type, p.principal, p.role) for p in perms} == {
        ("user", "infra@utmist.ca", "owner"),
        ("group", "sponsorship@utmist.ca", "reader"),
    }

    fetched = w.fetch("doc")
    assert fetched.title == "[Forwarded Email] Sponsor Update"
    assert fetched.content == "Archived forwarded email body"
    assert len(fetched.permissions) == 2

    assert w.status("doc") == "exists"
    drive.trashed = True
    assert w.status("doc") == "trashed"
    with pytest.raises(EmailDocWriteError, match="google_404"):
        w.fetch("doc")
    assert w.status("missing") == "inaccessible"

    drive.trashed = False
    w.delete("doc")
    assert drive.deleted == ["doc"]


def test_unsafe_folder_inheritance_rejected_before_uploading_email_body():
    drive = Drive()
    drive.perms["email-root"] = [
        ADMIN,
        {
            "id": "public-link",
            "type": "anyone",
            "role": "reader",
            "permissionDetails": [{"inherited": True, "inheritedFrom": "shared-parent"}],
        },
    ]
    with pytest.raises(EmailDocWriteError, match="unsafe_destination"):
        make_writer(drive).create(make_body())
    assert drive.created == []


def test_unexpected_public_or_writer_acl_is_quarantined_and_revoked():
    drive = Drive()
    drive.perms["doc"].append(
        {"id": "domain-wide", "type": "domain", "domain": "utmist.ca", "role": "reader"}
    )
    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        make_writer(drive).share("doc", "alice@utmist.ca", [])
    assert "domain-wide" in drive.revoked

    drive2 = Drive()
    drive2.perms["doc"].append(
        {"id": "rogue-editor", "type": "user", "emailAddress": "bob@utmist.ca", "role": "writer"}
    )
    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        make_writer(drive2).share("doc", "alice@utmist.ca", [])
    assert "rogue-editor" in drive2.revoked


def test_non_email_doc_cannot_be_shared_fetched_or_deleted():
    drive = Drive()
    drive.tag = None
    w = make_writer(drive)
    for call in (
        lambda: w.share("doc", "alice@utmist.ca", []),
        lambda: w.fetch("doc"),
        lambda: w.delete("doc"),
    ):
        with pytest.raises(EmailDocWriteError, match="not_email_doc"):
            call()


def test_search_paginates_all_pages_including_trashed_attempts():
    drive = Drive()
    attempt = str(uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    drive.pages = {
        None: {
            "files": [
                {
                    "id": "first-trashed",
                    "createdTime": now_iso,
                    "trashed": True,
                    "appProperties": {"misty_attempt_id": attempt},
                }
            ],
            "nextPageToken": "p2",
        },
        "p2": {
            "files": [
                {
                    "id": "second-live",
                    "createdTime": now_iso,
                    "trashed": False,
                    "appProperties": {"misty_attempt_id": attempt},
                }
            ]
        },
    }
    found = make_writer(drive).search(uuid4())
    assert [(item.document_id, item.trashed) for item in found] == [
        ("first-trashed", True),
        ("second-live", False),
    ]


def test_routes_enforce_dedicated_scopes_and_hide_inputs_on_422():
    drive = Drive()
    app = create_app()
    app.dependency_overrides[get_email_doc_writer] = lambda: make_writer(drive)

    raw_fetch_only, prefix_f, hash_f = generate_key()
    raw_meeting_only, prefix_m, hash_m = generate_key()
    raw_email_write, prefix_w, hash_w = generate_key()
    store = key_store_from_config(
        json.dumps(
            [
                {
                    "name": "email-reader",
                    "prefix": prefix_f,
                    "key_hash": hash_f,
                    "scopes": ["email-doc-fetch"],
                },
                {
                    "name": "meeting-writer",
                    "prefix": prefix_m,
                    "key_hash": hash_m,
                    "scopes": ["meeting-write", "meeting-fetch"],
                },
                {
                    "name": "email-writer",
                    "prefix": prefix_w,
                    "key_hash": hash_w,
                    "scopes": ["email-doc-write", "email-doc-fetch"],
                },
            ]
        )
    )
    app.dependency_overrides[get_key_store] = lambda: store

    req = make_body().model_dump(mode="json")
    with TestClient(app) as client:
        assert client.post("/google/email-docs", json=req).status_code == 401
        assert (
            client.post(
                "/google/email-docs",
                json=req,
                headers={"X-API-Key": raw_meeting_only},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/google/email-docs",
                json=req,
                headers={"X-API-Key": raw_fetch_only},
            ).status_code
            == 403
        )

        # Extra field and overlong sensitive fields rejected with 422 without echoing input.
        secret_html = "<html><body>SUPER_SECRET_EMAIL_CONTENT_991</body></html>"
        secret_title = "PRIVATE_EMAIL_TITLE_991_" + ("t" * 260)
        bad = req | {"title": secret_title, "html": secret_html, "unexpected": "field"}
        resp_422 = client.post(
            "/google/email-docs",
            json=bad,
            headers={"X-API-Key": raw_email_write},
        )
        assert resp_422.status_code == 422
        assert all("input" not in err for err in resp_422.json()["detail"])
        assert "SUPER_SECRET_EMAIL_CONTENT_991" not in resp_422.text
        assert "PRIVATE_EMAIL_TITLE_991_" not in resp_422.text
        assert drive.created == []

        overlong_email = "private-submitter-" + ("a" * 330) + "@utoronto.ca"
        bad_share = client.put(
            "/google/email-docs/doc/sharing",
            json={"submitter_email": overlong_email, "reader_groups": []},
            headers={"X-API-Key": raw_email_write},
        )
        assert bad_share.status_code == 422
        assert all("input" not in err for err in bad_share.json()["detail"])
        assert "private-submitter-" not in bad_share.text

        resp_ok = client.post(
            "/google/email-docs",
            json=req,
            headers={"X-API-Key": raw_email_write},
        )
        assert resp_ok.status_code == 200
        assert resp_ok.json()["document_id"] == "doc"

        resp_fetch = client.post(
            "/google/email-docs/doc/fetch",
            headers={"X-API-Key": raw_fetch_only},
        )
        assert resp_fetch.status_code == 200
        assert resp_fetch.json()["content"] == "Archived forwarded email body"


@pytest.mark.parametrize("status,uncertain", [(403, False), (400, False), (503, True), (429, True)])
def test_execute_disables_retries_and_normalizes_uncertainty(status, uncertain):
    import httplib2
    from googleapiclient.errors import HttpError
    from src.sources.email_docs_google import _execute

    class FailingRequest:
        def execute(self, **kwargs):
            assert kwargs == {"num_retries": 0}
            raise HttpError(httplib2.Response({"status": str(status)}), b"sensitive upstream body")

    with pytest.raises(EmailDocWriteError) as exc:
        _execute(FailingRequest())
    assert exc.value.uncertain is uncertain
    assert "sensitive upstream body" not in str(exc.value)


def test_share_recognizes_drive_canonicalized_alias_and_still_rejects_unrelated_grants():
    drive = Drive()
    drive.canonical_emails = {
        "alice.alias@mail.utoronto.ca": "alice@utmist.ca",
        "sponsors-alias@utmist.ca": "sponsorship@utmist.ca",
    }
    w = make_writer(drive)

    perms = w.share("doc", "alice.alias@mail.utoronto.ca", ["sponsors-alias@utmist.ca"])
    assert {(p.principal_type, p.principal, p.role) for p in perms} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "alice@utmist.ca", "reader"),
        ("group", "sponsorship@utmist.ca", "reader"),
    }
    assert drive.revoked == []

    # Subsequent audience update with canonicalized alias still succeeds cleanly.
    perms_after = w.share("doc", "alice.alias@mail.utoronto.ca", [])
    assert {(p.principal_type, p.principal, p.role) for p in perms_after} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "alice@utmist.ca", "reader"),
    }

    # Unrelated non-admin grant appearing on readback is still rejected and revoked.
    drive2 = Drive()
    drive2.canonical_emails = {"alice.alias@mail.utoronto.ca": "alice@utmist.ca"}
    drive2.inject_on_readback = {
        "id": "perm-rogue",
        "type": "user",
        "emailAddress": "bob@utmist.ca",
        "role": "reader",
    }
    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        make_writer(drive2).share("doc", "alice.alias@mail.utoronto.ca", [])
    assert "perm-rogue" in drive2.revoked


def test_allowlisted_recipients_without_existing_access_receive_grants_and_are_verified():
    drive = Drive()
    w = GoogleEmailDocWriter(
        root_folder_id="email-root",
        admin_emails=["infra@utmist.ca", "president@utmist.ca", "exec@utmist.ca"],
        drive=drive,
    )
    perms = w.share("doc", "president@utmist.ca", ["exec@utmist.ca"])
    assert {(p.principal_type, p.principal, p.role) for p in perms} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "president@utmist.ca", "reader"),
        ("group", "exec@utmist.ca", "reader"),
    }

    # Unsharing the allowlisted group revokes its direct reader grant while keeping owner + submitter.
    perms_private = w.share("doc", "president@utmist.ca", [])
    assert {(p.principal_type, p.principal, p.role) for p in perms_private} == {
        ("user", "infra@utmist.ca", "owner"),
        ("user", "president@utmist.ca", "reader"),
    }

    # If Drive fails to materialize grants for allowlisted recipients, share fails closed.
    drive_dropped = Drive()
    drive_dropped.drop_creates = True
    w_dropped = GoogleEmailDocWriter(
        root_folder_id="email-root",
        admin_emails=["infra@utmist.ca", "president@utmist.ca", "exec@utmist.ca"],
        drive=drive_dropped,
    )
    with pytest.raises(EmailDocWriteError, match="sharing_incomplete"):
        w_dropped.share("doc", "president@utmist.ca", ["exec@utmist.ca"])


def test_published_view_permissions_are_requested_and_rejected_on_share_and_fetch():
    drive = Drive()
    # Only visible when includePermissionsForView="published" is passed!
    drive.perms["doc"].append(
        {
            "id": "pub-rendition",
            "type": "anyone",
            "role": "reader",
            "view": "published",
        }
    )
    w = make_writer(drive)

    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        w.fetch("doc")
    assert drive.exported == 0
    assert any(
        fid == "doc" and kw.get("includePermissionsForView") == "published"
        for fid, kw in drive.list_perm_kwargs
    )

    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        w.share("doc", "alice@utmist.ca", [])
    assert "pub-rendition" in drive.revoked


def test_owner_fetch_rejects_inherited_non_admin_permission_added_after_share():
    drive = Drive()
    drive.perms["doc"].append(
        {
            "id": "p_infra_editor",
            "type": "user",
            "role": "writer",
            "emailAddress": "ops@utmist.ca",
        }
    )
    w = make_writer(drive, admins=["ops@utmist.ca"])

    # Initial share & fetch succeed, annotating the allowlisted infrastructure editor.
    shared = w.share("doc", "alice@utmist.ca", [])
    infra = next(p for p in shared if p.principal == "ops@utmist.ca")
    assert infra.allowlisted_admin is True
    alice = next(p for p in shared if p.principal == "alice@utmist.ca")
    assert alice.allowlisted_admin is False
    assert alice.verified_principal == "alice@utmist.ca"

    fetched = w.fetch("doc")
    assert fetched.content == "Archived forwarded email body"
    assert any(p.principal == "ops@utmist.ca" and p.allowlisted_admin for p in fetched.permissions)

    # Post-share, the Doc gains an inherited non-admin group reader -> fetch MUST reject before export!
    drive.perms["doc"].append(
        {
            "id": "p_inh_group",
            "type": "group",
            "role": "reader",
            "emailAddress": "everyone-else@utmist.ca",
            "permissionDetails": [{"inherited": True, "inheritedFrom": "root"}],
        }
    )
    exports_before = drive.exported
    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        w.fetch("doc")
    assert drive.exported == exports_before


def test_failed_new_group_grant_still_revokes_departed_member_and_obsolete_group():
    drive = Drive()
    w = make_writer(drive)
    # Initial share with Alice + old-team@utmist.ca
    w.share("doc", "alice@utmist.ca", ["old-team@utmist.ca"])
    alice_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "alice@utmist.ca"
    )
    old_group_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "old-team@utmist.ca"
    )

    # Now Drive rejects creating new-bad-group@utmist.ca while Alice departed (submitter=None)
    # and old-team@utmist.ca was removed!
    orig_create = drive.permissions().create

    def failing_create(**kwargs):
        if kwargs.get("body", {}).get("emailAddress") == "new-bad-group@utmist.ca":
            import httplib2
            from googleapiclient.errors import HttpError

            def _raise_400():
                raise HttpError(httplib2.Response({"status": "400"}), b"bad group")

            return Request(_raise_400)
        return orig_create(**kwargs)

    perms_api = drive.permissions()
    perms_api.create = failing_create
    drive.permissions = lambda: perms_api

    with pytest.raises(EmailDocWriteError, match="google_400"):
        w.share("doc", None, ["new-bad-group@utmist.ca"])

    # Even though adding new-bad-group failed, BOTH departed Alice and obsolete old-team were revoked!
    assert alice_pid in drive.revoked
    assert old_group_pid in drive.revoked
    remaining_emails = {p.get("emailAddress") for p in drive.perms["doc"]}
    assert "alice@utmist.ca" not in remaining_emails
    assert "old-team@utmist.ca" not in remaining_emails


def test_allowlisted_direct_reader_must_be_absent_on_readback_after_revocation():
    drive = Drive()
    w = make_writer(drive, admins=["president@utmist.ca"])

    # Grant allowlisted president a direct reader share.
    w.share("doc", "president@utmist.ca", [])
    pres_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "president@utmist.ca"
    )

    # Simulate Drive ignoring the delete so president's direct reader grant still appears on readback!
    perms_api = drive.permissions()
    orig_delete = perms_api.delete

    def sticky_delete(**kwargs):
        if kwargs.get("permissionId") == pres_pid:
            drive.revoked.append(pres_pid)
            return Request({})  # Pretends to delete, leaves grant in drive.perms["doc"]!
        return orig_delete(**kwargs)

    perms_api.delete = sticky_delete
    drive.permissions = lambda: perms_api

    with pytest.raises(EmailDocWriteError, match="unexpected_acl"):
        w.share("doc", None, [])
    assert pres_pid in drive.revoked


def test_partial_delete_failure_still_attempts_remaining_obsolete_revocations():
    import httplib2
    from googleapiclient.errors import HttpError

    drive = Drive()
    w = make_writer(drive)
    w.share("doc", "alice@utmist.ca", ["old-team@utmist.ca"])
    alice_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "alice@utmist.ca"
    )
    group_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "old-team@utmist.ca"
    )

    perms_api = drive.permissions()
    orig_delete = perms_api.delete

    def flaky_delete(**kwargs):
        if kwargs.get("permissionId") == alice_pid:

            def _raise_503():
                raise HttpError(httplib2.Response({"status": "503"}), b"transient")

            return Request(_raise_503)
        return orig_delete(**kwargs)

    perms_api.delete = flaky_delete
    drive.permissions = lambda: perms_api

    with pytest.raises(EmailDocWriteError, match="google_503"):
        w.share("doc", None, [])

    # Even though deleting Alice hit 503, old-team@utmist.ca was still revoked!
    assert group_pid in drive.revoked
    remaining = {p.get("emailAddress") for p in drive.perms["doc"]}
    assert "old-team@utmist.ca" not in remaining
    assert "alice@utmist.ca" in remaining


@pytest.mark.parametrize(
    ("status", "body", "expected_code", "expected_uncertain"),
    [
        ("503", b"transient", "google_503", True),
        (
            "403",
            json.dumps(
                {
                    "error": {
                        "code": 403,
                        "errors": [{"reason": "sharingRateLimitExceeded", "domain": "global"}],
                    }
                }
            ).encode("utf-8"),
            "google_403",
            True,
        ),
        (
            "403",
            json.dumps({"error": "forbidden_string_envelope"}).encode("utf-8"),
            "google_403",
            False,
        ),
        (
            "400",
            json.dumps(
                {
                    "error": {
                        "code": 400,
                        "errors": [{"reason": "invalidSharingRequest", "domain": "global"}],
                    }
                }
            ).encode("utf-8"),
            "google_400",
            False,
        ),
    ],
)
def test_inconclusive_group_alias_lookup_preserves_existing_group_while_revoking_departed_member(
    status, body, expected_code, expected_uncertain
):
    import httplib2
    from googleapiclient.errors import HttpError

    drive = Drive()
    drive.canonical_emails["sponsorship-alias@utmist.ca"] = "sponsorship@utmist.ca"
    w = make_writer(drive)
    w.share("doc", "alice@utmist.ca", ["sponsorship-alias@utmist.ca"])
    alice_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "alice@utmist.ca"
    )
    group_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "sponsorship@utmist.ca"
    )

    # Drive returns 503, 403 (quota or malformed envelope), or 400 invalidSharingRequest
    # when reapplying sponsorship-alias@utmist.ca while Alice departed!
    perms_api = drive.permissions()
    orig_create = perms_api.create

    def failing_group_create(**kwargs):
        if kwargs.get("body", {}).get("emailAddress") == "sponsorship-alias@utmist.ca":

            def _raise_err():
                raise HttpError(httplib2.Response({"status": status}), body)

            return Request(_raise_err)
        return orig_create(**kwargs)

    perms_api.create = failing_group_create
    drive.permissions = lambda: perms_api

    with pytest.raises(EmailDocWriteError, match=expected_code) as exc_info:
        w.share("doc", None, ["sponsorship-alias@utmist.ca"])
    assert exc_info.value.uncertain is expected_uncertain

    # Departed Alice was revoked, and the selected group's existing primary permission was preserved!
    assert alice_pid in drive.revoked
    assert group_pid not in drive.revoked
    remaining = {p.get("emailAddress") for p in drive.perms["doc"]}
    assert "alice@utmist.ca" not in remaining
    assert "sponsorship@utmist.ca" in remaining


@pytest.mark.parametrize(
    ("status", "body"),
    [
        ("403", json.dumps({"error": "forbidden_string_envelope"}).encode("utf-8")),
        (
            "400",
            json.dumps(
                {
                    "error": {
                        "code": 400,
                        "errors": [{"reason": "invalidSharingRequest", "domain": "global"}],
                    }
                }
            ).encode("utf-8"),
        ),
    ],
)
def test_sharing_endpoint_handles_non_dict_403_and_invalid_sharing_request(status, body):
    import httplib2
    from googleapiclient.errors import HttpError

    drive = Drive()
    drive.canonical_emails["sponsorship-alias@utmist.ca"] = "sponsorship@utmist.ca"
    w = make_writer(drive)
    w.share("doc", "alice@utmist.ca", ["sponsorship-alias@utmist.ca"])
    alice_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "alice@utmist.ca"
    )
    group_pid = next(
        p["id"] for p in drive.perms["doc"] if p.get("emailAddress") == "sponsorship@utmist.ca"
    )

    perms_api = drive.permissions()
    orig_create = perms_api.create

    def failing_group_create(**kwargs):
        if kwargs.get("body", {}).get("emailAddress") == "sponsorship-alias@utmist.ca":

            def _raise_err():
                raise HttpError(httplib2.Response({"status": status}), body)

            return Request(_raise_err)
        return orig_create(**kwargs)

    perms_api.create = failing_group_create
    drive.permissions = lambda: perms_api

    raw_email_write, prefix_w, hash_w = generate_key()
    app = create_app()
    app.dependency_overrides[get_email_doc_writer] = lambda: w
    app.dependency_overrides[get_key_store] = lambda: key_store_from_config(
        json.dumps(
            [
                {
                    "name": "email-writer",
                    "prefix": prefix_w,
                    "key_hash": hash_w,
                    "scopes": ["email-doc-write"],
                }
            ]
        )
    )

    with TestClient(app) as client:
        resp = client.put(
            "/google/email-docs/doc/sharing",
            json={"submitter_email": None, "reader_groups": ["sponsorship-alias@utmist.ca"]},
            headers={"X-API-Key": raw_email_write},
        )
    assert resp.status_code == 409
    assert alice_pid in drive.revoked
    assert group_pid not in drive.revoked
    remaining = {p.get("emailAddress") for p in drive.perms["doc"]}
    assert "alice@utmist.ca" not in remaining
    assert "sponsorship@utmist.ca" in remaining


def test_unclassifiable_live_permission_fails_closed_on_folder_check():
    drive = Drive()
    drive.perms["email-root"].append(
        {"id": "p_mystery", "role": "reader"}  # live entry missing `type`
    )
    w = make_writer(drive)
    with pytest.raises(EmailDocWriteError, match="acl_unavailable"):
        w.create(make_body())
    assert drive.created == []
