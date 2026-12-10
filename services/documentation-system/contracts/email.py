"""Durable forwarded-email receipt, archival, sharing, removal, and connector contracts."""

from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from contracts.fetcher import FetchResult, SourcePermission


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


GmailId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,200}$")]

GmailClassification = Literal[
    "accepted_candidate",
    "ignored_non_inbox",
    "ignored_loop",
    "rejected_unauthenticated",
    "rejected_oversize",
]

AuthMechanism = Literal["dmarc_pass", "dkim_aligned_no_dmarc"]

SubmissionStatus = Literal["accepted", "rejected_oversize", "failed", "removed"]
EmailPersistenceStatus = Literal[
    "pending",
    "not_applicable",
    "creating",
    "create_uncertain",
    "doc_created",
    "shared",
    "saved",
    "failed",
    "inaccessible",
    "removing",
    "removed",
]
EmailSearchStatus = Literal[
    "not_applicable",
    "received",
    "indexed",
    "delayed",
    "failed",
    "removed",
]

ReceiptStatus = Literal[
    "pending",
    "sending",
    "sent",
    "uncertain",
    "suppressed_rate_limit",
    "failed",
]

FailureNoticeStatus = Literal[
    "none",
    "pending",
    "sending",
    "sent",
    "uncertain",
    "suppressed_rate_limit",
    "failed",
]

ProcessedOutcome = Literal[
    "accepted",
    "rejected_oversize",
    "duplicate_submission",
    "ignored_non_inbox",
    "ignored_loop",
    "rejected_unauthenticated",
    "ignored_unknown_sender",
]


class GmailMessageRef(StrictModel):
    message_id: GmailId
    thread_id: GmailId


class GmailListPage(StrictModel):
    mailbox_address: str = Field(min_length=3, max_length=320)
    messages: list[GmailMessageRef] = Field(default_factory=list, max_length=100)
    next_page_token: str | None = Field(default=None, min_length=1, max_length=4096)


class ClaimedHeaders(StrictModel):
    from_raw: str | None = Field(default=None, max_length=1000, repr=False)
    date_raw: str | None = Field(default=None, max_length=500, repr=False)
    subject_raw: str | None = Field(default=None, max_length=1000, repr=False)
    to_raw: str | None = Field(default=None, max_length=2000, repr=False)
    cc_raw: str | None = Field(default=None, max_length=2000, repr=False)


class OmittedAttachment(StrictModel):
    content_type: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=0)


class GmailInspectResult(StrictModel):
    classification: GmailClassification
    mailbox_address: str = Field(min_length=3, max_length=320)
    message_id: GmailId
    thread_id: GmailId
    received_at: AwareDatetime
    verified_sender_email: str | None = Field(default=None, max_length=320, repr=False)
    auth_mechanism: AuthMechanism | None = None
    outer_message_id: str | None = Field(default=None, max_length=998, repr=False)
    subject: str | None = Field(default=None, max_length=1000, repr=False)
    forwarder_note: str = Field(default="", max_length=1_200_000, repr=False)
    forwarded_body: str = Field(default="", max_length=1_200_000, repr=False)
    delimiter_detected: bool = False
    truncated: bool = False
    omitted_attachment_count: int = Field(default=0, ge=0)
    omitted_attachments: list[OmittedAttachment] = Field(default_factory=list, max_length=200)
    untrusted_claimed_headers: ClaimedHeaders = Field(default_factory=ClaimedHeaders, repr=False)
    warnings: list[str] = Field(default_factory=list)


