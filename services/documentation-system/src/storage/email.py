"""Pure validation and catalog mapping shared by both email-submission storage adapters."""

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from contracts.email import EmailSubmission
from src.content import clamp_content, content_hash
from src.url_norm import normalize_url

REDACTED_SENDER_EMAIL = "redacted@invalid"


def changed_email_submission(
    submission: EmailSubmission,
    values: dict,
    actor: str,
    *,
    now: datetime | None = None,
) -> EmailSubmission:
    immutable = (
        "submission_id",
        "mailbox_identity",
        "gmail_message_id",
        "gmail_thread_id",
        "submitter_person_id",
        "verified_sender_email",
        "received_at",
    )
    for field in immutable:
        if field in values and values[field] != getattr(submission, field):
            # Retention may redact the sender of a confirmed-removed tombstone;
            # nothing may ever set a different real address.
            if (
                field == "verified_sender_email"
                and values[field] == REDACTED_SENDER_EMAIL
                and submission.removed_at is not None
            ):
                continue
            raise ValueError(f"{field} is immutable")
    if submission.receipt_sent_at is not None and (
        values.get("receipt_sent_at", submission.receipt_sent_at) != submission.receipt_sent_at
        or values.get("receipt_status", submission.receipt_status) != "sent"
    ):
        raise ValueError("confirmed receipt delivery is immutable")
    if submission.failure_notice_sent_at is not None and (
        values.get("failure_notice_sent_at", submission.failure_notice_sent_at)
        != submission.failure_notice_sent_at
        or values.get("failure_notice_status", submission.failure_notice_status) != "sent"
    ):
        raise ValueError("confirmed failure notice delivery is immutable")

    deletions = values.get("google_deletions", submission.google_deletions)
    for document_id, state in submission.google_deletions.items():
        if document_id not in deletions or (
            state == "confirmed" and deletions[document_id] != "confirmed"
        ):
            raise ValueError("Google deletion progress cannot be forgotten")
    canonical = values.get("google_document_id")
    if (
        canonical
        and canonical != submission.google_document_id
        and (canonical in deletions or canonical in submission.removed_google_document_ids)
    ):
        raise ValueError("cannot adopt a document with a deletion or removal fence")
    if not set(submission.removed_google_document_ids).issubset(
        values.get("removed_google_document_ids", submission.removed_google_document_ids)
    ):
        raise ValueError("removed Google identities cannot be forgotten")
    if submission.google_deleted_at and (
        values.get("google_deleted_at", submission.google_deleted_at)
        != submission.google_deleted_at
    ):
        raise ValueError("confirmed Google deletion is immutable")
    if (
        submission.google_document_id
        and values.get("google_document_id", submission.google_document_id)
        != submission.google_document_id
    ):
        raise ValueError("canonical document is immutable")
    if submission.removed_at and (
        values.get("removed_at", submission.removed_at) != submission.removed_at
        or values.get("status", submission.status) != "removed"
        or values.get("persistence_status", submission.persistence_status)
        not in {"removing", "removed"}
    ):
        raise ValueError("removed email submission cannot reopen")

    stamp = now or datetime.now(timezone.utc)
    return EmailSubmission.model_validate(
        submission.model_dump()
        | values
        | {
            "version": submission.version + 1,
            "updated_at": stamp,
            "updated_by": actor,
        }
    )


def email_catalog_values(submission: EmailSubmission, result, actor: str):
    now = datetime.now(timezone.utc)
    body, _ = clamp_content(result.content or "")
    doc_id = uuid5(NAMESPACE_URL, f"misty:email:{submission.submission_id}")
    default_title = (
        f"[Forwarded Email · {submission.received_at.strftime('%Y-%m-%d')}] "
        f"{(submission.subject or '(No subject)').strip()}"
    )[:200]
    owning_team_id = (
        submission.audience_team_ids[0] if len(submission.audience_team_ids) == 1 else None
    )
    owning_team_label = (
        submission.audience_team_labels[0]
        if owning_team_id is not None and len(submission.audience_team_labels) == 1
        else None
    )
    values = dict(
        id=doc_id,
        url=submission.doc_url,
        url_normalized=normalize_url(submission.doc_url),
        source_id="gdocs",
        title=result.title or default_title,
        description=None,
        owning_person_id=(
            submission.submitter_person_id if submission.submitter_share_active else None
        ),
        owning_person_label=(
            submission.submitter_label if submission.submitter_share_active else None
        ),
        owning_team_id=owning_team_id,
        owning_team_label=owning_team_label,
        content_snapshot=body[:4000] or None,
        fetched_at=now,
        source_access_synced_at=now,
        source_access_attempted_at=now,
        created_at=now,
        updated_at=now,
        created_by=actor,
        updated_by=actor,
        active=True,
    )
    return values, body, content_hash(body), now
