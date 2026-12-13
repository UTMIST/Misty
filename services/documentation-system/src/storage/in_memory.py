from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from math import sqrt
from threading import Lock, RLock
from uuid import UUID, uuid4

from contracts.retrieval import ChunkCitation, QueryEmbedding, SearchHit
from contracts.storage import (
    DuplicateDocId,
    ExistingGoogleDoc,
    PurgedDocument,
    StaleEmailSubmission,
)
from contracts.types import (
    ApiKey,
    Doc,
    DocChunk,
    DocContentMeta,
    DocGrant,
    DocIndexState,
    IndexCoverage,
    IndexModelCoverage,
    Source,
    SourceGrant,
)
from contracts.vocabulary import (
    BuildVocabularySnapshot,
    VocabularyChunk,
    VocabularyRunBusy,
    VocabularySnapshot,
    VocabularySnapshotIncomplete,
)
from contracts.visibility import ActorContext, SEE_ALL, doc_visible
from src.content import content_hash
from src.google_identity import google_file_id
from src.retrieval import candidate_limit, fuse, keyword_density, validate_search
from src.storage.chunks import validate_chunks_for_content, validate_doc_chunks
from contracts.email import EmailInboxState, EmailSubmission
from contracts.meeting import MeetingRecord
from src.storage.email import changed_email_submission, email_catalog_values
from src.storage.meeting import changed, catalog_values


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InMemoryStorageAdapter:
    """In-process adapter for tests. Not thread-safe, not persistent. Enforces
    the same invariants as Postgres (dedup by url_normalized, tag uniqueness)."""

    def is_ready(self) -> bool:
        return True

    def __init__(self, seed_sources: list[Source] | None = None) -> None:
        self._doc_creation_lock = RLock()
        self._docs: dict[UUID, Doc] = {}
        self._tags: dict[UUID, set[str]] = {}
        self._sources: dict[str, Source] = {s.id: s for s in (seed_sources or [])}
        self._api_keys: dict[UUID, ApiKey] = {}
        self._api_key_hashes: dict[UUID, str] = {}
        self._grants: dict[UUID, list[DocGrant]] = {}
        # doc_id -> (content_text, content_hash, fetched_at)
        self._content: dict[UUID, tuple[str, str, datetime | None]] = {}
        # doc_id -> embedding_model -> that model's complete set, by ordinal
        self._chunks: dict[UUID, dict[str, list[DocChunk]]] = {}
        self._source_refresh_lock = Lock()
        self._source_refresh_run: UUID | None = None
        self._email_poll_lock = Lock()
        self._email_poll_run: UUID | None = None
        self._email_lock = RLock()
        self._email_inbox_states: dict[str, EmailInboxState] = {}
        self._email_processed: dict[tuple[str, str], tuple[str, datetime, UUID | None]] = {}
        self._email_submissions: dict[UUID, EmailSubmission] = {}
        self._email_outbound_sends: list[tuple[UUID, datetime]] = []
        self._meeting_lock = Lock()
        self._meetings: dict[UUID, MeetingRecord] = {}

        self._vocabulary_lock = Lock()
        self._vocabulary_runs: dict[date, VocabularySnapshot] = {}

    def record_vocabulary_week(
        self, week: date, model: str, build: BuildVocabularySnapshot
    ) -> VocabularySnapshot | None:
        if not self._vocabulary_lock.acquire(blocking=False):
            raise VocabularyRunBusy
        try:
            previous_week = max(self._vocabulary_runs, default=None)
            if previous_week is not None and previous_week >= week:
                return None
            previous_keys = (
                {row.key for row in self._vocabulary_runs[previous_week].candidates}
                if previous_week is not None
                else set()
            )
            # Writers replace each document's mapping; a shallow copy fixes the snapshot.
            stored = self._chunks.copy()
            if any(model not in models for models in stored.values()):
                raise VocabularySnapshotIncomplete
            chunks = sorted(
                (
                    VocabularyChunk(
                        doc_id,
                        chunk.ordinal,
                        chunk.start_offset,
                        chunk.end_offset,
                        chunk.chunk_text,
                    )
                    for doc_id, models in stored.items()
                    for chunk in models.get(model, ())
                ),
                key=lambda row: (row.doc_id, row.start, row.ordinal),
            )
            snapshot = build(chunks, previous_keys)
            self._vocabulary_runs[week] = snapshot.model_copy(deep=True)
            return snapshot
        finally:
            self._vocabulary_lock.release()

    def put_meeting(self, record):
        with self._meeting_lock:
            existing = self._meetings.get(record.meeting_id)
            if existing:
                if existing.payload_hash != record.payload_hash:
                    raise ValueError("meeting payload conflict")
                return existing.model_copy(deep=True), False
            self._meetings[record.meeting_id] = record.model_copy(deep=True)
            return record.model_copy(deep=True), True

    def get_meeting(self, meeting_id):
        record = self._meetings.get(meeting_id)
        return record.model_copy(deep=True) if record else None

    def get_meeting_by_google_id(self, document_id):
        return next(
            (
                r.model_copy(deep=True)
                for r in self._meetings.values()
                if r.google_document_id == document_id
                or document_id in r.removed_google_document_ids
            ),
            None,
        )

    def list_meetings(self):
        return sorted(
            (r.model_copy(deep=True) for r in self._meetings.values()),
            key=lambda r: (r.created_at, r.meeting_id),
        )

    def change_meeting(self, record, values, *, actor, live_at=None):
        with self._meeting_lock:
            current = self._meetings.get(record.meeting_id)
            if current is None or current.version != record.version:
                return None
            if live_at is not None and (
                current.removed_at
                or not current.create_lease_until
                or current.create_lease_until <= live_at
                or current.create_attempt_id != record.create_attempt_id
            ):
                return None
            updated = changed(current, values, actor)
            if updated.google_document_id and any(
                r.meeting_id != updated.meeting_id
                and r.google_document_id == updated.google_document_id
                for r in self._meetings.values()
            ):
                raise ValueError("Google document already linked")
            self._meetings[record.meeting_id] = updated
            return updated.model_copy(deep=True)

    def catalog_meeting(self, record, result, grants, *, expires_at, actor):
        with self._meeting_lock, self._doc_creation_lock:
            current = self._meetings.get(record.meeting_id)
            if (
                not current
                or current.version != record.version
                or current.removed_at
                or not current.google_document_id
            ):
                return False
            values, body, digest, now = catalog_values(current, result, actor)
            doc_id = values.pop("id")
            existing = self.get_doc_by_google_file_id(current.google_document_id)
            if existing:
                if existing.purged_at or not existing.active:
                    raise ValueError("meeting catalog identity retired")
                doc_id = existing.id
                values.update(created_at=existing.created_at, created_by=existing.created_by)
            self._docs[doc_id] = Doc(id=doc_id, **values)
            self._tags[doc_id] = {"meeting"}
            self._grants[doc_id] = []
            self._content.pop(doc_id, None)
            self._chunks.pop(doc_id, None)
            if body:
                self.upsert_doc_content(
                    doc_id, content_text=body, content_hash=digest, fetched_at=now
                )
            self.replace_source_grants(
                doc_id,
                origin="google_drive",
                grants=grants,
                synced_at=now,
                expires_at=expires_at,
                actor=actor,
            )
            self._meetings[current.meeting_id] = changed(
                current,
                {
                    "doc_id": doc_id,
                    "persistence_status": "saved",
                    "index_pending": True,
                    "last_error": None,
                },
                actor,
            )
            return True

    def purge_meeting_catalog(self, meeting_id, google_document_ids, *, actor):
        with self._meeting_lock, self._doc_creation_lock:
            current = self._meetings.get(meeting_id)
            if current is None or not current.removed_at:
                raise ValueError("meeting removal marker required")
            identities = (
                set(current.removed_google_document_ids)
                | set(google_document_ids)
                | set(current.google_deletions)
            )
            if current.google_document_id:
                identities.add(current.google_document_id)
            for doc in list(self._docs.values()):
                if doc.id == current.doc_id or google_file_id(doc.url_normalized) in identities:
                    self.purge_doc(doc.id, actor=actor)
            if identities != set(current.removed_google_document_ids):
                current = changed(
                    current, {"removed_google_document_ids": sorted(identities)}, actor
                )
                self._meetings[meeting_id] = current
            return current.model_copy(deep=True)

    def purge_doc(self, doc_id, *, actor):
        doc = self._docs.get(doc_id)
        if doc is None:
            return False
        self._docs[doc_id] = doc.model_copy(
            update={
                "title": None,
                "description": None,
                "content_snapshot": None,
                "owning_team_id": None,
                "owning_team_label": None,
                "owning_person_id": None,
                "owning_person_label": None,
                "active": False,
                "purged_at": doc.purged_at or _now(),
                "updated_at": _now(),
                "updated_by": actor,
            }
        )
        self._content.pop(doc_id, None)
        self._chunks.pop(doc_id, None)
        self._grants.pop(doc_id, None)
        self._tags.pop(doc_id, None)
        return True

    def acquire_source_refresh_run(self, run_id: UUID, *, actor: str) -> bool:
        with self._source_refresh_lock:
            if self._source_refresh_run is not None:
                return False
            self._source_refresh_run = run_id
            return True

    def release_source_refresh_run(self, run_id: UUID) -> bool:
        with self._source_refresh_lock:
            if self._source_refresh_run != run_id:
                return False
            self._source_refresh_run = None
            return True

    def acquire_email_poll_run(self, run_id: UUID, *, actor: str) -> bool:
        with self._email_poll_lock:
            if self._email_poll_run is not None:
                return False
            self._email_poll_run = run_id
            return True

    def release_email_poll_run(self, run_id: UUID) -> bool:
        with self._email_poll_lock:
            if self._email_poll_run != run_id:
                return False
            self._email_poll_run = None
            return True

    def get_email_inbox_state(self, mailbox_identity: str) -> EmailInboxState | None:
        with self._email_lock:
            state = self._email_inbox_states.get(mailbox_identity)
            return state.model_copy(deep=True) if state is not None else None

    def save_email_inbox_state(self, state: EmailInboxState, *, actor: str) -> None:
        with self._email_lock:
            self._email_inbox_states[state.mailbox_identity] = state.model_copy(deep=True)

    def get_email_inbox_watermark(self, mailbox_identity: str) -> datetime | None:
        with self._email_lock:
            state = self._email_inbox_states.get(mailbox_identity)
            return state.watermark_at if state is not None else None

    def set_email_inbox_watermark(
        self, mailbox_identity: str, watermark_at: datetime, *, actor: str
    ) -> None:
        with self._email_lock:
            existing = self._email_inbox_states.get(mailbox_identity)
            if existing is None:
                self._email_inbox_states[mailbox_identity] = EmailInboxState(
                    mailbox_identity=mailbox_identity,
                    watermark_at=watermark_at,
                )
            else:
                self._email_inbox_states[mailbox_identity] = existing.model_copy(
                    update={"watermark_at": watermark_at}
                )

    def is_email_message_processed(self, mailbox_identity: str, gmail_message_id: str) -> bool:
        with self._email_lock:
            return (mailbox_identity, gmail_message_id) in self._email_processed

    def record_processed_email_message(
        self,
        mailbox_identity: str,
        gmail_message_id: str,
        *,
        outcome: str,
        processed_at: datetime,
        submission_id: UUID | None = None,
    ) -> bool:
        with self._email_lock:
            key = (mailbox_identity, gmail_message_id)
            if key in self._email_processed:
                return False
            self._email_processed[key] = (outcome, processed_at, submission_id)
            return True

    def put_email_submission(self, submission: EmailSubmission) -> tuple[EmailSubmission, bool]:
        with self._email_lock:
            for existing in self._email_submissions.values():
                if (
                    existing.mailbox_identity == submission.mailbox_identity
                    and existing.gmail_message_id == submission.gmail_message_id
                ):
                    return existing.model_copy(deep=True), False
                if (
                    submission.outer_message_id is not None
                    and existing.mailbox_identity == submission.mailbox_identity
                    and existing.submitter_person_id == submission.submitter_person_id
                    and existing.outer_message_id == submission.outer_message_id
                ):
                    return existing.model_copy(deep=True), False
            if submission.submission_id in self._email_submissions:
                raise ValueError("email submission_id already exists")
            stored = submission.model_copy(deep=True)
            self._email_submissions[stored.submission_id] = stored
            return stored.model_copy(deep=True), True

    def get_email_submission(self, submission_id: UUID) -> EmailSubmission | None:
        with self._email_lock:
            found = self._email_submissions.get(submission_id)
            return found.model_copy(deep=True) if found else None

    def get_email_submission_by_google_id(self, document_id: str) -> EmailSubmission | None:
        with self._email_lock:
            return next(
                (
                    s.model_copy(deep=True)
                    for s in self._email_submissions.values()
                    if s.google_document_id == document_id
                    or document_id in s.removed_google_document_ids
                ),
                None,
            )

    def list_email_submissions(
        self,
        *,
        submitter_person_id: UUID | None = None,
        status: str | None = None,
        receipt_status: str | None = None,
    ) -> list[EmailSubmission]:
        with self._email_lock:
            items = [
                s.model_copy(deep=True)
                for s in self._email_submissions.values()
                if (submitter_person_id is None or s.submitter_person_id == submitter_person_id)
                and (status is None or s.status == status)
                and (receipt_status is None or s.receipt_status == receipt_status)
            ]
        return sorted(items, key=lambda s: (s.created_at, s.submission_id))

    def list_due_email_submission_ids(self, *, now: datetime, limit: int) -> list[UUID]:
        if limit <= 0:
            return []

        def _due(sub: EmailSubmission) -> bool:
            if sub.next_attempt_at is not None and sub.next_attempt_at > now:
                return False
            receipt_due = sub.receipt_status in {"pending", "uncertain"} or (
                sub.receipt_status == "sending"
                and (sub.receipt_lease_until is None or sub.receipt_lease_until <= now)
            )
            failure_due = sub.failure_notice_status in {"pending", "uncertain"} or (
                sub.failure_notice_status == "sending"
                and (
                    sub.failure_notice_lease_until is None or sub.failure_notice_lease_until <= now
                )
            )
            return receipt_due or failure_due

        with self._email_lock:
            due = [s for s in self._email_submissions.values() if _due(s)]
        due.sort(key=lambda s: (s.created_at, s.submission_id))
        return [s.submission_id for s in due[:limit]]

    def list_due_email_pipeline_ids(
        self,
        *,
        now: datetime,
        failed_payload_days: int,
        retention_days: int,
        limit: int,
    ) -> list[UUID]:
        if limit <= 0:
            return []
        terminal = {"not_applicable", "failed", "inaccessible", "removing", "removed"}
        due_rows: list[tuple[datetime, UUID]] = []
        with self._email_lock:
            for sub in self._email_submissions.values():
                if sub.status == "rejected_oversize":
                    continue
                if sub.create_lease_until is not None and sub.create_lease_until > now:
                    continue
                times: list[datetime] = []
                if sub.persistence_status not in terminal and (
                    sub.persistence_status != "saved" or sub.index_pending
                ):
                    times.append(sub.next_attempt_at or sub.created_at)
                if sub.sharing_sync_pending:
                    times.append(sub.next_reconcile_at or sub.updated_at)
                if sub.next_reconcile_at is not None:
                    times.append(sub.next_reconcile_at)
                if sub.persistence_status == "removing" or (
                    sub.removed_at is not None and "pending" in sub.google_deletions.values()
                ):
                    times.append(sub.next_reconcile_at or sub.removed_at or sub.created_at)
                if sub.removed_at is None:
                    times.append(sub.received_at + timedelta(days=retention_days))
                if sub.persistence_status == "failed" and sub.pending_payload is not None:
                    times.append(
                        (sub.failed_at or sub.created_at) + timedelta(days=failed_payload_days)
                    )
                if times and min(times) <= now:
                    due_rows.append((min(times), sub.submission_id))
        due_rows.sort(key=lambda pair: (pair[0], pair[1]))
        return [sid for _, sid in due_rows[:limit]]

    def _fence_email_grants_locked(
        self,
        sub: EmailSubmission,
        *,
        allowed_person_id: UUID | None,
        allowed_team_ids: set[UUID],
        actor: str,
    ) -> None:
        target_doc_ids: set[UUID] = set()
        if sub.doc_id is not None and sub.doc_id in self._docs:
            target_doc_ids.add(sub.doc_id)
        if sub.google_document_id:
            found = self.get_doc_by_google_file_id(sub.google_document_id)
            if found is not None:
                target_doc_ids.add(found.id)
        for doc_id in target_doc_ids:
            current_grants = self._grants.get(doc_id, [])
            kept = [
                g
                for g in current_grants
                if g.origin != "google_drive"
                or (
                    g.grantee_type == "person"
                    and allowed_person_id is not None
                    and g.grantee_id == allowed_person_id
                )
                or (g.grantee_type == "team" and g.grantee_id in allowed_team_ids)
            ]
            self._grants[doc_id] = kept
            if not any(g.origin == "google_drive" for g in kept):
                doc = self._docs.get(doc_id)
                if doc is not None and doc.content_snapshot is not None:
                    self._docs[doc_id] = doc.model_copy(
                        update={
                            "content_snapshot": None,
                            "updated_at": _now(),
                            "updated_by": actor,
                        }
                    )
                self._content.pop(doc_id, None)
                self._chunks.pop(doc_id, None)

    def fence_email_submission_grants(
        self,
        submission_id: UUID,
        *,
        allowed_person_id: UUID | None,
        allowed_team_ids: set[UUID],
        actor: str,
    ) -> None:
        with self._doc_creation_lock, self._email_lock:
            sub = self._email_submissions.get(submission_id)
            if sub is None:
                return
            self._fence_email_grants_locked(
                sub,
                allowed_person_id=allowed_person_id,
                allowed_team_ids=allowed_team_ids,
                actor=actor,
            )

    def stage_email_sharing_update(
        self,
        submission: EmailSubmission,
        values: dict,
        *,
        allowed_person_id: UUID | None,
        allowed_team_ids: set[UUID],
        actor: str,
        now: datetime | None = None,
    ) -> EmailSubmission | None:
        with self._doc_creation_lock, self._email_lock:
            current = self._email_submissions.get(submission.submission_id)
            if current is None or current.version != submission.version or current.removed_at:
                return None
            updated = changed_email_submission(current, values, actor, now=now)
            self._email_submissions[submission.submission_id] = updated
            self._fence_email_grants_locked(
                updated,
                allowed_person_id=allowed_person_id,
                allowed_team_ids=allowed_team_ids,
                actor=actor,
            )
            return updated.model_copy(deep=True)

    def change_email_submission(
        self,
        submission: EmailSubmission,
        values: dict,
        *,
        actor: str,
        now: datetime | None = None,
        live_at: datetime | None = None,
    ) -> EmailSubmission | None:
        with self._email_lock:
            current = self._email_submissions.get(submission.submission_id)
            if current is None or current.version != submission.version:
                return None
            if live_at is not None and (
                current.removed_at
                or not current.create_lease_until
                or current.create_lease_until <= live_at
                or current.create_attempt_id != submission.create_attempt_id
            ):
                return None
            updated = changed_email_submission(current, values, actor, now=now)
            if updated.google_document_id and any(
                s.submission_id != updated.submission_id
                and s.google_document_id == updated.google_document_id
                for s in self._email_submissions.values()
            ):
                raise ValueError("Google document already linked")
            self._email_submissions[submission.submission_id] = updated
            return updated.model_copy(deep=True)

    def catalog_email_submission(
        self,
        submission: EmailSubmission,
        result,
        grants,
        *,
        expires_at: datetime,
        actor: str,
        sharing_sync_pending: bool = False,
    ) -> bool:
        with self._doc_creation_lock, self._email_lock:
            current = self._email_submissions.get(submission.submission_id)
            if (
                not current
                or current.version != submission.version
                or current.removed_at
                or not current.google_document_id
            ):
                return False
            values, body, digest, now = email_catalog_values(current, result, actor)
            doc_id = values.pop("id")
            existing = self.get_doc_by_google_file_id(current.google_document_id)
            if existing:
                if existing.purged_at or not existing.active:
                    raise ValueError("email catalog identity retired")
                doc_id = existing.id
                values.update(created_at=existing.created_at, created_by=existing.created_by)
            if not grants:
                values["content_snapshot"] = None
            self._docs[doc_id] = Doc(id=doc_id, **values)
            self._tags[doc_id] = {"email"}
            self._grants[doc_id] = []
            if body and grants:
                self.upsert_doc_content(
                    doc_id, content_text=body, content_hash=digest, fetched_at=now
                )
            else:
                self._content.pop(doc_id, None)
                self._chunks.pop(doc_id, None)
            self.replace_source_grants(
                doc_id,
                origin="google_drive",
                grants=grants,
                synced_at=now,
                expires_at=expires_at,
                actor=actor,
            )
            self._email_submissions[current.submission_id] = changed_email_submission(
                current,
                {
                    "doc_id": doc_id,
                    "persistence_status": "saved",
                    "index_pending": bool(body and grants),
                    "sharing_sync_pending": sharing_sync_pending,
                    "last_error": None,
                },
                actor,
                now=now,
            )
            return True

    def purge_email_submission_catalog(
        self, submission_id: UUID, google_document_ids: list[str], *, actor: str
    ) -> EmailSubmission:
        with self._doc_creation_lock, self._email_lock:
            current = self._email_submissions.get(submission_id)
            if current is None or not current.removed_at:
                raise ValueError("email removal marker required")
            identities = (
                set(current.removed_google_document_ids)
                | set(google_document_ids)
                | set(current.google_deletions)
            )
            if current.google_document_id:
                identities.add(current.google_document_id)
            for doc in list(self._docs.values()):
                if doc.id == current.doc_id or google_file_id(doc.url_normalized) in identities:
                    self.purge_doc(doc.id, actor=actor)
            if identities != set(current.removed_google_document_ids):
                current = changed_email_submission(
                    current,
                    {"removed_google_document_ids": sorted(identities)},
                    actor,
                )
                self._email_submissions[submission_id] = current
            return current.model_copy(deep=True)

    def reserve_email_outbound_send(
        self,
        *,
        person_id: UUID,
        now: datetime,
        member_hourly_limit: int,
        global_hourly_limit: int,
    ) -> bool:
        cutoff = now - timedelta(hours=1)
        with self._email_lock:
            recent = [(pid, ts) for pid, ts in self._email_outbound_sends if ts > cutoff]
            member_count = sum(1 for pid, _ in recent if pid == person_id)
            if len(recent) >= global_hourly_limit or member_count >= member_hourly_limit:
                return False
            self._email_outbound_sends.append((person_id, now))
            return True

    def prune_expired_email_records(
        self,
        *,
        now: datetime,
        failed_payload_days: int,
        retention_days: int,
        actor: str,
    ) -> int:
        payload_cutoff = now - timedelta(days=failed_payload_days)
        retention_cutoff = now - timedelta(days=retention_days)
        send_cutoff = now - timedelta(hours=24)
        cleaned = 0
        with self._email_lock:
            for sid, sub in list(self._email_submissions.items()):
                has_known_google_ids = bool(
                    sub.google_document_id
                    or sub.removed_google_document_ids
                    or sub.google_deletions
                )
                has_pending_deletions = "pending" in sub.google_deletions.values()
                if sub.created_at <= retention_cutoff:
                    can_delete_completely = (
                        not has_known_google_ids
                        and not has_pending_deletions
                        and (
                            (
                                sub.persistence_status in {"not_applicable", "pending", "failed"}
                                and sub.create_attempt_id is None
                            )
                            or sub.persistence_status == "removed"
                        )
                    )
                    if can_delete_completely:
                        del self._email_submissions[sid]
                        cleaned += 1
                        continue
                    can_tombstone = (
                        sub.persistence_status == "removed"
                        and has_known_google_ids
                        and not has_pending_deletions
                        and (sub.google_document_id is None or sub.google_deleted_at is not None)
                        and (
                            sub.verified_sender_email != "redacted@invalid"
                            or sub.outer_message_id is not None
                            or sub.subject is not None
                            or sub.submitter_label is not None
                            or sub.pending_payload is not None
                            or sub.doc_url is not None
                            or sub.next_reconcile_at is not None
                            or sub.next_attempt_at is not None
                        )
                    )
                    if can_tombstone:
                        self._email_submissions[sid] = changed_email_submission(
                            sub,
                            {
                                "verified_sender_email": "redacted@invalid",
                                "outer_message_id": None,
                                "subject": None,
                                "submitter_label": None,
                                "pending_payload": None,
                                "doc_url": None,
                                "sharing_sync_pending": False,
                                "next_attempt_at": None,
                                "next_reconcile_at": None,
                            },
                            actor,
                            now=now,
                        )
                        cleaned += 1
                        continue
                if (
                    sub.pending_payload is not None
                    and sub.failed_at is not None
                    and sub.failed_at <= payload_cutoff
                    and (sub.status == "failed" or sub.persistence_status == "failed")
                ):
                    self._email_submissions[sid] = changed_email_submission(
                        sub, {"pending_payload": None}, actor, now=now
                    )
                    cleaned += 1
            for key, (outcome, pat, ref_sid) in list(self._email_processed.items()):
                if pat <= retention_cutoff:
                    del self._email_processed[key]
                elif ref_sid is not None and ref_sid not in self._email_submissions:
                    self._email_processed[key] = (outcome, pat, None)
            self._email_outbound_sends = [
                (pid, ts) for pid, ts in self._email_outbound_sends if ts > send_cutoff
            ]
        return cleaned

    def _hydrate(self, doc: Doc) -> Doc:
        data = doc.model_dump()
        data["tags"] = sorted(self._tags.get(doc.id, set()))
        return Doc(**data)

    def _grant_pairs(
        self, doc_id: UUID, at: datetime | None = None
    ) -> list[tuple[str, UUID | None, str]]:
        now = at or _now()
        return [
            (grant.grantee_type, grant.grantee_id, grant.origin)
            for grant in self._grants.get(doc_id, [])
            if grant.origin == "manual" or grant.expires_at is not None and grant.expires_at > now
        ]

    def _visible(self, doc: Doc, visibility: ActorContext, at: datetime | None = None) -> bool:
        return doc_visible(
            visibility,
            owning_person_id=doc.owning_person_id,
            owning_team_id=doc.owning_team_id,
            grants=self._grant_pairs(doc.id, at),
        )

    def search_chunks(
        self, *, query, embedding, visibility, k, min_cosine, coverage=None
    ) -> list[SearchHit]:
        embedding: QueryEmbedding = validate_search(query, embedding, visibility, k, min_cosine)
        query_norm = sqrt(sum(v * v for v in embedding.vector))
        vector, keyword = [], []
        status = "complete"
        at = _now()
        for doc in list(self._docs.values()):
            if not doc.active or not self._visible(doc, visibility, at):
                continue
            chunks = self._chunks.get(doc.id, {}).get(embedding.model, [])
            if coverage is not None and status != "incomplete":
                content = self._content.get(doc.id)
                current = chunks[0] if chunks else None
                if content is None:
                    if current or self._sources[doc.source_id].content_fetch_enabled:
                        status = "unverified"
                elif not current:
                    if content[0].strip():
                        status = "incomplete"
                elif (
                    current.dimensions != embedding.dimensions
                    or current.source_content_hash != content[1]
                    or not content[0].strip()
                ):
                    status = "incomplete"
                elif current.source_title_hash is None:
                    status = "unverified"
                elif current.source_title_hash != content_hash(doc.title or ""):
                    status = "incomplete"
            for chunk in chunks:
                if (
                    chunk.embedding_model != embedding.model
                    or chunk.dimensions != embedding.dimensions
                ):
                    continue
                hit = SearchHit(
                    doc_id=doc.id,
                    title=doc.title,
                    url=doc.url,
                    source_id=doc.source_id,
                    text=chunk.chunk_text,
                    chunk=ChunkCitation(
                        **chunk.model_dump(include=set(ChunkCitation.model_fields))
                    ),
                    score=0,
                )
                norm = sqrt(sum(v * v for v in chunk.embedding))
                if norm:
                    cosine = sum(a * b for a, b in zip(embedding.vector, chunk.embedding)) / (
                        query_norm * norm
                    )
                    cosine = round(max(-1.0, min(1.0, cosine)), 6)
                    if cosine >= min_cosine:
                        vector.append((cosine, hit))
                density = keyword_density(chunk.chunk_text, query)
                if density:
                    keyword.append((density, hit))
        limit = candidate_limit(k)

        def ranked(branch):
            branch.sort(key=lambda pair: (-pair[0], pair[1].doc_id, pair[1].chunk.ordinal))
            return [hit for _, hit in branch[:limit]]

        hits = fuse(ranked(vector), ranked(keyword), k)
        if coverage is not None:
            coverage.status = status
        return hits

    # --- Docs ---

    def create_doc(
        self,
        *,
        url,
        url_normalized,
        source_id,
        title,
        description,
        owning_team_id,
        owning_team_label,
        owning_person_id,
        owning_person_label,
        content_snapshot,
        fetched_at,
        tags,
        actor,
        skip_existing_google=False,
        doc_id=None,
    ) -> Doc:
        file_id = google_file_id(url_normalized)
        if skip_existing_google and file_id is None:
            raise ValueError("Google identity required for discovery insertion")
        with self._doc_creation_lock:
            existing = (
                self.get_doc_by_google_file_id(file_id)
                if file_id
                else self.get_doc_by_normalized_url(url_normalized)
            )
            if existing is not None and existing.purged_at:
                raise PurgedDocument("document was permanently purged")
            if file_id:
                meeting = self.get_meeting_by_google_id(file_id)
                if meeting and meeting.removed_at:
                    raise PurgedDocument("meeting was permanently removed")
                email_sub = self.get_email_submission_by_google_id(file_id)
                if email_sub and email_sub.removed_at:
                    raise PurgedDocument("email submission was permanently removed")
            if skip_existing_google:
                existing = self.get_doc_by_google_file_id(file_id)
                if existing is not None:
                    raise ExistingGoogleDoc(existing)
            # Checked after the Google identity check so both adapters raise the same
            # error when a call would fail either way.
            if doc_id is not None and doc_id in self._docs:
                raise DuplicateDocId(doc_id)
            now = _now()
            doc = Doc(
                id=doc_id or uuid4(),
                url=url,
                url_normalized=url_normalized,
                source_id=source_id,
                title=title,
                description=description,
                owning_team_id=owning_team_id,
                owning_team_label=owning_team_label,
                owning_person_id=owning_person_id,
                owning_person_label=owning_person_label,
                content_snapshot=content_snapshot,
                fetched_at=fetched_at,
                source_access_synced_at=None,
                source_access_attempted_at=None,
                active=True,
                tags=[],
                created_at=now,
                updated_at=now,
                created_by=actor,
                updated_by=actor,
            )
            self._docs[doc.id] = doc
            self._tags[doc.id] = set(tags)
            return self._hydrate(doc)

    def get_doc(self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL) -> Doc | None:
        doc = self._docs.get(doc_id)
        if doc is None or not self._visible(doc, visibility):
            return None
        hydrated = self._hydrate(doc)
        return hydrated.model_copy(update={"grants": self.list_grants(doc_id)})

    def get_doc_by_normalized_url(self, url_normalized: str) -> Doc | None:
        # Canonical dedup rule (must match PostgresStorageAdapter and the
        # partial unique index on url_normalized WHERE active): among docs
        # sharing a url_normalized, prefer the active row, then break ties by
        # earliest created_at (id as a final deterministic tiebreak). Preferring
        # the active row is what stops a soft-removed older row from shadowing
        # the live one and causing re-ingest to spawn duplicate active docs
        # (bug #5).
        matches = [d for d in self._docs.values() if d.url_normalized == url_normalized]
        if not matches:
            return None
        winner = min(matches, key=lambda d: (not d.active, d.created_at, d.id))
        return self._hydrate(winner)

    def get_doc_by_google_file_id(self, file_id: str) -> Doc | None:
        matches = [d for d in self._docs.values() if google_file_id(d.url_normalized) == file_id]
        if not matches:
            return None
        return self._hydrate(min(matches, key=lambda d: (not d.active, d.created_at, d.id)))

    def list_docs(
        self,
        *,
        owning_team_id=None,
        owning_person_id=None,
        source_id=None,
        tag=None,
        has_content=None,
        active_only=True,
        visibility: ActorContext = SEE_ALL,
    ) -> list[Doc]:
        out = []
        for doc in self._docs.values():
            if active_only and not doc.active:
                continue
            if owning_team_id is not None and doc.owning_team_id != owning_team_id:
                continue
            if owning_person_id is not None and doc.owning_person_id != owning_person_id:
                continue
            if source_id is not None and doc.source_id != source_id:
                continue
            if tag is not None and tag not in self._tags.get(doc.id, set()):
                continue
            if has_content is not None and (doc.id in self._content) != has_content:
                continue
            if not self._visible(doc, visibility):
                continue
            # grants are intentionally omitted here (left as []) to avoid an
            # N+1 grant lookup per doc; only get_doc hydrates grants.
            out.append(self._hydrate(doc))
        return out

    def update_doc(self, doc_id: UUID, values: dict, *, actor: str) -> Doc | None:
        existing = self._docs.get(doc_id)
        if existing is None or existing.purged_at:
            return None
        data = existing.model_dump()
        data.update(values)
        data["updated_at"] = _now()
        data["updated_by"] = actor
        data["tags"] = []
        updated = Doc(**data)
        self._docs[doc_id] = updated
        return self._hydrate(updated)

    def add_tag(self, doc_id: UUID, tag: str) -> bool:
        if doc_id not in self._docs or self._docs[doc_id].purged_at:
            return False
        self._tags.setdefault(doc_id, set()).add(tag)
        return True

    def remove_tag(self, doc_id: UUID, tag: str) -> bool:
        tags = self._tags.get(doc_id)
        if not tags or tag not in tags:
            return False
        tags.discard(tag)
        return True

    def add_grant(self, doc_id, *, grantee_type, grantee_id, actor) -> bool:
        if doc_id not in self._docs or self._docs[doc_id].purged_at:
            return False
        rows = self._grants.setdefault(doc_id, [])
        if any(
            grant.origin == "manual"
            and grant.grantee_type == grantee_type
            and grant.grantee_id == grantee_id
            for grant in rows
        ):
            return True
        rows.append(
            DocGrant(
                grantee_type=grantee_type,
                grantee_id=grantee_id,
                grantee_label=None,
                created_at=_now(),
                created_by=actor,
            )
        )
        return True

    def remove_grant(self, doc_id, *, grantee_type, grantee_id) -> bool:
        rows = self._grants.get(doc_id, [])
        kept = [
            grant
            for grant in rows
            if not (
                grant.origin == "manual"
                and grant.grantee_type == grantee_type
                and grant.grantee_id == grantee_id
            )
        ]
        if len(kept) == len(rows):
            return False
        self._grants[doc_id] = kept
        return True

    def list_grants(self, doc_id) -> list[DocGrant]:
        return list(self._grants.get(doc_id, []))

    def replace_source_grants(
        self,
        doc_id: UUID,
        *,
        origin: str,
        grants: list[SourceGrant],
        synced_at: datetime,
        expires_at: datetime,
        actor: str,
        email_submission_id: UUID | None = None,
        expected_email_version: int | None = None,
    ) -> bool:
        with self._doc_creation_lock, self._email_lock:
            if email_submission_id is not None and expected_email_version is not None:
                sub = self._email_submissions.get(email_submission_id)
                if (
                    sub is None
                    or sub.removed_at is not None
                    or sub.version != expected_email_version
                ):
                    raise StaleEmailSubmission("email submission changed during refresh")
            existing = self._docs.get(doc_id)
            if existing is None or existing.purged_at:
                return False
            rows = [grant for grant in self._grants.get(doc_id, []) if grant.origin != origin]
            rows.extend(
                DocGrant(
                    grantee_type=grant.grantee_type,
                    grantee_id=grant.grantee_id,
                    grantee_label=None,
                    created_at=synced_at,
                    created_by=actor,
                    origin=origin,
                    source_permission_id=grant.source_permission_id,
                    source_principal=grant.source_principal,
                    source_role=grant.source_role,
                    source_inherited=grant.source_inherited,
                    source_inherited_from=grant.source_inherited_from,
                    source_expires_at=grant.source_expires_at,
                    expires_at=min(expires_at, grant.source_expires_at)
                    if grant.source_expires_at is not None
                    else expires_at,
                )
                for grant in grants
            )
            self._grants[doc_id] = rows
            data = existing.model_dump()
            data.update(
                source_access_synced_at=synced_at,
                source_access_attempted_at=synced_at,
                updated_at=synced_at,
                updated_by=actor,
                tags=[],
                grants=[],
            )
            self._docs[doc_id] = Doc(**data)
            return True

    def upsert_doc_content(
        self, doc_id: UUID, *, content_text: str, content_hash: str, fetched_at: datetime | None
    ) -> None:
        if doc_id in self._docs and self._docs[doc_id].purged_at:
            return
        # No doc-existence check: Postgres enforces this with a FK, but this
        # adapter is a test double and callers always upsert a doc they just
        # created. Content for an unknown doc is simply unreachable via
        # get_doc_content, which returns None when the doc is missing.
        self._content[doc_id] = (content_text, content_hash, fetched_at)

    def get_doc_content(self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL) -> str | None:
        doc = self._docs.get(doc_id)
        if doc is None or not self._visible(doc, visibility):
            return None
        entry = self._content.get(doc_id)
        return entry[0] if entry is not None else None

    def get_doc_content_meta(
        self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL
    ) -> DocContentMeta | None:
        doc = self._docs.get(doc_id)
        if doc is None or not self._visible(doc, visibility):
            return None
        entry = self._content.get(doc_id)
        if entry is None:
            return None
        _text, content_hash, fetched_at = entry
        return DocContentMeta(content_hash=content_hash, fetched_at=fetched_at)

    def _doc_chunks(self, doc_id: UUID) -> list[DocChunk]:
        sets = self._chunks.get(doc_id, {})
        return [chunk for model in sorted(sets) for chunk in sets[model]]

    def _store_set(self, doc_id: UUID, validated: list[DocChunk], *, keep_others: bool) -> None:
        sets = self._chunks.get(doc_id, {}) if keep_others and validated else {}
        if validated:
            sets = {**sets, validated[0].embedding_model: validated}
        if sets:
            self._chunks[doc_id] = sets
        else:
            self._chunks.pop(doc_id, None)

    def replace_doc_chunks(self, doc_id: UUID, chunks: list[DocChunk]) -> bool:
        validated = validate_doc_chunks(chunks)
        if doc_id not in self._docs or self._docs[doc_id].purged_at:
            return False
        self._store_set(doc_id, validated, keep_others=False)
        return True

    def list_doc_chunks(
        self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL
    ) -> list[DocChunk]:
        doc = self._docs.get(doc_id)
        if doc is None or not self._visible(doc, visibility):
            return []
        return [chunk.model_copy(deep=True) for chunk in self._doc_chunks(doc_id)]

    def replace_doc_chunks_if_current(
        self,
        doc_id: UUID,
        expected_content_hash: str,
        chunks: list[DocChunk],
        *,
        expected_title_hash: str,
    ) -> bool:
        validated = validate_chunks_for_content(chunks, expected_content_hash, expected_title_hash)
        doc = self._docs.get(doc_id)
        content = self._content.get(doc_id)
        if doc is None or not doc.active or content is None:
            return False
        if (
            content[1] != expected_content_hash
            or content_hash(doc.title or "") != expected_title_hash
        ):
            return False
        self._store_set(doc_id, validated, keep_others=True)
        return True

    def clear_doc_chunks_if_unindexable(self, doc_id: UUID) -> bool:
        doc = self._docs.get(doc_id)
        if doc is not None and doc.active and doc_id in self._content:
            return False
        self._chunks.pop(doc_id, None)
        return True

    def delete_doc_content(self, doc_id: UUID, *, expected: DocContentMeta | None) -> bool:
        if doc_id not in self._docs:
            return False
        if self.get_doc_content_meta(doc_id) != expected:
            return False
        self._content.pop(doc_id, None)
        self._chunks.pop(doc_id, None)
        return True

    def get_doc_index_states(self, doc_id: UUID) -> dict[str, DocIndexState]:
        if doc_id not in self._docs:
            return {}
        return {
            model: DocIndexState(
                source_content_hash=chunks[0].source_content_hash,
                source_title_hash=chunks[0].source_title_hash,
                embedding_model=model,
                chunk_count=len(chunks),
            )
            for model, chunks in sorted(self._chunks.get(doc_id, {}).items())
        }

    def delete_doc_chunks_except(self, doc_id: UUID, keep_models: Sequence[str]) -> bool:
        sets = self._chunks.get(doc_id, {})
        kept = {model: chunks for model, chunks in sets.items() if model in keep_models}
        if len(kept) == len(sets):
            return False
        if kept:
            self._chunks[doc_id] = kept
        else:
            self._chunks.pop(doc_id, None)
        return True

    def list_docs_for_indexing(
        self,
        *,
        models: Sequence[str],
        stale_only: bool = True,
        after: UUID | None = None,
        limit: int = 100,
    ) -> list[UUID]:
        out = []
        for doc_id in sorted(self._docs):
            if after is not None and doc_id <= after:
                continue
            content = self._content.get(doc_id)
            sets = self._chunks.get(doc_id, {})
            if self._docs[doc_id].active and content is not None:
                title_hash = content_hash(self._docs[doc_id].title or "")
                due = not stale_only or (
                    (
                        any(
                            model not in sets
                            or sets[model][0].source_content_hash != content[1]
                            or sets[model][0].source_title_hash != title_hash
                            for model in models
                        )
                        or any(model not in models for model in sets)
                    )
                    # Whitespace-only text has nothing to embed: indexing it
                    # clears its chunks and records nothing.
                    and (bool(sets) or bool(content[0].strip()))
                )
            else:
                due = bool(sets)
            if due:
                out.append(doc_id)
        return out[:limit]

    def source_freshness(
        self, source_ids: Sequence[str], model: str, since: datetime, now: datetime
    ) -> dict[str, int]:
        counts = dict.fromkeys(
            (
                "eligible",
                "content_current",
                "content_unknown",
                "index_current",
                "index_unknown",
                "access_current",
                "access_unknown",
            ),
            0,
        )
        for doc in self._docs.values():
            source = self._sources.get(doc.source_id)
            if (
                not doc.active
                or doc.source_id not in source_ids
                or not source
                or not source.content_fetch_enabled
            ):
                continue
            counts["eligible"] += 1
            content = self._content.get(doc.id)
            fetched = content[2] if content else None
            for dimension, stamp in (("content", fetched), ("access", doc.source_access_synced_at)):
                if stamp is None or stamp > now:
                    counts[f"{dimension}_unknown"] += 1
                elif stamp > since:
                    counts[f"{dimension}_current"] += 1
            chunks = self._chunks.get(doc.id, {}).get(model, [])
            if not content:
                counts["index_unknown"] += 1
            elif not content[0].strip():
                # The indexer's finished state for blank text is no serving chunks.
                if not chunks:
                    counts["index_current"] += 1
            elif chunks and chunks[0].source_content_hash == content[1]:
                if chunks[0].source_title_hash is None:
                    counts["index_unknown"] += 1
                elif chunks[0].source_title_hash == content_hash(doc.title or ""):
                    counts["index_current"] += 1
        return counts

    def get_index_coverage(self, models: Sequence[str]) -> IndexCoverage:
        indexable = [
            doc_id for doc_id, doc in self._docs.items() if doc.active and doc_id in self._content
        ]
        stored: dict[str, list[list[DocChunk]]] = {model: [] for model in models}
        for sets in self._chunks.values():
            for model, chunks in sets.items():
                stored.setdefault(model, []).append(chunks)
        return IndexCoverage(
            indexable_docs=len(indexable),
            models=[
                IndexModelCoverage(
                    model=model,
                    docs=len(doc_sets),
                    chunks=sum(len(chunks) for chunks in doc_sets),
                    chunk_chars=sum(len(c.chunk_text) for chunks in doc_sets for c in chunks),
                    missing_docs=sum(
                        bool(self._chunks.get(doc_id)) and model not in self._chunks[doc_id]
                        for doc_id in indexable
                    ),
                )
                for model, doc_sets in sorted(stored.items())
            ],
        )

    # --- Sources ---

    def list_sources(self, *, active_only: bool = False) -> list[Source]:
        out = list(self._sources.values())
        if active_only:
            out = [s for s in out if s.active]
        return out

    def get_source(self, source_id: str) -> Source | None:
        return self._sources.get(source_id)

    # --- API keys (mirror team-tracking) ---

    def create_api_key(self, *, name, prefix, key_hash, scopes, actor) -> ApiKey:
        if any(k.name == name for k in self._api_keys.values()):
            raise ValueError(f"name already exists: {name}")
        if any(k.prefix == prefix for k in self._api_keys.values()):
            raise ValueError(f"prefix already exists: {prefix}")
        now = _now()
        key = ApiKey(
            id=uuid4(),
            name=name,
            prefix=prefix,
            scopes=scopes,
            active=True,
            revoked_at=None,
            last_used_at=None,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._api_keys[key.id] = key
        self._api_key_hashes[key.id] = key_hash
        return key

    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        for k in self._api_keys.values():
            if k.prefix == prefix:
                return k
        return None

    def get_api_key_hash(self, prefix: str) -> str | None:
        for k in self._api_keys.values():
            if k.prefix == prefix and k.active and k.revoked_at is None:
                return self._api_key_hashes.get(k.id)
        return None

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]:
        keys = list(self._api_keys.values())
        if active_only:
            keys = [k for k in keys if k.active and k.revoked_at is None]
        return keys

    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        existing = self._api_keys.get(api_key_id)
        if existing is None:
            return None
        now = _now()
        data = existing.model_dump()
        data.update(active=False, revoked_at=now, updated_at=now, updated_by=actor)
        revoked = ApiKey(**data)
        self._api_keys[api_key_id] = revoked
        return revoked

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        existing = self._api_keys.get(api_key_id)
        if existing is None:
            return
        data = existing.model_dump()
        data["last_used_at"] = _now()
        self._api_keys[api_key_id] = ApiKey(**data)