class EmailSubmission(StrictModel):
    submission_id: UUID
    version: int = 0
    mailbox_identity: str = Field(min_length=3, max_length=320)
    gmail_message_id: GmailId
    gmail_thread_id: GmailId
    outer_message_id: str | None = Field(default=None, max_length=998, repr=False)
    submitter_person_id: UUID
    submitter_label: str | None = None
    verified_sender_email: str = Field(min_length=3, max_length=320, repr=False)
    auth_mechanism: AuthMechanism
    received_at: AwareDatetime
    subject: str | None = Field(default=None, max_length=1000, repr=False)
    status: SubmissionStatus = "accepted"
    persistence_status: EmailPersistenceStatus = "pending"
    doc_id: UUID | None = None
    google_document_id: str | None = None
    doc_url: str | None = None
    create_attempt_id: UUID | None = None
    create_lease_until: AwareDatetime | None = None
    persistence_attempts: int = 0
    next_reconcile_at: AwareDatetime | None = None
    index_pending: bool = False
    sharing_sync_pending: bool = False
    submitter_share_active: bool = True
    audience_team_ids: list[UUID] = Field(default_factory=list)
    audience_team_labels: list[str] = Field(default_factory=list)
    audience_group_emails: list[str] = Field(default_factory=list)
    google_deleted_at: AwareDatetime | None = None
    google_deletions: dict[str, Literal["pending", "confirmed"]] = Field(default_factory=dict)
    removed_google_document_ids: list[str] = Field(default_factory=list)
    removed_at: AwareDatetime | None = None
    removed_by: str | None = None
    delimiter_detected: bool = False
    truncated: bool = False
    omitted_attachment_count: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)
    pending_payload: dict | None = Field(default=None, repr=False)
    failed_at: AwareDatetime | None = None
    receipt_status: ReceiptStatus = "pending"
    receipt_attempt_id: UUID | None = None
    receipt_lease_until: AwareDatetime | None = None
    receipt_attempts: int = 0
    receipt_sent_at: AwareDatetime | None = None
    receipt_gmail_message_id: str | None = None
    failure_notice_status: FailureNoticeStatus = "none"
    failure_notice_attempt_id: UUID | None = None
    failure_notice_lease_until: AwareDatetime | None = None
    failure_notice_attempts: int = 0
    failure_notice_sent_at: AwareDatetime | None = None
    failure_notice_gmail_message_id: str | None = None
    next_attempt_at: AwareDatetime | None = None
    last_error: str | None = None
    notification_last_error: str | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    created_by: str
    updated_by: str

    @property
    def search_status(self) -> EmailSearchStatus:
        if self.status == "rejected_oversize":
            return "not_applicable"
        if (
            self.removed_at is not None
            or self.status == "removed"
            or self.persistence_status in {"removing", "removed"}
        ):
            return "removed"
        if self.status == "failed" or self.persistence_status in {"failed", "inaccessible"}:
            return "failed"
        if self.persistence_status == "saved":
            return "delayed" if (self.index_pending or self.sharing_sync_pending) else "indexed"
        if (
            self.persistence_status == "create_uncertain"
            or self.persistence_attempts >= 1
            or self.last_error is not None
        ):
            return "delayed"
        return "received"

    def public(self) -> dict:
        base = self.model_dump(
            exclude={
                "pending_payload",
                "verified_sender_email",
                "outer_message_id",
                "audience_group_emails",
            }
        )
        teams = [
            {
                "team_id": tid,
                "label": self.audience_team_labels[idx]
                if idx < len(self.audience_team_labels)
                else None,
            }
            for idx, tid in enumerate(self.audience_team_ids)
        ]
        base["search_status"] = self.search_status
        requested = {
            "private_to_submitter": self.submitter_share_active and len(teams) == 0,
            "submitter_active": self.submitter_share_active,
            "teams": teams,
        }
        base["requested_audience"] = requested
        confirmed = (
            not self.sharing_sync_pending
            and self.persistence_status == "saved"
            and self.google_document_id is not None
        )
        base["confirmed_audience"] = requested if confirmed else None
        return base


