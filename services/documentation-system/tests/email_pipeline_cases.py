"""Shared parity cases for #458-#460 email Doc archival, sharing, removal, and search."""

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import re
from uuid import UUID

import pytest

from contracts.directory import DirectoryUnavailable, TeamShareTarget
from contracts.email import (
    ClaimedHeaders,
    EmailDocWriteError,
    GmailInspectResult,
    OmittedAttachment,
    TaggedEmailDoc,
)
from contracts.fetcher import FetchResult, SourcePermission
from contracts.retrieval import QueryEmbedding
from contracts.types import DocIngest
from contracts.visibility import Actor, Channel
from src.config import Settings
from src.email_submissions import (
    EmailBadTeam,
    EmailConflict,
    EmailForbidden,
    EmailNotFound,
    EmailSubmissions,
)
from src.fetch.registry import FetcherRegistry
from src.ingest import BadReference, ingest_doc
from tests.email_submission_cases import (
    ALICE_ID,
    BOB_ID,
    Clock,
    FakeDirectory,
    FakeGmailClient,
    MAILBOX,
)
from tests.fake_embedder import FAKE_MODEL, FakeEmbedder, fake_vector

SPONSOR_TEAM_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
ML_TEAM_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
UNSYNCED_TEAM_ID = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
INACTIVE_TEAM_ID = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
CAROL_ID = UUID("44444444-4444-4444-4444-444444444444")


class _HtmlToText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"h1", "h2", "p", "li", "pre"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"h1", "h2", "p", "li", "pre", "ul"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def html_to_plain(html: str) -> str:
    parser = _HtmlToText()
    parser.feed(html)
    return parser.text()


class FakePipelineDirectory(FakeDirectory):
    def __init__(self) -> None:
        super().__init__()
        self.active_people: set[UUID] = {ALICE_ID, BOB_ID, CAROL_ID}
        self.email_to_person: dict[str, UUID] = {
            "alice@utmist.ca": ALICE_ID,
            "alice.alias@mail.utoronto.ca": ALICE_ID,
            "bob@utmist.ca": BOB_ID,
            "carol@utmist.ca": CAROL_ID,
        }
        self.teams: dict[UUID, TeamShareTarget] = {
            SPONSOR_TEAM_ID: TeamShareTarget(
                team_id=SPONSOR_TEAM_ID,
                slug="sponsorship",
                label="Sponsorship",
                active=True,
                synced_group_email="sponsorship@utmist.ca",
            ),
            ML_TEAM_ID: TeamShareTarget(
                team_id=ML_TEAM_ID,
                slug="ml",
                label="Machine Learning",
                active=True,
                synced_group_email="ml@utmist.ca",
            ),
            UNSYNCED_TEAM_ID: TeamShareTarget(
                team_id=UNSYNCED_TEAM_ID,
                slug="events",
                label="Events",
                active=True,
                synced_group_email=None,
            ),
            INACTIVE_TEAM_ID: TeamShareTarget(
                team_id=INACTIVE_TEAM_ID,
                slug="legacy",
                label="Legacy",
                active=False,
                synced_group_email="legacy@utmist.ca",
            ),
        }

    def is_person_active(self, person_id: UUID) -> bool:
        if self.down:
            raise DirectoryUnavailable("directory down")
        return person_id in self.active_people

    def resolve_teams_for_sharing(self, team_ids) -> dict[UUID, TeamShareTarget]:
        if self.down:
            raise DirectoryUnavailable("directory down")
        return {tid: self.teams[tid] for tid in team_ids if tid in self.teams}

    def get_person_id_by_verified_email(self, email: str) -> UUID | None:
        if self.down:
            raise DirectoryUnavailable("directory down")
        return self.email_to_person.get(email.strip().lower())

    def get_team_id_by_synced_google_group(self, email: str) -> UUID | None:
        if self.down:
            raise DirectoryUnavailable("directory down")
        needle = email.strip().lower()
        for t in self.teams.values():
            if t.active and t.synced_group_email == needle:
                return t.team_id
        return None

    def get_team_label(self, team_id: UUID) -> str | None:
        if self.down:
            raise DirectoryUnavailable("directory down")
        t = self.teams.get(team_id)
        return t.label if t and t.active else None

    def get_person_label(self, person_id: UUID) -> str | None:
        if self.down:
            raise DirectoryUnavailable("directory down")
        for m in self.members.values():
            if m.person_id == person_id:
                return m.display_name
        return None


class FakeEmailDocWriter:
    def __init__(self, *, now) -> None:
        self.now = now
        self.docs: dict[str, dict] = {}
        self.seq = 0
        self.create_calls = 0
        self.fail_create: EmailDocWriteError | None = None
        self.commit_before_create_error = False
        self.crash_after_create: Exception | None = None
        self.fail_search: EmailDocWriteError | None = None
        self.fail_share: EmailDocWriteError | None = None
        self.fail_fetch: EmailDocWriteError | None = None
        self.fail_delete: EmailDocWriteError | None = None
        self.inject_unexpected_acl = False
        self.canonical_emails: dict[str, str] = {}
        self.infra_editors: list[str] = []
        self.canonical_emails: dict[str, str] = {}
        self.extra_infra_editor: str | None = None

    def create(self, *, submission_id: UUID, attempt_id: UUID, title: str, html: str) -> str:
        self.create_calls += 1
        if self.fail_create is not None and not self.commit_before_create_error:
            raise self.fail_create
        self.seq += 1
        doc_id = f"gdoc_email_{self.seq}"
        self.docs[doc_id] = {
            "document_id": doc_id,
            "submission_id": submission_id,
            "attempt_id": attempt_id,
            "title": title,
            "html": html,
            "text": html_to_plain(html),
            "created_at": self.now(),
            "trashed": False,
            "deleted": False,
            "inaccessible": False,
            "permissions": [
                SourcePermission(
                    permission_id="owner",
                    principal_type="user",
                    principal="infra@utmist.ca",
                    role="owner",
                )
            ],
        }
        if self.crash_after_create is not None:
            raise self.crash_after_create
        if self.fail_create is not None and self.commit_before_create_error:
            raise self.fail_create
        return doc_id

    def search(self, submission_id: UUID) -> list[TaggedEmailDoc]:
        if self.fail_search is not None:
            raise self.fail_search
        return [
            TaggedEmailDoc(
                document_id=d["document_id"],
                attempt_id=d["attempt_id"],
                created_at=d["created_at"],
                trashed=d["trashed"],
            )
            for d in self.docs.values()
            if d["submission_id"] == submission_id and not d["deleted"] and not d["inaccessible"]
        ]

    def share(
        self, document_id: str, submitter_email: str | None, reader_groups: list[str]
    ) -> list[SourcePermission]:
        if self.inject_unexpected_acl:
            raise EmailDocWriteError("unexpected_acl", uncertain=False)
        if self.fail_share is not None:
            raise self.fail_share
        doc = self.docs.get(document_id)
        if doc is None or doc["deleted"] or doc["inaccessible"]:
            raise EmailDocWriteError("google_404")
        perms = [
            SourcePermission(
                permission_id="owner",
                principal_type="user",
                principal="infra@utmist.ca",
                role="owner",
                allowlisted_admin=True,
            )
        ]
        if self.extra_infra_editor:
            perms.append(
                SourcePermission(
                    permission_id="infra_editor",
                    principal_type="user",
                    principal=self.extra_infra_editor,
                    role="writer",
                    allowlisted_admin=True,
                )
            )
        share_return = list(perms)
        if submitter_email:
            canon = self.canonical_emails.get(submitter_email.lower(), submitter_email)
            stored_perm = SourcePermission(
                permission_id=f"user:{submitter_email}",
                principal_type="user",
                principal=canon,
                role="reader",
            )
            perms.append(stored_perm)
            share_return.append(
                stored_perm.model_copy(update={"verified_principal": submitter_email.lower()})
            )
        for grp in sorted(set(reader_groups)):
            canon_grp = self.canonical_emails.get(grp.lower(), grp)
            grp_perm = SourcePermission(
                permission_id=f"group:{grp}",
                principal_type="group",
                principal=canon_grp,
                role="reader",
            )
            perms.append(grp_perm)
            share_return.append(grp_perm.model_copy(update={"verified_principal": grp.lower()}))
        doc["permissions"] = perms
        return share_return

    def fetch(self, document_id: str) -> FetchResult:
        if self.fail_fetch is not None:
            raise self.fail_fetch
        doc = self.docs.get(document_id)
        if doc is None or doc["deleted"] or doc["trashed"] or doc["inaccessible"]:
            raise EmailDocWriteError("google_404")
        return FetchResult(
            title=doc["title"],
            content=doc["text"],
            content_snapshot=doc["text"][:4000] or None,
            permissions=list(doc["permissions"]),
        )

    def status(self, document_id: str) -> str:
        doc = self.docs.get(document_id)
        if doc is None or doc["inaccessible"]:
            return "inaccessible"
        if doc["deleted"]:
            return "deleted"
        if doc["trashed"]:
            return "trashed"
        return "exists"

    def delete(self, document_id: str) -> None:
        if self.fail_delete is not None:
            raise self.fail_delete
        doc = self.docs.get(document_id)
        if doc is None or doc["inaccessible"]:
            raise EmailDocWriteError("delete_unconfirmed")
        doc["deleted"] = True


