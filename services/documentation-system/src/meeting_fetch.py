"""Select the owning writer for meeting and archived-email Docs in every catalog refresh path."""

from datetime import datetime, timezone

from contracts.email import EmailDocWriteError
from contracts.fetcher import FetchError
from contracts.meeting import WriterError
from src.google_identity import google_file_id


def fetch_catalog_content(
    source_id,
    url,
    *,
    storage,
    fetchers,
    directory=None,
    identity_cache=None,
):
    file_id = google_file_id(url)
    record = storage.get_meeting_by_google_id(file_id) if file_id else None
    if record is not None:
        if record.removed_at:
            raise FetchError("meeting record removed")
        writer = getattr(fetchers, "meeting_writer", None)
        if writer is None:
            raise FetchError("meeting owner fetch unavailable")
        try:
            return writer.fetch(file_id)
        except WriterError as exc:
            if exc.code == "google_404":
                try:
                    state = writer.status(file_id)
                except WriterError:
                    state = "inaccessible"
                if state in {"deleted", "trashed"}:
                    # Confirmed removal uses the full cascade, never SourceGone's
                    # generic partial cleanup. Import avoids a dependency cycle.
                    from src.config import get_settings
                    from src.meeting_records import MeetingRecords

                    MeetingRecords(storage, writer, None, get_settings()).remove(
                        record.meeting_id, actor="source-removed"
                    )
                else:
                    storage.change_meeting(
                        record,
                        {"persistence_status": "inaccessible", "last_error": "owner_inaccessible"},
                        actor="meeting-owner-fetch",
                    )
            raise FetchError("meeting owner fetch failed") from None

    email_sub = storage.get_email_submission_by_google_id(file_id) if file_id else None
    if email_sub is None:
        return fetchers.fetch_for(source_id, url)
    if email_sub.removed_at:
        raise FetchError("email submission removed")
    email_writer = getattr(fetchers, "email_doc_writer", None)
    if email_writer is None:
        raise FetchError("email owner fetch unavailable")
    try:
        result = email_writer.fetch(file_id)
    except EmailDocWriteError as exc:
        if exc.code == "google_404":
            try:
                state = email_writer.status(file_id)
            except EmailDocWriteError:
                state = "inaccessible"
            if state in {"deleted", "trashed"}:
                from src.config import get_settings
                from src.email_submissions import EmailSubmissions

                EmailSubmissions(storage, None, None, get_settings(), writer=email_writer).remove(
                    email_sub.submission_id, actor="source-removed"
                )
            else:
                storage.change_email_submission(
                    email_sub,
                    {"persistence_status": "inaccessible", "last_error": "owner_inaccessible"},
                    actor="email-owner-fetch",
                )
        elif exc.code == "unexpected_acl":
            now = datetime.now(timezone.utc)
            storage.fence_email_submission_grants(
                email_sub.submission_id,
                allowed_person_id=(
                    email_sub.submitter_person_id if email_sub.submitter_share_active else None
                ),
                allowed_team_ids=set(email_sub.audience_team_ids),
                actor="email-owner-fetch",
            )
            latest = storage.get_email_submission(email_sub.submission_id) or email_sub
            if not latest.removed_at:
                storage.change_email_submission(
                    latest,
                    {
                        "sharing_sync_pending": True,
                        "next_reconcile_at": now,
                        "last_error": "unexpected_drive_acl",
                    },
                    actor="email-owner-fetch",
                    now=now,
                )
        raise FetchError("email owner fetch failed") from None

    if result.permissions is None:
        raise FetchError("connector omitted Google source ACL")
    from src.email_submissions import check_email_doc_fetch_permissions

    _, has_unexpected, filtered_permissions = check_email_doc_fetch_permissions(
        email_sub,
        result.permissions,
        directory=directory,
        identity_cache=identity_cache,
    )
    now = datetime.now(timezone.utc)
    if has_unexpected:
        storage.fence_email_submission_grants(
            email_sub.submission_id,
            allowed_person_id=(
                email_sub.submitter_person_id if email_sub.submitter_share_active else None
            ),
            allowed_team_ids=set(email_sub.audience_team_ids),
            actor="email-owner-fetch",
        )
        latest = storage.get_email_submission(email_sub.submission_id) or email_sub
        if not latest.removed_at:
            storage.change_email_submission(
                latest,
                {
                    "sharing_sync_pending": True,
                    "next_reconcile_at": now,
                    "last_error": "unexpected_drive_acl",
                },
                actor="email-owner-fetch",
                now=now,
            )
        raise FetchError("email submission Drive ACL exceeds recorded audience")

    latest = storage.get_email_submission(email_sub.submission_id) or email_sub
    if not latest.removed_at and latest.persistence_status == "inaccessible":
        patch: dict[str, object] = {"persistence_status": "saved"}
        if latest.last_error == "owner_inaccessible":
            patch["last_error"] = None
        storage.change_email_submission(
            latest,
            patch,
            actor="email-owner-fetch",
            now=now,
        )
    return result.model_copy(update={"permissions": filtered_permissions})