class EmailInboxState(StrictModel):
    """Persisted mailbox watermark and in-progress scan continuation across runs."""

    mailbox_identity: str = Field(min_length=3, max_length=320)
    watermark_at: AwareDatetime
    scan_after_at: AwareDatetime | None = None
    scan_started_at: AwareDatetime | None = None
    scan_page_token: str | None = Field(default=None, min_length=1, max_length=4096)
    scan_had_failures: bool = False
    scan_deferred_ids: list[str] = Field(default_factory=list)


class EmailPollResult(StrictModel):
    listed: int = Field(default=0, strict=True, ge=0)
    accepted: int = Field(default=0, strict=True, ge=0)
    duplicates: int = Field(default=0, strict=True, ge=0)
    rejected_oversize: int = Field(default=0, strict=True, ge=0)
    ignored_non_inbox: int = Field(default=0, strict=True, ge=0)
    ignored_loop: int = Field(default=0, strict=True, ge=0)
    rejected_unauthenticated: int = Field(default=0, strict=True, ge=0)
    ignored_unknown_sender: int = Field(default=0, strict=True, ge=0)
    directory_deferred: int = Field(default=0, strict=True, ge=0)
    inspect_failed: int = Field(default=0, strict=True, ge=0)
    receipts_attempted: int = Field(default=0, strict=True, ge=0)
    receipts_sent: int = Field(default=0, strict=True, ge=0)
    receipts_suppressed: int = Field(default=0, strict=True, ge=0)
    receipts_failed: int = Field(default=0, strict=True, ge=0)
    expired_cleaned: int = Field(default=0, strict=True, ge=0)
    complete: bool = True
    has_more: bool = False
    next_page_token: str | None = Field(default=None, min_length=1, max_length=4096)


class EmailRetryResult(StrictModel):
    attempted: int = Field(default=0, strict=True, ge=0)
    succeeded: int = Field(default=0, strict=True, ge=0)
    failed: int = Field(default=0, strict=True, ge=0)
    persistence_failed: int = Field(default=0, strict=True, ge=0)
    index_failed: int = Field(default=0, strict=True, ge=0)
    cleanup_failed: int = Field(default=0, strict=True, ge=0)

    @model_validator(mode="after")
    def consistent_counts(self):
        categories = (self.persistence_failed, self.index_failed, self.cleanup_failed)
        if (
            self.succeeded + self.failed != self.attempted
            or max(categories) > self.failed
            or sum(categories) < self.failed
        ):
            raise ValueError("inconsistent email retry counts")
        return self


class EmailStorageError(Exception):
    """Content-free storage failure; never carries SQL parameters or mail content."""


class GmailError(Exception):
    def __init__(self, code: str, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


class EmailDocWriteError(Exception):
    def __init__(self, code: str, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


class TaggedEmailDoc(StrictModel):
    document_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,200}$")
    attempt_id: UUID
    created_at: AwareDatetime
    trashed: bool


class GmailClient(Protocol):
    def list_messages(
        self, *, after_epoch_s: int | None, page_token: str | None, page_size: int
    ) -> GmailListPage: ...

    def inspect_message(self, message_id: str) -> GmailInspectResult: ...

    def send_reply(
        self,
        *,
        thread_id: str,
        to_email: str,
        subject: str,
        body_text: str,
        in_reply_to: str | None,
        receipt_id: UUID,
    ) -> str: ...

    def check_receipt(
        self,
        *,
        thread_id: str,
        receipt_id: UUID,
        sent_after_epoch_s: int | None = None,
    ) -> str | None: ...


class EmailDocWriter(Protocol):
    def create(
        self,
        *,
        submission_id: UUID,
        attempt_id: UUID,
        title: str,
        html: str,
    ) -> str: ...

    def search(self, submission_id: UUID) -> list[TaggedEmailDoc]: ...

    def share(
        self,
        document_id: str,
        submitter_email: str | None,
        reader_groups: list[str],
    ) -> list[SourcePermission]: ...

    def fetch(self, document_id: str) -> FetchResult: ...
    def status(self, document_id: str) -> str: ...
    def delete(self, document_id: str) -> None: ...