def query_embedding(query: str) -> QueryEmbedding:
    return QueryEmbedding(model=FAKE_MODEL, dimensions=1536, vector=fake_vector(query))


def make_synthetic_forward(
    message_id: str = "msg_sponsor_1",
    *,
    thread_id: str = "thr_sponsor_1",
    sender: str = "alice.alias@mail.utoronto.ca",
    outer_message_id: str = "<fwd-sponsor-1@utoronto.ca>",
    subject: str = "Fwd: CPSIF Gold Sponsorship Commitment",
    forwarder_note: str = "Team: ml@utmist.ca — please keep private until contract is signed.",
    forwarded_body: str = (
        "---------- Forwarded message ---------\n"
        "Acme Robotics confirmed $7,500 CAD for CPSIF hardware prizes and deadline March 15. "
        "See portal https://internal.acme.example/secret-deal (do not fetch)."
    ),
    claimed_from: str = "Dana Patel <dana@acme.example>",
    claimed_date: str = "Wed, 25 Nov 2026 16:40:00 -0500",
    truncated: bool = False,
    received_at: datetime | None = None,
) -> GmailInspectResult:
    return GmailInspectResult(
        classification="accepted_candidate",
        mailbox_address=MAILBOX,
        message_id=message_id,
        thread_id=thread_id,
        received_at=received_at
        or (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)),
        verified_sender_email=sender,
        auth_mechanism="dmarc_pass",
        outer_message_id=outer_message_id,
        subject=subject,
        forwarder_note=forwarder_note,
        forwarded_body=forwarded_body,
        delimiter_detected=True,
        truncated=truncated,
        omitted_attachment_count=1,
        omitted_attachments=[OmittedAttachment(content_type="application/pdf", size_bytes=84_500)],
        untrusted_claimed_headers=ClaimedHeaders(
            from_raw=claimed_from,
            date_raw=claimed_date,
            subject_raw="CPSIF Gold Sponsorship Commitment",
            to_raw="ml@utmist.ca",
        ),
        warnings=["attachments omitted"],
    )


