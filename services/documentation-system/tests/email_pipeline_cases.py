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
        self.fail_share: EmailDocWriteError | None = None
        self.fail_fetch: EmailDocWriteError | None = None
        self.fail_delete: EmailDocWriteError | None = None
        self.inject_unexpected_acl = False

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
        if self.fail_create is not None and self.commit_before_create_error:
            raise self.fail_create
        return doc_id

    def search(self, submission_id: UUID) -> list[TaggedEmailDoc]:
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
            )
        ]
        if submitter_email:
            perms.append(
                SourcePermission(
                    permission_id=f"user:{submitter_email}",
                    principal_type="user",
                    principal=submitter_email,
                    role="reader",
                )
            )
        for grp in sorted(set(reader_groups)):
            perms.append(
                SourcePermission(
                    permission_id=f"group:{grp}",
                    principal_type="group",
                    principal=grp,
                    role="reader",
                )
            )
        doc["permissions"] = perms
        return list(perms)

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
            fetch_catalog_content("gdocs", indexed.doc_url, storage=svc.storage, fetchers=fetchers)
        inacc = svc.storage.get_email_submission(sub.submission_id)
        assert inacc.persistence_status == "inaccessible"
        assert inacc.search_status == "failed"
        assert svc.storage.get_doc(original_doc_id).purged_at is None

        # 4. Confirmed Drive trash cascades to full catalog removal!
        writer.docs[original_gdoc_id]["inaccessible"] = False
        writer.docs[original_gdoc_id]["trashed"] = True
        with pytest.raises(Exception):
            fetch_catalog_content("gdocs", indexed.doc_url, storage=svc.storage, fetchers=fetchers)
        removed = svc.storage.get_email_submission(sub.submission_id)
        assert removed.persistence_status == "removed"
        assert removed.search_status == "removed"
        assert svc.storage.get_doc(original_doc_id).purged_at is not None
