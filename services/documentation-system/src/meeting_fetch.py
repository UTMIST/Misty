"""Select the owning writer for meeting and archived-email Docs in every catalog refresh path."""

from datetime import datetime, timezone

from contracts.directory import DirectoryUnavailable
from contracts.email import EmailDocWriteError
from contracts.fetcher import FetchError
from contracts.meeting import WriterError
from src.google_identity import google_file_id
from src.source_access import SourceAccessUnavailable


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

    # Revalidate that the verified personal email still belongs to the submitter
    # and resolve current verified group emails for recorded audience teams.
    effective_sub = email_sub
    current_group_by_team: dict = {}
    try:
        if directory is not None and email_sub.submitter_share_active:
            still_owns_email = (
                directory.is_person_active(email_sub.submitter_person_id)
                and directory.get_person_id_by_verified_email(email_sub.verified_sender_email)
                == email_sub.submitter_person_id
            )
            if not still_owns_email:
                effective_sub = email_sub.model_copy(update={"submitter_share_active": False})
        if directory is not None and effective_sub.audience_team_ids:
            resolved_teams = directory.resolve_teams_for_sharing(effective_sub.audience_team_ids)
            for tid in effective_sub.audience_team_ids:
                target = resolved_teams.get(tid)
                if (
                    target is not None
                    and target.active
                    and target.synced_group_email
                    and directory.get_team_id_by_synced_google_group(target.synced_group_email)
                    == tid
                ):
                    current_group_by_team[tid] = target.synced_group_email
    except DirectoryUnavailable as exc:
        raise SourceAccessUnavailable(
            "directory unavailable during email source ACL check"
        ) from exc

    verified_perm_principals: dict[str, str] = {}
    if effective_sub.doc_id is not None:
        for grant in storage.list_grants(effective_sub.doc_id):
            if (
                grant.origin != "google_drive"
                or not grant.source_permission_id
                or not grant.source_principal
            ):
                continue
            grant_principal = grant.source_principal.strip().lower()
            if (
                effective_sub.submitter_share_active
                and grant.grantee_type == "person"
                and grant.grantee_id == effective_sub.submitter_person_id
                and grant_principal == effective_sub.verified_sender_email.strip().lower()
            ):
                verified_perm_principals[grant.source_permission_id] = (
                    effective_sub.verified_sender_email
                )
            elif (
                grant.grantee_type == "team"
                and grant.grantee_id in current_group_by_team
                and grant_principal == current_group_by_team[grant.grantee_id].strip().lower()
            ):
                verified_perm_principals[grant.source_permission_id] = current_group_by_team[
                    grant.grantee_id
                ]

    allowed_grants, has_unexpected, filtered_permissions = check_email_doc_fetch_permissions(
        effective_sub,
        result.permissions,
        directory=directory,
        identity_cache=identity_cache,
        verified_perm_principals=verified_perm_principals,
    )
    now = datetime.now(timezone.utc)
    if has_unexpected:
        storage.fence_email_submission_grants(
            email_sub.submission_id,
            allowed_person_id=(
                effective_sub.submitter_person_id if effective_sub.submitter_share_active else None
            ),
            allowed_team_ids=set(current_group_by_team)
            if directory is not None
            else set(effective_sub.audience_team_ids),
            actor="email-owner-fetch",
        )
        latest = storage.get_email_submission(email_sub.submission_id) or email_sub
        if not latest.removed_at:
            patch_drift: dict[str, object] = {
                "sharing_sync_pending": True,
                "next_reconcile_at": now,
                "last_error": "unexpected_drive_acl",
            }
            if effective_sub.submitter_share_active != latest.submitter_share_active:
                patch_drift["submitter_share_active"] = effective_sub.submitter_share_active
            storage.change_email_submission(
                latest,
                patch_drift,
                actor="email-owner-fetch",
                now=now,
            )
        raise FetchError("email submission Drive ACL exceeds recorded audience")

    # Compare observed grants against requested audience in both directions:
    # if a requested submitter or team reader disappeared from Drive or lost its
    # synced group, mark sharing_sync_pending so status never reports unconfirmed
    # access and reconcile repairs it.
    expected_team_ids = set(effective_sub.audience_team_ids)
    granted_team_ids = {g.grantee_id for g in allowed_grants if g.grantee_type == "team"}
    missing_team = not expected_team_ids.issubset(granted_team_ids)
    missing_submitter = effective_sub.submitter_share_active and not any(
        g.grantee_type == "person" and g.grantee_id == effective_sub.submitter_person_id
        for g in allowed_grants
    )

    authorized_version = email_sub.version
    patch: dict[str, object] = {}
    if not email_sub.removed_at and email_sub.persistence_status == "inaccessible":
        patch["persistence_status"] = "saved"
        if email_sub.last_error == "owner_inaccessible":
            patch["last_error"] = None
    if (
        not email_sub.removed_at
        and effective_sub.submitter_share_active != email_sub.submitter_share_active
    ):
        patch["submitter_share_active"] = effective_sub.submitter_share_active
    if not email_sub.removed_at and (missing_team or missing_submitter):
        patch["sharing_sync_pending"] = True
        patch["next_reconcile_at"] = now
    if patch:
        updated = storage.change_email_submission(
            email_sub,
            patch,
            actor="email-owner-fetch",
            now=now,
        )
        if updated is not None:
            authorized_version = updated.version
    return result.model_copy(
        update={
            "permissions": filtered_permissions,
            "email_submission_id": email_sub.submission_id,
            "email_submission_version": authorized_version,
            "authorized_grants": allowed_grants,
        }
    )