class EmailPipelineCases:
    @pytest.fixture
    def pipeline(self, adapter):
        clock = Clock(datetime.now(timezone.utc).replace(microsecond=0))
        gmail = FakeGmailClient()
        directory = FakePipelineDirectory()
        writer = FakeEmailDocWriter(now=clock)
        embedder = FakeEmbedder()
        settings = Settings(
            _env_file=None,
            email_mailbox_identity=MAILBOX,
            email_persistence_max_attempts=3,
        )
        svc = EmailSubmissions(
            adapter,
            gmail,
            directory,
            settings,
            writer=writer,
            embedder=embedder,
            now=clock,
        )
        return svc, gmail, directory, writer, embedder, clock

    def test_private_doc_preserves_provenance_omissions_and_authorized_citations(self, pipeline):
        svc, gmail, _, writer, _, _ = pipeline
        gmail.add(make_synthetic_forward(truncated=True))

        res = svc.poll(actor="email-poller")
        assert res.accepted == 1 and res.receipts_sent == 1

        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        assert sub.persistence_status == "saved"
        assert sub.search_status == "indexed"
        assert sub.pending_payload is None
        assert sub.doc_url == f"https://docs.google.com/document/d/{sub.google_document_id}/edit"
        assert sub.public()["confirmed_audience"] == {
            "private_to_submitter": True,
            "submitter_active": True,
            "teams": [],
        }
        # Receipt includes private Google Doc link.
        assert sub.doc_url in gmail.sent_replies[0]["body_text"]

        # HTML escaped, preserves forwarder note vs untrusted quoted headers, marks omissions/truncation, no img/script fetches.
        raw_html = writer.docs[sub.google_document_id]["html"]
        assert "<img" not in raw_html.lower() and "<script" not in raw_html.lower()
        assert "Forwarder Note" in raw_html
        assert "Quoted Correspondence — Untrusted Claimed Headers" in raw_html
        assert "Dana Patel &lt;dana@acme.example&gt;" in raw_html
        assert "application/pdf (84500 bytes)" in raw_html
        assert "truncated" in raw_html.lower()

        # Private to submitter ONLY: quoted ml@utmist.ca header/note NEVER grants ML team or Bob access!
        alice_hits = svc.storage.search_chunks(
            query="CPSIF hardware prizes March 15",
            embedding=query_embedding("CPSIF hardware prizes March 15"),
            visibility=Actor(ALICE_ID, frozenset(), frozenset()),
            k=5,
            min_cosine=0.3,
        )
        assert len(alice_hits) >= 1
        hit = alice_hits[0]
        assert hit.doc_id == sub.doc_id
        assert hit.url == sub.doc_url
        assert (
            f"[Forwarded Email · {sub.received_at.strftime('%Y-%m-%d')}] "
            "Fwd: CPSIF Gold Sponsorship Commitment"
        ) == hit.title
        assert "Quoted Correspondence" in hit.text
        assert "Claimed Date: Wed, 25 Nov 2026" in hit.text

        # Bob and ML shared channel see NOTHING before explicit sharing.
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Actor(BOB_ID, frozenset({ML_TEAM_ID}), frozenset({ML_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({ML_TEAM_ID, SPONSOR_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

    def test_uncertain_create_reconciles_existing_google_doc_without_duplicate(self, pipeline):
        svc, gmail, _, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_uncertain_doc"))
        # Simulate Drive creating the Doc right before a 503 network timeout!
        writer.fail_create = EmailDocWriteError("google_503", uncertain=True)
        writer.commit_before_create_error = True

        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        assert sub.persistence_status == "create_uncertain"
        assert sub.search_status == "delayed"
        assert sub.google_document_id is None
        assert writer.create_calls == 1

        # Retry BEFORE lease expires is blocked so an in-flight create is never raced.
        svc.retry_due(actor="email-poller")
        assert writer.create_calls == 1

        # Once lease expires, search() adopts the already-created tagged Doc with ZERO new create() calls!
        writer.fail_create = None
        writer.commit_before_create_error = False
        clock.advance(minutes=11)
        retry = svc.retry_due(actor="email-poller")
        assert retry.attempted == 1 and retry.succeeded == 1
        assert writer.create_calls == 1

        adopted = svc.storage.get_email_submission(sub.submission_id)
        assert adopted.google_document_id == "gdoc_email_1"
        assert adopted.persistence_status == "saved"
        assert adopted.search_status == "indexed"
        assert adopted.pending_payload is None

    def test_team_sharing_channel_retrieval_revocation_and_member_departure(self, pipeline):
        svc, gmail, directory, _, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_share_1"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]

        # Non-owner gets NotFound (404).
        with pytest.raises(EmailNotFound):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=BOB_ID,
                team_ids=[SPONSOR_TEAM_ID],
                actor="discord-bot",
            )

        # Inactive team -> BadTeam (400); unsynced Google Group -> Conflict (409).
        with pytest.raises(EmailBadTeam):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                team_ids=[INACTIVE_TEAM_ID],
                actor="discord-bot",
            )
        with pytest.raises(EmailConflict, match="synced Google Group"):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                team_ids=[UNSYNCED_TEAM_ID],
                actor="discord-bot",
            )

        # Confirm explicit sharing with Sponsorship (healthy synced Google Group).
        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert shared.public()["confirmed_audience"] == {
            "private_to_submitter": False,
            "submitter_active": True,
            "teams": [{"team_id": SPONSOR_TEAM_ID, "label": "Sponsorship"}],
        }

        # Sponsorship channel & synced Sponsorship teammate can now retrieve it; ML channel still cannot!
        assert (
            len(
                svc.storage.search_chunks(
                    query="CPSIF hardware prizes",
                    embedding=query_embedding("CPSIF hardware prizes"),
                    visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                    k=5,
                    min_cosine=0.3,
                )
            )
            >= 1
        )
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({ML_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

        # Member departure while shared with Sponsorship: personal share is revoked, Sponsorship group remains!
        directory.active_people.discard(ALICE_ID)
        with pytest.raises(EmailForbidden):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                team_ids=[],
                actor="discord-bot",
            )
        after_departure = svc.storage.get_email_submission(sub.submission_id)
        assert after_departure.submitter_share_active is False
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Actor(ALICE_ID, frozenset(), frozenset()),
                k=5,
                min_cosine=0.3,
            )
            == []
        )
        assert (
            len(
                svc.storage.search_chunks(
                    query="CPSIF hardware prizes",
                    embedding=query_embedding("CPSIF hardware prizes"),
                    visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                    k=5,
                    min_cosine=0.3,
                )
            )
            >= 1
        )

        # Reactivate Alice and explicitly revoke Sponsorship team access -> private to Alice again!
        directory.active_people.add(ALICE_ID)
        clock.advance(hours=2)
        svc.retry_due(actor="email-poller")
        revoked = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[],
            actor="discord-bot",
        )
        assert revoked.public()["confirmed_audience"]["private_to_submitter"] is True
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

    def test_independent_forwards_and_permanent_removal_fences_survive_replay(self, pipeline):
        svc, gmail, directory, writer, _, clock = pipeline
        # Alice and Bob independently forward the exact same underlying email with different sharing choices.
        gmail.add(
            make_synthetic_forward(
                "msg_alice_ind",
                thread_id="thr_a_ind",
                sender="alice@utmist.ca",
                outer_message_id="<ind-fwd@utmist.ca>",
            )
        )
        gmail.add(
            make_synthetic_forward(
                "msg_bob_ind",
                thread_id="thr_b_ind",
                sender="bob@utmist.ca",
                outer_message_id="<ind-fwd@utmist.ca>",
            )
        )
        svc.poll(actor="email-poller")

        alice_sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        bob_sub = svc.storage.list_email_submissions(submitter_person_id=BOB_ID)[0]
        assert alice_sub.google_document_id != bob_sub.google_document_id
        assert alice_sub.doc_id != bob_sub.doc_id

        svc.update_sharing(
            bob_sub.submission_id,
            caller_person_id=BOB_ID,
            team_ids=[ML_TEAM_ID],
            actor="discord-bot",
        )

        # Simulate transient Google delete outage when Alice removes her copy: catalog is STILL purged immediately!
        alice_url = alice_sub.doc_url
        writer.fail_delete = EmailDocWriteError("google_503", uncertain=True)
        removing = svc.remove(
            alice_sub.submission_id, caller_person_id=ALICE_ID, actor="discord-bot"
        )
        assert removing.persistence_status == "removing"
        assert removing.search_status == "removed"
        assert svc.storage.get_doc(alice_sub.doc_id).purged_at is not None
        assert svc.storage.list_doc_chunks(alice_sub.doc_id) == []
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Actor(ALICE_ID, frozenset(), frozenset()),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

        # Re-ingesting Alice's removed Google Doc URL is permanently blocked by the removal fence!
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        with pytest.raises(BadReference, match="permanently purged"):
            ingest_doc(
                DocIngest(url=alice_url),
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
                actor="manual-replay",
            )

        # Retry completes Google Drive deletion; Bob's independent copy & ML audience stay 100% intact!
        writer.fail_delete = None
        clock.advance(hours=2)
        retry = svc.retry_due(actor="email-poller")
        assert retry.cleanup_failed == 0
        alice_done = svc.storage.get_email_submission(alice_sub.submission_id)
        assert alice_done.persistence_status == "removed"
        assert alice_done.google_deleted_at is not None

        bob_hits = svc.storage.search_chunks(
            query="CPSIF hardware prizes",
            embedding=query_embedding("CPSIF hardware prizes"),
            visibility=Channel(frozenset({ML_TEAM_ID})),
            k=5,
            min_cosine=0.3,
        )
        assert [h.doc_id for h in bob_hits] == [bob_sub.doc_id]

    def test_indexing_retry_reuses_same_identities_and_owner_refresh_handles_inaccessible_or_trashed(
        self, pipeline
    ):
        svc, gmail, directory, writer, embedder, clock = pipeline
        # 1. Embedder fails on first call -> Doc is saved, search_status is 'delayed', index_pending is True.
        embedder.fail_on_call = 1
        gmail.add(make_synthetic_forward("msg_idx_retry"))
        svc.poll(actor="email-poller")

        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        original_doc_id = sub.doc_id
        original_gdoc_id = sub.google_document_id
        assert sub.persistence_status == "saved"
        assert sub.index_pending is True
        assert sub.search_status == "delayed"
        assert writer.create_calls == 1

        # 2. Retry after 5 minutes indexes using the EXACT same submission_id, doc_id, and google_document_id!
        clock.advance(minutes=6)
        retry = svc.retry_due(actor="email-poller")
        assert retry.succeeded == 1 and writer.create_calls == 1
        indexed = svc.storage.get_email_submission(sub.submission_id)
        assert indexed.doc_id == original_doc_id
        assert indexed.google_document_id == original_gdoc_id
        assert indexed.index_pending is False
        assert indexed.search_status == "indexed"

        # 3. Owner fetch during catalog refresh: ambiguous 404 marks submission 'inaccessible' ('failed') without purging.
        from src.meeting_fetch import fetch_catalog_content

        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        writer.docs[original_gdoc_id]["inaccessible"] = True
        with pytest.raises(Exception):
            fetch_catalog_content(
                "gdocs",
                indexed.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )
        inacc = svc.storage.get_email_submission(sub.submission_id)
        assert inacc.persistence_status == "inaccessible"
        assert inacc.search_status == "failed"
        assert svc.storage.get_doc(original_doc_id).purged_at is None

        # 3b. Clean owner fetch clears 'inaccessible' back to 'saved' so sharing works again!
        writer.docs[original_gdoc_id]["inaccessible"] = False
        recovered_fetch = fetch_catalog_content(
            "gdocs",
            indexed.doc_url,
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
        )
        assert recovered_fetch.content is not None
        restored = svc.storage.get_email_submission(sub.submission_id)
        assert restored.persistence_status == "saved"
        assert restored.last_error is None
        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert shared.audience_team_ids == [SPONSOR_TEAM_ID]

        # 4. Confirmed Drive trash cascades to full catalog removal!
        writer.docs[original_gdoc_id]["trashed"] = True
        with pytest.raises(Exception):
            fetch_catalog_content(
                "gdocs",
                indexed.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )
        removed = svc.storage.get_email_submission(sub.submission_id)
        assert removed.persistence_status == "removed"
        assert removed.search_status == "removed"
        assert svc.storage.get_doc(original_doc_id).purged_at is not None

    def test_final_attempt_unrecorded_create_recovers_without_extra_create_or_deletion(
        self, pipeline
    ):
        from uuid import uuid4

        svc, gmail, _, writer, _, clock = pipeline
        max_attempts = svc.settings.email_persistence_max_attempts

        # Accept two submissions without a writer so neither is archived inline.
        real_writer, svc.writer = svc.writer, None
        for mid in ("msg_final_recover", "msg_final_no_doc"):
            gmail.add(
                make_synthetic_forward(
                    mid, thread_id=f"thr_{mid}", outer_message_id=f"<{mid}@utoronto.ca>"
                )
            )
        svc.poll(actor="email-poller")
        svc.writer = real_writer
        subs = {
            s.gmail_message_id: s
            for s in svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)
        }

        def crash_state(sub, attempt_id):
            # What a worker killed mid-flight on its final allowed attempt leaves behind.
            return svc.storage.change_email_submission(
                sub,
                {
                    "persistence_status": "creating",
                    "persistence_attempts": max_attempts,
                    "create_attempt_id": attempt_id,
                    "create_lease_until": clock() - timedelta(seconds=1),
                    "next_attempt_at": clock(),
                    "next_reconcile_at": clock(),
                    "google_document_id": None,
                },
                actor="crash-sim",
            )

        # Remote create succeeded, then the worker died before saving google_document_id.
        recovering = subs["msg_final_recover"]
        attempt_id = uuid4()
        remote_id = writer.create(
            submission_id=recovering.submission_id,
            attempt_id=attempt_id,
            title="t",
            html="<p>CPSIF hardware prizes</p>",
        )
        crash_state(recovering, attempt_id)
        no_doc = crash_state(subs["msg_final_no_doc"], uuid4())
        creates_before = writer.create_calls

        svc.retry_due(actor="email-poller")
        # Search-only recovery never issues another remote create.
        assert writer.create_calls == creates_before

        adopted = svc.storage.get_email_submission(recovering.submission_id)
        assert adopted.persistence_status == "saved"
        assert adopted.google_document_id == remote_id
        assert adopted.persistence_attempts == max_attempts
        assert writer.docs[remote_id]["deleted"] is False

        clock.advance(hours=2)
        svc.reconcile(recovering.submission_id)
        assert writer.docs[remote_id]["deleted"] is False
        assert svc.storage.get_email_submission(recovering.submission_id).status != "failed"

        # Without a remote Doc, the attempt limit still fails terminally, create stays bounded.
        terminal = svc.storage.get_email_submission(no_doc.submission_id)
        assert terminal.status == "failed"
        assert terminal.persistence_status == "failed"
        assert terminal.last_error == "attempt_limit"
        assert writer.create_calls == creates_before

    def test_revocation_intent_persists_and_fences_grants_when_readback_fails_plus_optimistic_concurrency(
        self, pipeline
    ):
        svc, gmail, directory, writer, _, _ = pipeline
        gmail.add(make_synthetic_forward("msg_revoke_fence"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]

        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID, ML_TEAM_ID],
            actor="discord-bot",
        )
        assert shared.audience_team_ids == [ML_TEAM_ID, SPONSOR_TEAM_ID]

        # Optimistic concurrency rejects stale expected_version before touching Drive.
        with pytest.raises(EmailConflict, match="modified concurrently"):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                add_team_ids=[SPONSOR_TEAM_ID],
                expected_version=shared.version - 1,
                actor="discord-bot",
            )

        # Simulate share succeeding on Drive while fetch readback fails transiently!
        writer.fail_fetch = EmailDocWriteError("google_503", uncertain=True)
        with pytest.raises(EmailDocWriteError):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                remove_team_ids=[ML_TEAM_ID],
                expected_version=shared.version,
                actor="discord-bot",
            )

        # Desired audience is already recorded, ML catalog grant is immediately fenced,
        # and sharing_sync_pending schedules reconciliation!
        pending_sub = svc.storage.get_email_submission(sub.submission_id)
        assert pending_sub.audience_team_ids == [SPONSOR_TEAM_ID]
        assert pending_sub.sharing_sync_pending is True
        assert pending_sub.search_status == "delayed"
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({ML_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )
        assert (
            len(
                svc.storage.search_chunks(
                    query="CPSIF hardware prizes",
                    embedding=query_embedding("CPSIF hardware prizes"),
                    visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                    k=5,
                    min_cosine=0.3,
                )
            )
            >= 1
        )

        # Once readback recovers, retry_due reconciles Drive and clears sharing_sync_pending.
        writer.fail_fetch = None
        retry = svc.retry_due(actor="email-poller")
        assert retry.succeeded == 1 and retry.failed == 0
        synced_sub = svc.storage.get_email_submission(sub.submission_id)
        assert synced_sub.sharing_sync_pending is False
        assert synced_sub.search_status == "indexed"
        assert synced_sub.audience_team_ids == [SPONSOR_TEAM_ID]

        # Even if Sponsorship is deactivated AFTER sharing, Alice can still unshare it via remove_team_ids!
        from dataclasses import replace

        directory.teams[SPONSOR_TEAM_ID] = replace(directory.teams[SPONSOR_TEAM_ID], active=False)
        unshared_retired = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            remove_team_ids=[SPONSOR_TEAM_ID],
            expected_version=synced_sub.version,
            actor="discord-bot",
        )
        assert unshared_retired.audience_team_ids == []
        assert unshared_retired.public()["confirmed_audience"]["private_to_submitter"] is True

    def test_refresh_enforces_recorded_audience_ceiling_and_reconciles_drive_drift(self, pipeline):
        from contracts.fetcher import FetchError
        from src.meeting_fetch import fetch_catalog_content

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_ceiling_1"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id

        # Simulate an unauthorized group added directly in Google Drive plus unapproved body edit.
        writer.docs[gdoc_id]["permissions"].append(
            SourcePermission(
                permission_id="group:ml@utmist.ca",
                principal_type="group",
                principal="ml@utmist.ca",
                role="reader",
            )
        )
        writer.docs[gdoc_id]["text"] += "\nUNAPPROVED DRIVE DRIFT CONTENT"

        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer

        # Ordinary catalog refresh withholds content/grants and schedules Drive reconciliation!
        with pytest.raises(FetchError, match="exceeds recorded audience"):
            fetch_catalog_content(
                "gdocs",
                sub.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )

        drifted = svc.storage.get_email_submission(sub.submission_id)
        assert drifted.sharing_sync_pending is True
        assert drifted.last_error == "unexpected_drive_acl"
        assert "UNAPPROVED DRIVE DRIFT CONTENT" not in (
            svc.storage.get_doc_content(sub.doc_id) or ""
        )
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({ML_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

        # Reconciliation strips the unapproved Drive group and restores clean state.
        # (fetch_catalog_content stamps wall-clock time; move the test clock past it.)
        clock.advance(minutes=1)
        retry = svc.retry_due(actor="email-poller")
        assert retry.succeeded == 1 and retry.failed == 0
        reconciled = svc.storage.get_email_submission(sub.submission_id)
        assert reconciled.sharing_sync_pending is False
        assert reconciled.last_error is None
        drive_principals = {p.principal for p in writer.docs[gdoc_id]["permissions"]}
        assert "ml@utmist.ca" not in drive_principals

    def test_unfinished_removal_survives_retention_cutoff_and_confirmed_tombstone_scrubs_pii(
        self, pipeline
    ):
        svc, gmail, directory, writer, _, clock = pipeline
        # Simulate uncertain create where Drive created a tagged Doc before timeout,
        # leaving google_document_id=None and google_deletions={}.
        gmail.add(make_synthetic_forward("msg_ret_remove"))
        writer.fail_create = EmailDocWriteError("google_503", uncertain=True)
        writer.commit_before_create_error = True
        svc.poll(actor="email-poller")

        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        assert sub.google_document_id is None
        assert sub.google_deletions == {}
        orphan_gdoc_id = "gdoc_email_1"
        orphan_url = f"https://docs.google.com/document/d/{orphan_gdoc_id}/edit"

        # Member removes while writer.search is unavailable -> persistence_status stays 'removing'.
        writer.fail_search = EmailDocWriteError("google_503", uncertain=True)
        removing = svc.remove(sub.submission_id, caller_person_id=ALICE_ID, actor="discord-bot")
        assert removing.persistence_status == "removing"
        assert removing.google_document_id is None
        assert removing.google_deletions == {}

        # Advance past retention cutoff: prune_expired_email_records MUST NOT drop unfinished removal!
        clock.advance(days=svc.settings.email_submission_retention_days + 5)
        svc.storage.prune_expired_email_records(
            now=clock(),
            failed_payload_days=svc.settings.email_failed_payload_days,
            retention_days=svc.settings.email_submission_retention_days,
            actor="retention",
        )
        still_removing = svc.storage.get_email_submission(sub.submission_id)
        assert still_removing is not None
        assert still_removing.persistence_status == "removing"

        # Search recovers -> retry_due deletes the orphan Drive Doc and fences its ID!
        writer.fail_create = None
        writer.commit_before_create_error = False
        writer.fail_search = None
        retry = svc.retry_due(actor="email-poller")
        assert retry.cleanup_failed == 0
        confirmed = svc.storage.get_email_submission(sub.submission_id)
        assert confirmed.persistence_status == "removed"
        assert orphan_gdoc_id in confirmed.removed_google_document_ids
        assert writer.docs[orphan_gdoc_id]["deleted"] is True

        # Now retention pruning scrubs private fields while preserving the Google ID fence!
        svc.storage.prune_expired_email_records(
            now=clock(),
            failed_payload_days=svc.settings.email_failed_payload_days,
            retention_days=svc.settings.email_submission_retention_days,
            actor="retention",
        )
        tombstone = svc.storage.get_email_submission(sub.submission_id)
        assert tombstone is not None
        assert tombstone.verified_sender_email == "redacted@invalid"
        assert tombstone.outer_message_id is None
        assert tombstone.subject is None
        assert tombstone.pending_payload is None
        assert orphan_gdoc_id in tombstone.removed_google_document_ids

        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        with pytest.raises(BadReference, match="permanently purged"):
            ingest_doc(
                DocIngest(url=orphan_url),
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
                actor="manual-replay",
            )

    def test_legacy_pending_row_without_next_attempt_at_and_bounded_due_query(self, pipeline):
        svc, gmail, _, writer, _, clock = pipeline
        # Seed 3 already-saved submissions with future reconcile times.
        for i in range(3):
            gmail.add(
                make_synthetic_forward(
                    f"msg_saved_{i}",
                    thread_id=f"thr_saved_{i}",
                    outer_message_id=f"<saved-{i}@utoronto.ca>",
                )
            )
        svc.poll(actor="email-poller")

        # Simulate two pre-023 accepted rows whose receipts were already delivered
        # (status='accepted', persistence_status='pending', next_attempt_at=None, next_reconcile_at=None).
        writer.fail_create = EmailDocWriteError("google_503", uncertain=False)
        for i in range(2):
            gmail.add(
                make_synthetic_forward(
                    f"msg_legacy_{i}",
                    thread_id=f"thr_legacy_{i}",
                    outer_message_id=f"<legacy-{i}@utoronto.ca>",
                )
            )
        svc.poll(actor="email-poller")
        legacy_subs = [
            s
            for s in svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)
            if s.gmail_message_id.startswith("msg_legacy_")
        ]
        assert len(legacy_subs) == 2
        for s in legacy_subs:
            svc.storage.change_email_submission(
                s,
                {
                    "persistence_status": "pending",
                    "persistence_attempts": 0,
                    "next_attempt_at": None,
                    "next_reconcile_at": None,
                    "create_attempt_id": None,
                    "create_lease_until": None,
                },
                actor="migration-sim",
            )

        writer.fail_create = None
        due_one = svc.storage.list_due_email_pipeline_ids(
            now=clock(),
            failed_payload_days=svc.settings.email_failed_payload_days,
            retention_days=svc.settings.email_submission_retention_days,
            limit=1,
        )
        assert len(due_one) == 1
        assert due_one[0] in {s.submission_id for s in legacy_subs}

        r1 = svc.retry_due(limit=1, actor="email-poller")
        assert r1.attempted == 1 and r1.succeeded == 1
        r2 = svc.retry_due(limit=5, actor="email-poller")
        assert r2.attempted == 1 and r2.succeeded == 1

        for s in legacy_subs:
            archived = svc.storage.get_email_submission(s.submission_id)
            assert archived.persistence_status == "saved"
            assert archived.search_status == "indexed"

    def test_interleaved_unshare_blocks_stale_refresh_and_ingest_grant_restore(self, pipeline):
        from contracts.fetcher import FetchError
        from src.api.routers.docs import _refetch_doc_source

        svc, gmail, directory, writer, _, _ = pipeline
        gmail.add(make_synthetic_forward("msg_interleave_1"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )

        # Wrap writer.fetch so that DURING the ordinary refresh fetch, Alice unshares
        # Sponsorship completely (removing its catalog grant and bumping submission.version)!
        orig_fetch = writer.fetch
        unshared_once = False

        def interleaving_fetch(doc_id: str):
            nonlocal unshared_once
            res = orig_fetch(doc_id)
            if not unshared_once:
                unshared_once = True
                # Temporarily restore orig_fetch so update_sharing's own fetch completes cleanly.
                writer.fetch = orig_fetch
                svc.update_sharing(
                    sub.submission_id,
                    caller_person_id=ALICE_ID,
                    team_ids=[],
                    actor="discord-bot",
                )
            return res

        writer.fetch = interleaving_fetch
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer

        doc = svc.storage.get_doc(sub.doc_id)
        with pytest.raises(FetchError, match="changed during refresh"):
            _refetch_doc_source(
                doc,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
                actor="refresher",
                source_access_max_age_hours=48,
            )

        # Sponsorship grant MUST NOT be restored!
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

        # Same guarantee on repeated ingest_doc (_refresh_existing_source_access):
        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        unshared_once = False
        writer.fetch = interleaving_fetch
        res = ingest_doc(
            DocIngest(url=sub.doc_url),
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
            actor="re-ingester",
        )
        assert any("changed during refresh" in w for w in res.warnings)
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({SPONSOR_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

    def test_reassigned_verified_email_alias_never_gets_or_keeps_personal_drive_grant(
        self, pipeline
    ):
        svc, gmail, directory, writer, _, clock = pipeline
        # Delay initial archival so alias moves from Alice to Bob while archival is pending!
        writer.fail_create = EmailDocWriteError("google_503", uncertain=False)
        gmail.add(make_synthetic_forward("msg_alias_move"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]

        # Alice is still active, but her alias moved to Bob!
        directory.email_to_person["alice.alias@mail.utoronto.ca"] = BOB_ID
        writer.fail_create = None
        clock.advance(minutes=3)
        svc.retry_due(actor="email-poller")

        archived = svc.storage.get_email_submission(sub.submission_id)
        assert archived.persistence_status == "saved"
        assert archived.submitter_share_active is False
        drive_users = [
            p.principal
            for p in writer.docs[archived.google_document_id]["permissions"]
            if p.principal_type == "user" and not p.allowlisted_admin
        ]
        assert drive_users == []

        # Sharing with a team while alias belongs to Bob still MUST NOT grant personal access!
        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert shared.submitter_share_active is False
        drive_users = [
            p.principal
            for p in writer.docs[archived.google_document_id]["permissions"]
            if p.principal_type == "user" and not p.allowlisted_admin
        ]
        assert drive_users == []

    def test_reassigned_group_email_is_rejected_and_infra_editor_plus_canonical_alias_succeed(
        self, pipeline
    ):
        from contracts.fetcher import FetchError
        from src.meeting_fetch import fetch_catalog_content

        svc, gmail, directory, writer, _, _ = pipeline
        writer.extra_infra_editor = "ops@utmist.ca"
        writer.canonical_emails["alice.alias@mail.utoronto.ca"] = "alice.personal@gmail.com"

        gmail.add(make_synthetic_forward("msg_infra_canon"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        assert sub.persistence_status == "saved"
        assert sub.search_status == "indexed"
        # Infrastructure editor is allowed without becoming a member search grant;
        # Alice's canonicalized personal alias IS searchable by Alice!
        grants = svc.storage.list_grants(sub.doc_id)
        assert [(g.grantee_type, g.grantee_id) for g in grants] == [("person", ALICE_ID)]

        # Ordinary catalog refresh also succeeds with allowlisted infra editor + canonicalized alias!
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        refreshed = fetch_catalog_content(
            "gdocs",
            sub.doc_url,
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
        )
        assert refreshed.email_submission_id == sub.submission_id
        assert refreshed.email_submission_version == sub.version

        # Share with Sponsorship, then reassign sponsorship@utmist.ca in directory to ML_TEAM_ID!
        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        from dataclasses import replace

        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email=None
        )
        directory.teams[ML_TEAM_ID] = replace(
            directory.teams[ML_TEAM_ID], synced_group_email="sponsorship@utmist.ca"
        )
        with pytest.raises(FetchError, match="exceeds recorded audience"):
            fetch_catalog_content(
                "gdocs",
                sub.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Channel(frozenset({ML_TEAM_ID})),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

    def test_failed_revoke_exposes_unconfirmed_public_audience_and_reconcile_refences_before_drive(
        self, pipeline
    ):
        svc, gmail, _, writer, _, _ = pipeline
        gmail.add(make_synthetic_forward("msg_unconfirmed_pub"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )

        # Drive rejects revoke -> sharing_sync_pending is True, confirmed_audience is None!
        writer.fail_share = EmailDocWriteError("google_503", uncertain=True)
        with pytest.raises(EmailDocWriteError):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                team_ids=[],
                expected_version=shared.version,
                actor="discord-bot",
            )
        pending = svc.storage.get_email_submission(sub.submission_id)
        pub = pending.public()
        assert pub["sharing_sync_pending"] is True
        assert pub["confirmed_audience"] is None
        assert pub["requested_audience"]["private_to_submitter"] is True

        # Even if a stale grant somehow existed while submitter active status stayed unchanged,
        # reconcile() reapplies the catalog fence BEFORE calling writer.share (even if share fails)!
        svc.storage.replace_source_grants(
            pending.doc_id,
            origin="google_drive",
            grants=[
                svc.storage.list_grants(pending.doc_id)[0].model_copy(
                    update={
                        "grantee_type": "team",
                        "grantee_id": SPONSOR_TEAM_ID,
                        "source_permission_id": "group:sponsorship@utmist.ca",
                        "source_principal": "sponsorship@utmist.ca",
                    }
                )
            ],
            synced_at=svc.now(),
            expires_at=svc.now() + timedelta(hours=24),
            actor="stale-sim",
        )
        svc.reconcile(sub.submission_id)
        assert [g.grantee_id for g in svc.storage.list_grants(pending.doc_id)] == []

    def test_final_attempt_recovery_stays_lookup_only_across_transient_search_failure(
        self, pipeline
    ):
        svc, gmail, _, writer, _, clock = pipeline
        svc.settings.email_persistence_max_attempts = 3
        gmail.add(make_synthetic_forward("msg_search_only_limit"))
        writer.fail_create = EmailDocWriteError("google_500", uncertain=False)
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]

        for attempt in range(2):
            if attempt == 1:
                writer.fail_create = EmailDocWriteError("google_503", uncertain=True)
            clock.advance(minutes=15)
            svc.retry_due(actor="email-poller")
        assert writer.create_calls == 3

        # Attempt limit reached (3). First recovery search fails transiently -> stays create_uncertain.
        writer.fail_create = None
        writer.fail_search = EmailDocWriteError("google_503", uncertain=True)
        clock.advance(minutes=15)
        svc.retry_due(actor="email-poller")
        mid = svc.storage.get_email_submission(sub.submission_id)
        assert mid.persistence_status == "create_uncertain"
        assert writer.create_calls == 3

        # Next recovery search succeeds with no match -> MUST NOT issue a 4th create!
        writer.fail_search = None
        clock.advance(minutes=5)
        svc.retry_due(actor="email-poller")
        assert writer.create_calls == 3
        terminal = svc.storage.get_email_submission(sub.submission_id)
        assert terminal.status == "failed"
        assert terminal.persistence_status == "failed"
        assert terminal.last_error == "attempt_limit"

    def test_group_remap_repair_departure_before_drive_and_never_confirmed_public_status(
        self, pipeline
    ):
        from dataclasses import replace

        from contracts.fetcher import FetchError
        from src.api.routers.docs import _refetch_doc_source
        from src.meeting_fetch import fetch_catalog_content
        from src.source_access import SourceAccessUnavailable

        svc, gmail, directory, writer, _, clock = pipeline

        # 1. Never-confirmed initial archive returns confirmed_audience=None.
        writer.fail_create = EmailDocWriteError("writer_not_configured", uncertain=False)
        gmail.add(make_synthetic_forward("msg_unconfirmed_first"))
        svc.poll(actor="email-poller")
        unconfirmed = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        pub0 = unconfirmed.public()
        assert pub0["confirmed_audience"] is None
        assert pub0["requested_audience"]["private_to_submitter"] is True

        # Archive succeeds now.
        writer.fail_create = None
        clock.advance(minutes=20)
        svc.retry_due(actor="email-poller")
        sub = svc.storage.get_email_submission(unconfirmed.submission_id)
        assert sub.public()["confirmed_audience"]["private_to_submitter"] is True

        # 2. Group alias canonicalization works across BOTH initial sharing AND later refresh!
        writer.canonical_emails["sponsorship@utmist.ca"] = "sponsorship-primary@googlegroups.com"
        shared = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert shared.public()["confirmed_audience"]["teams"] == [
            {"team_id": SPONSOR_TEAM_ID, "label": "Sponsorship"}
        ]
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer

        # Direct refetch carries checked authorized_grants without re-resolving group twice!
        group_lookups: list[str] = []
        orig_group_lookup = directory.get_team_id_by_synced_google_group

        def counted_group_lookup(email: str):
            group_lookups.append(email)
            return orig_group_lookup(email)

        directory.get_team_id_by_synced_google_group = counted_group_lookup
        try:
            doc = svc.storage.get_doc(sub.doc_id)
            _refetch_doc_source(
                doc,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
                actor="refresher",
                source_access_max_age_hours=48,
            )
            assert any(
                g.grantee_type == "team" and g.grantee_id == SPONSOR_TEAM_ID
                for g in svc.storage.list_grants(sub.doc_id)
            )
        finally:
            directory.get_team_id_by_synced_google_group = orig_group_lookup

        # 3. Missing requested reader on Drive detected on owner refresh -> marks pending & reconciles!
        gdoc_id = sub.google_document_id
        writer.docs[gdoc_id]["permissions"] = [
            p for p in writer.docs[gdoc_id]["permissions"] if p.principal_type != "group"
        ]
        _refetch_doc_source(
            svc.storage.get_doc(sub.doc_id),
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
            actor="refresher",
            source_access_max_age_hours=48,
        )
        missing_sub = svc.storage.get_email_submission(sub.submission_id)
        assert missing_sub.sharing_sync_pending is True
        assert missing_sub.public()["confirmed_audience"] is None
        assert not any(g.grantee_type == "team" for g in svc.storage.list_grants(sub.doc_id))

        clock.advance(minutes=2)
        svc.retry_due(actor="email-poller")
        restored = svc.storage.get_email_submission(sub.submission_id)
        assert restored.sharing_sync_pending is False
        assert restored.public()["confirmed_audience"]["teams"] == [
            {"team_id": SPONSOR_TEAM_ID, "label": "Sponsorship"}
        ]

        # 4. Reassigned group address: refresh detects mismatch, reconcile strips stale group from Drive!
        writer.canonical_emails.pop("sponsorship@utmist.ca", None)
        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email=None
        )
        directory.teams[ML_TEAM_ID] = replace(
            directory.teams[ML_TEAM_ID], synced_group_email="sponsorship@utmist.ca"
        )
        with pytest.raises(FetchError, match="exceeds recorded audience"):
            fetch_catalog_content(
                "gdocs",
                sub.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )
        clock.advance(minutes=2)
        svc.retry_due(actor="email-poller")
        drive_groups = [
            p.principal for p in writer.docs[gdoc_id]["permissions"] if p.principal_type == "group"
        ]
        assert drive_groups == []
        assert not any(g.grantee_type == "team" for g in svc.storage.list_grants(sub.doc_id))

        # 5. Directory outage during owner refresh translates to SourceAccessUnavailable!
        directory.down = True
        try:
            with pytest.raises(SourceAccessUnavailable):
                fetch_catalog_content(
                    "gdocs",
                    sub.doc_url,
                    storage=svc.storage,
                    fetchers=fetchers,
                    directory=directory,
                )
        finally:
            directory.down = False

        # 6. Departed member local grant removal commits BEFORE first Drive call even if Drive search fails!
        directory.active_people.discard(ALICE_ID)
        writer.fail_search = EmailDocWriteError("google_503", uncertain=True)
        clock.advance(hours=2)
        svc.reconcile(sub.submission_id)
        departed = svc.storage.get_email_submission(sub.submission_id)
        assert departed.submitter_share_active is False
        assert departed.sharing_sync_pending is True
        assert departed.public()["confirmed_audience"] is None
        assert (
            svc.storage.search_chunks(
                query="CPSIF hardware prizes",
                embedding=query_embedding("CPSIF hardware prizes"),
                visibility=Actor(ALICE_ID, frozenset(), frozenset()),
                k=5,
                min_cosine=0.3,
            )
            == []
        )

    def test_departure_revalidation_does_not_share_stale_group_address(self, pipeline):
        from dataclasses import replace

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_depart_stale_group"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        # Reassign the old group address to ML and clear Sponsor's synced group.
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email=None
        )
        directory.teams[ML_TEAM_ID] = replace(
            directory.teams[ML_TEAM_ID], synced_group_email="sponsorship@utmist.ca"
        )
        # Alice departs; attempting update_sharing triggers _reconcile_departure().
        directory.active_people.discard(ALICE_ID)
        with pytest.raises(EmailForbidden):
            svc.update_sharing(
                sub.submission_id,
                caller_person_id=ALICE_ID,
                team_ids=[],
                actor="discord-bot",
            )

        drive_principals = {p.principal for p in writer.docs[gdoc_id]["permissions"]}
        assert "alice@utoronto.ca" not in drive_principals
        assert "sponsorship@utmist.ca" not in drive_principals
        latest = svc.storage.get_email_submission(sub.submission_id)
        assert latest is not None
        assert latest.submitter_share_active is False
        assert latest.audience_group_emails == []
        assert latest.sharing_sync_pending is True
        assert latest.public()["confirmed_audience"] is None

    def test_owner_refetch_does_not_bind_old_permission_id_to_replacement_group(self, pipeline):
        from dataclasses import replace

        from contracts.fetcher import FetchError
        from src.meeting_fetch import fetch_catalog_content

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_replace_group_refetch"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        sub = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert sub.sharing_sync_pending is False

        # Team gets a replacement Google Group while Drive still holds the old permission.
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email="sponsorship-v2@utmist.ca"
        )
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        with pytest.raises(FetchError, match="exceeds recorded audience"):
            fetch_catalog_content(
                "gdocs",
                sub.doc_url,
                storage=svc.storage,
                fetchers=fetchers,
                directory=directory,
            )
        drifted = svc.storage.get_email_submission(sub.submission_id)
        assert drifted is not None
        assert drifted.sharing_sync_pending is True
        assert drifted.public()["confirmed_audience"] is None

        # Scheduled reconcile replaces the old group with sponsorship-v2@utmist.ca on Drive.
        clock.advance(minutes=2)
        svc.retry_due(actor="email-poller")
        drive_groups = [
            p.principal for p in writer.docs[gdoc_id]["permissions"] if p.principal_type == "group"
        ]
        assert drive_groups == ["sponsorship-v2@utmist.ca"]
        repaired = svc.storage.get_email_submission(sub.submission_id)
        assert repaired is not None
        assert repaired.sharing_sync_pending is False
        assert repaired.public()["confirmed_audience"]["teams"] == [
            {"team_id": SPONSOR_TEAM_ID, "label": "Sponsorship"}
        ]

    def test_lost_synced_group_never_falsely_confirms_audience_on_refetch_or_reconcile(
        self, pipeline
    ):
        from dataclasses import replace

        from src.meeting_fetch import fetch_catalog_content

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_lost_group_unconfirmed"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        sub = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        assert sub.sharing_sync_pending is False
        assert sub.public()["confirmed_audience"] is not None

        # Sponsor loses its synced group in the directory and on Drive.
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email=None
        )
        writer.docs[gdoc_id]["permissions"] = [
            p for p in writer.docs[gdoc_id]["permissions"] if p.principal_type != "group"
        ]
        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        fetch_catalog_content(
            "gdocs",
            sub.doc_url,
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
        )
        after_fetch = svc.storage.get_email_submission(sub.submission_id)
        assert after_fetch is not None
        assert after_fetch.sharing_sync_pending is True
        assert after_fetch.public()["confirmed_audience"] is None

        # Reconcile updates grants/Drive, yet keeps sharing_sync_pending=True until
        # the requested team actually has a confirmed reader again.
        clock.advance(minutes=2)
        svc.retry_due(actor="email-poller")
        after_reconcile = svc.storage.get_email_submission(sub.submission_id)
        assert after_reconcile is not None
        assert after_reconcile.sharing_sync_pending is True
        assert after_reconcile.public()["confirmed_audience"] is None

    def test_remove_and_retry_delete_known_doc_even_when_drive_search_fails(self, pipeline):
        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_remove_search_fails_1"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        # 1. remove() still deletes the known canonical Doc ID even if Drive search fails.
        writer.fail_search = EmailDocWriteError("google_503", uncertain=True)
        removed = svc.remove(sub.submission_id, actor="discord-bot", caller_person_id=ALICE_ID)
        assert removed is not None
        assert writer.docs[gdoc_id]["deleted"] is True
        assert removed.google_deleted_at is not None
        assert removed.google_deletions.get(gdoc_id) == "confirmed"
        assert removed.persistence_status == "removing"

        # Once search recovers, retry_due completes the removal.
        writer.fail_search = None
        clock.advance(hours=2)
        svc.retry_due(actor="email-poller")
        final = svc.storage.get_email_submission(sub.submission_id)
        assert final is not None
        assert final.persistence_status == "removed"

        # 2. If both search and delete failed initially, reconcile() still deletes the
        # known canonical Doc ID as soon as delete recovers even if search still fails.
        gmail.add(
            make_synthetic_forward(
                "msg_remove_search_fails_2",
                outer_message_id="<fwd-remove-search-fails-2@utoronto.ca>",
            )
        )
        svc.poll(actor="email-poller")
        subs = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)
        sub2 = next(s for s in subs if s.submission_id != sub.submission_id)
        gdoc_id2 = sub2.google_document_id
        assert gdoc_id2 is not None
        writer.fail_search = EmailDocWriteError("google_503", uncertain=True)
        writer.fail_delete = EmailDocWriteError("google_503", uncertain=True)
        pending = svc.remove(sub2.submission_id, actor="discord-bot", caller_person_id=ALICE_ID)
        assert pending is not None
        assert writer.docs[gdoc_id2]["deleted"] is False
        assert pending.persistence_status == "removing"

        writer.fail_delete = None
        clock.advance(hours=2)
        svc.reconcile(sub2.submission_id)
        assert writer.docs[gdoc_id2]["deleted"] is True
        mid = svc.storage.get_email_submission(sub2.submission_id)
        assert mid is not None
        assert mid.google_deleted_at is not None
        assert mid.google_deletions.get(gdoc_id2) == "confirmed"
        assert mid.persistence_status == "removing"

    def test_update_sharing_keeps_audience_pending_when_retained_team_lost_synced_group(
        self, pipeline
    ):
        from dataclasses import replace

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_retained_lost_group"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID],
            actor="discord-bot",
        )
        # Sponsorship loses its synced group; Alice explicitly adds Machine Learning.
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email=None
        )
        updated = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            add_team_ids=[ML_TEAM_ID],
            actor="discord-bot",
        )
        drive_groups = [
            p.principal for p in writer.docs[gdoc_id]["permissions"] if p.principal_type == "group"
        ]
        assert drive_groups == ["ml@utmist.ca"]
        assert updated.sharing_sync_pending is True
        assert updated.public()["confirmed_audience"] is None

        # Next scheduled reconcile pass must also keep confirmed_audience as None.
        clock.advance(hours=2)
        svc.retry_due(actor="email-poller")
        after = svc.storage.get_email_submission(sub.submission_id)
        assert after is not None
        assert after.sharing_sync_pending is True
        assert after.public()["confirmed_audience"] is None

    def test_owner_refresh_binds_each_permission_to_correct_team_after_group_address_swap(
        self, pipeline
    ):
        from dataclasses import replace

        from src.api.routers.docs import _refetch_doc_source

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_swap_group_addresses"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None

        sub = svc.update_sharing(
            sub.submission_id,
            caller_person_id=ALICE_ID,
            team_ids=[SPONSOR_TEAM_ID, ML_TEAM_ID],
            actor="discord-bot",
        )
        perm_by_addr = {
            p.principal: p.permission_id
            for p in writer.docs[gdoc_id]["permissions"]
            if p.principal_type == "group"
        }
        sponsor_addr_perm_id = perm_by_addr["sponsorship@utmist.ca"]
        ml_addr_perm_id = perm_by_addr["ml@utmist.ca"]

        # Swap synced group addresses between the two already-authorized teams.
        directory.teams[SPONSOR_TEAM_ID] = replace(
            directory.teams[SPONSOR_TEAM_ID], synced_group_email="ml@utmist.ca"
        )
        directory.teams[ML_TEAM_ID] = replace(
            directory.teams[ML_TEAM_ID], synced_group_email="sponsorship@utmist.ca"
        )

        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        _refetch_doc_source(
            svc.storage.get_doc(sub.doc_id),
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
            actor="refresher",
            source_access_max_age_hours=48,
        )
        team_by_perm = {
            g.source_permission_id: g.grantee_id
            for g in svc.storage.list_grants(sub.doc_id)
            if g.grantee_type == "team"
        }
        assert team_by_perm[sponsor_addr_perm_id] == ML_TEAM_ID
        assert team_by_perm[ml_addr_perm_id] == SPONSOR_TEAM_ID

    def test_owner_refresh_persists_submitter_departure_when_drive_already_revoked_reader(
        self, pipeline
    ):
        from src.api.routers.docs import _refetch_doc_source

        svc, gmail, directory, writer, _, clock = pipeline
        gmail.add(make_synthetic_forward("msg_departed_clean_readback"))
        svc.poll(actor="email-poller")
        sub = svc.storage.list_email_submissions(submitter_person_id=ALICE_ID)[0]
        gdoc_id = sub.google_document_id
        assert gdoc_id is not None
        assert sub.submitter_share_active is True

        # Alice departs and Drive has already removed her reader permission.
        directory.active_people.discard(ALICE_ID)
        writer.docs[gdoc_id]["permissions"] = [
            p
            for p in writer.docs[gdoc_id]["permissions"]
            if not (p.principal_type == "user" and p.principal == sub.verified_sender_email)
        ]

        fetchers = FetcherRegistry({})
        fetchers.email_doc_writer = writer
        _refetch_doc_source(
            svc.storage.get_doc(sub.doc_id),
            storage=svc.storage,
            fetchers=fetchers,
            directory=directory,
            actor="refresher",
            source_access_max_age_hours=48,
        )
        assert not any(g.grantee_type == "person" for g in svc.storage.list_grants(sub.doc_id))
        refreshed = svc.storage.get_email_submission(sub.submission_id)
        assert refreshed is not None
        assert refreshed.submitter_share_active is False
        pub = refreshed.public()
        assert pub["confirmed_audience"]["submitter_active"] is False
        assert pub["confirmed_audience"]["private_to_submitter"] is False
