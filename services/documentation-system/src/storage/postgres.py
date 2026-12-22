import sys
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from itertools import chain
from uuid import UUID, uuid4

from sqlalchemy import (
    Float,
    Numeric,
    and_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    text,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from contracts.retrieval import ChunkCitation, RetrievalUnavailable, SearchHit
from contracts.storage import (
    ContentStorageError,
    DuplicateActiveUrl,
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
from contracts.visibility import Actor, ActorContext, Channel, DENY, SEE_ALL
from src.content import content_hash
from src.google_identity import GOOGLE_ID_PATTERNS, google_file_id
from src.retrieval import candidate_limit, fuse, terms, validate_search
from src.storage.chunks import validate_chunks_for_content, validate_doc_chunks
from src.storage.schema import (
    api_keys,
    doc_chunks,
    doc_content,
    doc_grants,
    doc_tags,
    docs,
    email_inbox_state,
    email_outbound_sends,
    email_poll_run,
    email_processed_messages,
    email_submissions,
    source_refresh_run,
    sources,
    meeting_records,
    vocabulary_runs,
)
from contracts.email import EmailInboxState, EmailStorageError, EmailSubmission
from contracts.meeting import MeetingRecord
from src.storage.email import changed_email_submission, email_catalog_values
from src.storage.meeting import changed, catalog_values


# Matches text with something to embed. chunk_text embeds nothing when
# str.strip() empties the text, so the class is exactly the characters it
# strips; listing literal characters keeps the match independent of locale.
_HAS_NON_WHITESPACE = (
    "[^" + "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isspace()) + "]"
)


def _authorized_index_coverage(authorized, embedding):
    # Set writes are atomic. Only ordinal zero is needed per authorized doc.
    served = doc_chunks.alias("serving_index")
    joined = (
        authorized.join(sources, sources.c.id == authorized.c.source_id)
        .outerjoin(doc_content, doc_content.c.doc_id == authorized.c.id)
        .outerjoin(
            served,
            and_(
                served.c.doc_id == authorized.c.id,
                served.c.embedding_model == embedding.model,
                served.c.ordinal == 0,
            ),
        )
    )
    # An ordinary document proves it has text within the first few characters.
    # Only a whitespace prefix needs the unrestricted scan, to match str.strip().
    body = doc_content.c.content_text
    has_text = case(
        (func.left(body, 256).regexp_match(_HAS_NON_WHITESPACE), true()),
        else_=body.regexp_match(_HAS_NON_WHITESPACE),
    )
    title_hash = func.encode(
        func.sha256(func.convert_to(func.coalesce(authorized.c.title, ""), "UTF8")), "hex"
    )
    # 0 complete, 1 unverified, 2 incomplete. A known gap wins over uncertainty.
    doc_status = case(
        (
            doc_content.c.doc_id.is_(None),
            case((or_(sources.c.content_fetch_enabled, served.c.doc_id.is_not(None)), 1), else_=0),
        ),
        (served.c.doc_id.is_(None), case((has_text, 2), else_=0)),
        (
            or_(
                served.c.dimensions != embedding.dimensions,
                served.c.source_content_hash != doc_content.c.content_hash,
                ~has_text,
            ),
            2,
        ),
        (served.c.source_title_hash.is_(None), 1),
        (served.c.source_title_hash != title_hash, 2),
        else_=0,
    )
    return (
        select(func.coalesce(func.max(doc_status), 0).label("status"))
        .select_from(joined)
        .subquery()
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _source_row_to_model(row) -> Source:
    return Source(
        id=row.id,
        label=row.label,
        url_patterns=list(row.url_patterns),
        requires_auth=row.requires_auth,
        has_api=row.has_api,
        content_fetch_enabled=row.content_fetch_enabled,
        active=row.active,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _api_key_row_to_model(row) -> ApiKey:
    return ApiKey(
        id=row.id,
        name=row.name,
        prefix=row.prefix,
        scopes=list(row.scopes),
        active=row.active,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


class PostgresStorageAdapter:
    """Postgres-backed StorageAdapter using SQLAlchemy Core. Returns Pydantic
    models, never raw rows. Tags are stored in doc_tags and hydrated on read."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def record_vocabulary_week(
        self, week: date, model: str, build: BuildVocabularySnapshot
    ) -> VocabularySnapshot | None:
        with self._engine.begin() as conn:
            # Two-key namespace is separate from the single-key catalog locks.
            if not conn.scalar(select(func.pg_try_advisory_xact_lock(0x4D495354, 447))):
                raise VocabularyRunBusy
            previous = conn.execute(
                select(vocabulary_runs.c.week, vocabulary_runs.c.candidates)
                .order_by(vocabulary_runs.c.week.desc())
                .limit(1)
            ).one_or_none()
            if previous and previous.week >= week:
                return None
            previous_keys = {row["key"] for row in previous.candidates} if previous else set()
            served = doc_chunks.alias("served")
            covered = (
                select(served.c.doc_id)
                .where(served.c.doc_id == doc_chunks.c.doc_id, served.c.embedding_model == model)
                .correlate(doc_chunks)
                .exists()
            )
            missing = select(doc_chunks.c.doc_id).where(~covered).exists()
            chunks = (
                select(
                    doc_chunks.c.doc_id,
                    doc_chunks.c.ordinal,
                    doc_chunks.c.start_offset,
                    doc_chunks.c.end_offset,
                    doc_chunks.c.chunk_text,
                )
                .where(doc_chunks.c.embedding_model == model)
                .union_all(select(*(literal(None) for _ in range(5))).where(missing))
                .subquery()
            )
            # A missing-document marker sorts first. Coverage and streamed rows
            # come from the same SQL snapshot even during a concurrent cutover.
            ordered = select(chunks).order_by(
                chunks.c.doc_id.asc().nulls_first(), chunks.c.start_offset, chunks.c.ordinal
            )
            with conn.execute(ordered.execution_options(yield_per=500)) as rows:
                first = rows.fetchone()
                if first is not None and first.doc_id is None:
                    raise VocabularySnapshotIncomplete
                stream = chain((first,) if first is not None else (), rows)
                snapshot = build((VocabularyChunk(*row) for row in stream), previous_keys)
            conn.execute(
                vocabulary_runs.insert().values(
                    week=week,
                    embedding_model=model,
                    completed_at=func.clock_timestamp(),
                    **snapshot.model_dump(mode="json"),
                )
            )
        return snapshot

    def put_meeting(self, record):
        with self._engine.begin() as conn:
            created = (
                conn.execute(
                    pg_insert(meeting_records)
                    .values(
                        **record.model_dump(
                            mode="python", exclude={"participants", "pending_payload"}
                        ),
                        participants=record.participants,
                        pending_payload=record.pending_payload,
                    )
                    .on_conflict_do_nothing(index_elements=[meeting_records.c.meeting_id])
                    .returning(meeting_records.c.meeting_id)
                ).scalar_one_or_none()
                is not None
            )
            row = (
                conn.execute(
                    select(meeting_records).where(meeting_records.c.meeting_id == record.meeting_id)
                )
                .mappings()
                .one()
            )
            current = MeetingRecord.model_validate(dict(row))
            if current.payload_hash != record.payload_hash:
                raise ValueError("meeting payload conflict")
            return current, created

    def get_meeting(self, meeting_id):
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(meeting_records).where(meeting_records.c.meeting_id == meeting_id)
                )
                .mappings()
                .one_or_none()
            )
            return MeetingRecord.model_validate(dict(row)) if row else None

    def get_meeting_by_google_id(self, document_id):
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(meeting_records).where(
                        or_(
                            meeting_records.c.google_document_id == document_id,
                            meeting_records.c.removed_google_document_ids.any(document_id),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            return MeetingRecord.model_validate(dict(row)) if row else None

    def list_meetings(self):
        with self._engine.connect() as conn:
            return [
                MeetingRecord.model_validate(dict(row))
                for row in conn.execute(
                    select(meeting_records).order_by(
                        meeting_records.c.created_at, meeting_records.c.meeting_id
                    )
                ).mappings()
            ]

    def change_meeting(self, record, values, *, actor, live_at=None):
        updated = changed(record, values, actor)
        with self._engine.begin() as conn:
            conditions = (
                []
                if live_at is None
                else [
                    meeting_records.c.create_lease_until > live_at,
                    meeting_records.c.create_attempt_id == record.create_attempt_id,
                    meeting_records.c.removed_at.is_(None),
                ]
            )
            row = (
                conn.execute(
                    update(meeting_records)
                    .where(
                        meeting_records.c.meeting_id == record.meeting_id,
                        meeting_records.c.version == record.version,
                        *conditions,
                    )
                    .values(**updated.model_dump())
                    .returning(meeting_records)
                )
                .mappings()
                .one_or_none()
            )
            return MeetingRecord.model_validate(dict(row)) if row else None

    def catalog_meeting(self, record, result, grants, *, expires_at, actor):
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    select(meeting_records)
                    .where(meeting_records.c.meeting_id == record.meeting_id)
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if (
                not row
                or row["version"] != record.version
                or row["removed_at"]
                or not row["google_document_id"]
            ):
                return False
            current = MeetingRecord.model_validate(dict(row))
            values, body, digest, now = catalog_values(current, result, actor)
            doc_id = values["id"]
            lock_key = int.from_bytes(
                sha256(f"google-file:{current.google_document_id}".encode()).digest()[:8],
                signed=True,
            )
            conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
            existing = self._get_doc_by_google_file_id(conn, current.google_document_id)
            if existing:
                if existing.purged_at or not existing.active:
                    raise ValueError("meeting catalog identity retired")
                doc_id = existing.id
                values.pop("id")
                values.pop("created_at")
                values.pop("created_by")
                conn.execute(update(docs).where(docs.c.id == doc_id).values(**values))
                for table in (doc_grants, doc_content, doc_tags, doc_chunks):
                    conn.execute(delete(table).where(table.c.doc_id == doc_id))
            else:
                conn.execute(insert(docs).values(**values))
            conn.execute(insert(doc_tags).values(doc_id=doc_id, tag="meeting"))
            if body:
                conn.execute(
                    insert(doc_content).values(
                        doc_id=doc_id,
                        content_text=body,
                        content_hash=digest,
                        fetched_at=now,
                        updated_at=now,
                    )
                )
            for grant in grants:
                conn.execute(
                    insert(doc_grants).values(
                        doc_id=doc_id,
                        **grant.model_dump(),
                        origin="google_drive",
                        created_at=now,
                        created_by=actor,
                        expires_at=min(expires_at, grant.source_expires_at)
                        if grant.source_expires_at
                        else expires_at,
                    )
                )
            updated = changed(
                current,
                {
                    "doc_id": doc_id,
                    "persistence_status": "saved",
                    "index_pending": True,
                    "last_error": None,
                },
                actor,
            )
            conn.execute(
                update(meeting_records)
                .where(meeting_records.c.meeting_id == current.meeting_id)
                .values(**updated.model_dump())
            )
            return True

    def purge_meeting_catalog(self, meeting_id, google_document_ids, *, actor):
        with self._engine.begin() as conn:
            # The removal marker freezes the canonical ID before these locks.
            # Use the same identity locks as create_doc so earlier insertions
            # commit before our lookup and later insertions see the tombstone.
            current = self.get_meeting(meeting_id)
            if current is None or not current.removed_at:
                raise ValueError("meeting removal marker required")
            identities = (
                set(current.removed_google_document_ids)
                | set(google_document_ids)
                | set(current.google_deletions)
            )
            if current.google_document_id:
                identities.add(current.google_document_id)
            for file_id in sorted(identities):
                lock_key = int.from_bytes(
                    sha256(f"google-file:{file_id}".encode()).digest()[:8], signed=True
                )
                conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
            row = (
                conn.execute(
                    select(meeting_records)
                    .where(meeting_records.c.meeting_id == meeting_id)
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            current = MeetingRecord.model_validate(dict(row))
            identities.update(current.removed_google_document_ids)
            matches = (
                conn.execute(
                    select(docs.c.id)
                    .where(
                        or_(
                            docs.c.id == current.doc_id,
                            *(
                                func.substring(docs.c.url_normalized, p).in_(identities)
                                for p in GOOGLE_ID_PATTERNS
                            ),
                        )
                    )
                    .order_by(docs.c.id)
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            for doc_id in matches:
                self._purge_doc(conn, doc_id, actor=actor)
            if identities != set(current.removed_google_document_ids):
                current = changed(
                    current, {"removed_google_document_ids": sorted(identities)}, actor
                )
                conn.execute(
                    update(meeting_records)
                    .where(meeting_records.c.meeting_id == meeting_id)
                    .values(**current.model_dump())
                )
            return current

    def purge_doc(self, doc_id, *, actor):
        with self._engine.begin() as conn:
            return self._purge_doc(conn, doc_id, actor=actor)

    def _purge_doc(self, conn, doc_id, *, actor):
        row = conn.execute(select(docs.c.id).where(docs.c.id == doc_id).with_for_update()).first()
        if row is None:
            return False
        for table in (doc_content, doc_chunks, doc_grants, doc_tags):
            conn.execute(delete(table).where(table.c.doc_id == doc_id))
        conn.execute(
            update(docs)
            .where(docs.c.id == doc_id)
            .values(
                title=None,
                description=None,
                content_snapshot=None,
                owning_team_id=None,
                owning_team_label=None,
                owning_person_id=None,
                owning_person_label=None,
                active=False,
                purged_at=func.coalesce(docs.c.purged_at, _now()),
                updated_at=_now(),
                updated_by=actor,
            )
        )
        return True

    def acquire_source_refresh_run(self, run_id: UUID, *, actor: str) -> bool:
        with self._engine.begin() as conn:
            return (
                conn.execute(
                    pg_insert(source_refresh_run)
                    .values(singleton=True, run_id=run_id, created_by=actor)
                    .on_conflict_do_nothing()
                    .returning(source_refresh_run.c.run_id)
                ).scalar_one_or_none()
                is not None
            )

    def release_source_refresh_run(self, run_id: UUID) -> bool:
        with self._engine.begin() as conn:
            return (
                conn.execute(
                    delete(source_refresh_run)
                    .where(source_refresh_run.c.run_id == run_id)
                    .returning(source_refresh_run.c.run_id)
                ).scalar_one_or_none()
                is not None
            )

    def acquire_email_poll_run(self, run_id: UUID, *, actor: str) -> bool:
        with self._engine.begin() as conn:
            return (
                conn.execute(
                    pg_insert(email_poll_run)
                    .values(singleton=True, run_id=run_id, created_by=actor)
                    .on_conflict_do_nothing()
                    .returning(email_poll_run.c.run_id)
                ).scalar_one_or_none()
                is not None
            )

    def release_email_poll_run(self, run_id: UUID) -> bool:
        with self._engine.begin() as conn:
            return (
                conn.execute(
                    delete(email_poll_run)
                    .where(email_poll_run.c.run_id == run_id)
                    .returning(email_poll_run.c.run_id)
                ).scalar_one_or_none()
                is not None
            )

    def get_email_inbox_state(self, mailbox_identity: str) -> EmailInboxState | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        email_inbox_state.c.mailbox_identity,
                        email_inbox_state.c.watermark_at,
                        email_inbox_state.c.scan_after_at,
                        email_inbox_state.c.scan_started_at,
                        email_inbox_state.c.scan_page_token,
                        email_inbox_state.c.scan_had_failures,
                        email_inbox_state.c.scan_deferred_ids,
                    ).where(email_inbox_state.c.mailbox_identity == mailbox_identity)
                )
                .mappings()
                .one_or_none()
            )
            return EmailInboxState.model_validate(dict(row)) if row is not None else None

    def save_email_inbox_state(self, state: EmailInboxState, *, actor: str) -> None:
        now = _now()
        with self._engine.begin() as conn:
            conn.execute(
                pg_insert(email_inbox_state)
                .values(
                    mailbox_identity=state.mailbox_identity,
                    watermark_at=state.watermark_at,
                    scan_after_at=state.scan_after_at,
                    scan_started_at=state.scan_started_at,
                    scan_page_token=state.scan_page_token,
                    scan_had_failures=state.scan_had_failures,
                    scan_deferred_ids=list(state.scan_deferred_ids),
                    updated_at=now,
                    updated_by=actor,
                )
                .on_conflict_do_update(
                    index_elements=[email_inbox_state.c.mailbox_identity],
                    set_={
                        "watermark_at": state.watermark_at,
                        "scan_after_at": state.scan_after_at,
                        "scan_started_at": state.scan_started_at,
                        "scan_page_token": state.scan_page_token,
                        "scan_had_failures": state.scan_had_failures,
                        "scan_deferred_ids": list(state.scan_deferred_ids),
                        "updated_at": now,
                        "updated_by": actor,
                    },
                )
            )

    def get_email_inbox_watermark(self, mailbox_identity: str) -> datetime | None:
        with self._engine.connect() as conn:
            return conn.execute(
                select(email_inbox_state.c.watermark_at).where(
                    email_inbox_state.c.mailbox_identity == mailbox_identity
                )
            ).scalar_one_or_none()

    def set_email_inbox_watermark(
        self, mailbox_identity: str, watermark_at: datetime, *, actor: str
    ) -> None:
        now = _now()
        with self._engine.begin() as conn:
            conn.execute(
                pg_insert(email_inbox_state)
                .values(
                    mailbox_identity=mailbox_identity,
                    watermark_at=watermark_at,
                    updated_at=now,
                    updated_by=actor,
                )
                .on_conflict_do_update(
                    index_elements=[email_inbox_state.c.mailbox_identity],
                    set_={
                        "watermark_at": watermark_at,
                        "updated_at": now,
                        "updated_by": actor,
                    },
                )
            )

    def is_email_message_processed(self, mailbox_identity: str, gmail_message_id: str) -> bool:
        with self._engine.connect() as conn:
            return (
                conn.execute(
                    select(email_processed_messages.c.gmail_message_id).where(
                        email_processed_messages.c.mailbox_identity == mailbox_identity,
                        email_processed_messages.c.gmail_message_id == gmail_message_id,
                    )
                ).scalar_one_or_none()
                is not None
            )

    def record_processed_email_message(
        self,
        mailbox_identity: str,
        gmail_message_id: str,
        *,
        outcome: str,
        processed_at: datetime,
        submission_id: UUID | None = None,
    ) -> bool:
        with self._engine.begin() as conn:
            return (
                conn.execute(
                    pg_insert(email_processed_messages)
                    .values(
                        mailbox_identity=mailbox_identity,
                        gmail_message_id=gmail_message_id,
                        outcome=outcome,
                        submission_id=submission_id,
                        processed_at=processed_at,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            email_processed_messages.c.mailbox_identity,
                            email_processed_messages.c.gmail_message_id,
                        ]
                    )
                    .returning(email_processed_messages.c.gmail_message_id)
                ).scalar_one_or_none()
                is not None
            )

    def put_email_submission(self, submission: EmailSubmission) -> tuple[EmailSubmission, bool]:
        lock_key = int.from_bytes(
            sha256(f"email-submission:{submission.mailbox_identity}".encode()).digest()[:8],
            signed=True,
        )
        try:
            with self._engine.begin() as conn:
                conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
                match_clauses = [
                    and_(
                        email_submissions.c.mailbox_identity == submission.mailbox_identity,
                        email_submissions.c.gmail_message_id == submission.gmail_message_id,
                    )
                ]
                if submission.outer_message_id is not None:
                    match_clauses.append(
                        and_(
                            email_submissions.c.mailbox_identity == submission.mailbox_identity,
                            email_submissions.c.submitter_person_id
                            == submission.submitter_person_id,
                            email_submissions.c.outer_message_id == submission.outer_message_id,
                        )
                    )
                existing_row = (
                    conn.execute(select(email_submissions).where(or_(*match_clauses)))
                    .mappings()
                    .first()
                )
                if existing_row is not None:
                    return EmailSubmission.model_validate(dict(existing_row)), False
                if (
                    conn.execute(
                        select(email_submissions.c.submission_id).where(
                            email_submissions.c.submission_id == submission.submission_id
                        )
                    ).scalar_one_or_none()
                    is not None
                ):
                    raise ValueError("email submission_id already exists")
                row = (
                    conn.execute(
                        insert(email_submissions)
                        .values(
                            **submission.model_dump(mode="python", exclude={"pending_payload"}),
                            pending_payload=submission.pending_payload,
                        )
                        .returning(email_submissions)
                    )
                    .mappings()
                    .one()
                )
                return EmailSubmission.model_validate(dict(row)), True
        except SQLAlchemyError as exc:
            # Strip SQLAlchemy/driver formatted parameters so sender, subject, and
            # forwarder note never leak into exception tracebacks or logs.
            raise EmailStorageError(f"email storage write failed ({type(exc).__name__})") from None

    def get_email_submission(self, submission_id: UUID) -> EmailSubmission | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(email_submissions).where(
                        email_submissions.c.submission_id == submission_id
                    )
                )
                .mappings()
                .one_or_none()
            )
            return EmailSubmission.model_validate(dict(row)) if row else None

    def get_email_submission_by_google_id(self, document_id: str) -> EmailSubmission | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(email_submissions).where(
                        or_(
                            email_submissions.c.google_document_id == document_id,
                            email_submissions.c.removed_google_document_ids.any(document_id),
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            return EmailSubmission.model_validate(dict(row)) if row else None

    def list_email_submissions(
        self,
        *,
        submitter_person_id: UUID | None = None,
        status: str | None = None,
        receipt_status: str | None = None,
    ) -> list[EmailSubmission]:
        stmt = select(email_submissions)
        if submitter_person_id is not None:
            stmt = stmt.where(email_submissions.c.submitter_person_id == submitter_person_id)
        if status is not None:
            stmt = stmt.where(email_submissions.c.status == status)
        if receipt_status is not None:
            stmt = stmt.where(email_submissions.c.receipt_status == receipt_status)
        stmt = stmt.order_by(email_submissions.c.created_at, email_submissions.c.submission_id)
        with self._engine.connect() as conn:
            return [
                EmailSubmission.model_validate(dict(row)) for row in conn.execute(stmt).mappings()
            ]

    def list_due_email_submission_ids(self, *, now: datetime, limit: int) -> list[UUID]:
        if limit <= 0:
            return []
        stmt = (
            select(email_submissions.c.submission_id)
            .where(
                or_(
                    email_submissions.c.next_attempt_at.is_(None),
                    email_submissions.c.next_attempt_at <= now,
                ),
                or_(
                    email_submissions.c.receipt_status.in_(("pending", "uncertain")),
                    and_(
                        email_submissions.c.receipt_status == "sending",
                        or_(
                            email_submissions.c.receipt_lease_until.is_(None),
                            email_submissions.c.receipt_lease_until <= now,
                        ),
                    ),
                    email_submissions.c.failure_notice_status.in_(("pending", "uncertain")),
                    and_(
                        email_submissions.c.failure_notice_status == "sending",
                        or_(
                            email_submissions.c.failure_notice_lease_until.is_(None),
                            email_submissions.c.failure_notice_lease_until <= now,
                        ),
                    ),
                ),
            )
            .order_by(email_submissions.c.created_at, email_submissions.c.submission_id)
            .limit(limit)
        )
        with self._engine.connect() as conn:
            return list(conn.execute(stmt).scalars().all())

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
        terminal = ("not_applicable", "failed", "inaccessible", "removing", "removed")
        has_pending_del = func.jsonb_path_exists(
            email_submissions.c.google_deletions,
            literal_column("'$.* ? (@ == \"pending\")'::jsonpath"),
        )
        t_persist = case(
            (
                and_(
                    email_submissions.c.persistence_status.not_in(terminal),
                    or_(
                        email_submissions.c.persistence_status != "saved",
                        email_submissions.c.index_pending.is_(True),
                    ),
                ),
                func.coalesce(email_submissions.c.next_attempt_at, email_submissions.c.created_at),
            ),
            else_=None,
        )
        t_share = case(
            (
                email_submissions.c.sharing_sync_pending.is_(True),
                func.coalesce(
                    email_submissions.c.next_reconcile_at, email_submissions.c.updated_at
                ),
            ),
            else_=None,
        )
        t_reconcile = email_submissions.c.next_reconcile_at
        t_removing = case(
            (
                or_(
                    email_submissions.c.persistence_status == "removing",
                    and_(email_submissions.c.removed_at.is_not(None), has_pending_del),
                ),
                func.coalesce(
                    email_submissions.c.next_reconcile_at,
                    email_submissions.c.removed_at,
                    email_submissions.c.created_at,
                ),
            ),
            else_=None,
        )
        t_retention = case(
            (
                email_submissions.c.removed_at.is_(None),
                email_submissions.c.received_at + literal(timedelta(days=retention_days)),
            ),
            else_=None,
        )
        t_failed_payload = case(
            (
                and_(
                    email_submissions.c.persistence_status == "failed",
                    email_submissions.c.pending_payload.is_not(None),
                ),
                func.coalesce(email_submissions.c.failed_at, email_submissions.c.created_at)
                + literal(timedelta(days=failed_payload_days)),
            ),
            else_=None,
        )
        due_at = func.least(
            t_persist, t_share, t_reconcile, t_removing, t_retention, t_failed_payload
        )
        stmt = (
            select(email_submissions.c.submission_id)
            .where(
                email_submissions.c.status != "rejected_oversize",
                or_(
                    email_submissions.c.create_lease_until.is_(None),
                    email_submissions.c.create_lease_until <= now,
                ),
                due_at.is_not(None),
                due_at <= now,
            )
            .order_by(due_at, email_submissions.c.submission_id)
            .limit(limit)
        )
        try:
            with self._engine.connect() as conn:
                return list(conn.execute(stmt).scalars().all())
        except SQLAlchemyError as exc:
            raise EmailStorageError(f"email due query failed ({type(exc).__name__})") from None

    def _fence_email_grants_in_tx(
        self,
        conn,
        *,
        doc_id_value: UUID | None,
        google_document_id: str | None,
        allowed_person_id: UUID | None,
        allowed_team_ids: set[UUID],
        actor: str,
    ) -> None:
        target_doc_ids: set[UUID] = set()
        if doc_id_value is not None:
            target_doc_ids.add(doc_id_value)
        if google_document_id:
            existing = self._get_doc_by_google_file_id(conn, google_document_id)
            if existing is not None:
                target_doc_ids.add(existing.id)
        if not target_doc_ids:
            return
        allowed_clauses = []
        if allowed_person_id is not None:
            allowed_clauses.append(
                and_(
                    doc_grants.c.grantee_type == "person",
                    doc_grants.c.grantee_id == allowed_person_id,
                )
            )
        if allowed_team_ids:
            allowed_clauses.append(
                and_(
                    doc_grants.c.grantee_type == "team",
                    doc_grants.c.grantee_id.in_(sorted(allowed_team_ids)),
                )
            )
        disallow_pred = ~or_(*allowed_clauses) if allowed_clauses else true()
        for doc_id in sorted(target_doc_ids):
            conn.execute(
                delete(doc_grants).where(
                    doc_grants.c.doc_id == doc_id,
                    doc_grants.c.origin == "google_drive",
                    disallow_pred,
                )
            )
            remaining = conn.execute(
                select(func.count())
                .select_from(doc_grants)
                .where(
                    doc_grants.c.doc_id == doc_id,
                    doc_grants.c.origin == "google_drive",
                )
            ).scalar_one()
            if remaining == 0:
                conn.execute(
                    update(docs)
                    .where(docs.c.id == doc_id)
                    .values(
                        content_snapshot=None,
                        updated_at=datetime.now(timezone.utc),
                        updated_by=actor,
                    )
                )
                for table in (doc_content, doc_chunks):
                    conn.execute(delete(table).where(table.c.doc_id == doc_id))

    def fence_email_submission_grants(
        self,
        submission_id: UUID,
        *,
        allowed_person_id: UUID | None,
        allowed_team_ids: set[UUID],
        actor: str,
    ) -> None:
        try:
            with self._engine.begin() as conn:
                row = (
                    conn.execute(
                        select(
                            email_submissions.c.doc_id,
                            email_submissions.c.google_document_id,
                        )
                        .where(email_submissions.c.submission_id == submission_id)
                        .with_for_update()
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    return
                self._fence_email_grants_in_tx(
                    conn,
                    doc_id_value=row["doc_id"],
                    google_document_id=row["google_document_id"],
                    allowed_person_id=allowed_person_id,
                    allowed_team_ids=allowed_team_ids,
                    actor=actor,
                )
        except SQLAlchemyError as exc:
            raise EmailStorageError(f"email grant fence failed ({type(exc).__name__})") from None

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
        updated = changed_email_submission(submission, values, actor, now=now)
        try:
            with self._engine.begin() as conn:
                row = (
                    conn.execute(
                        update(email_submissions)
                        .where(
                            email_submissions.c.submission_id == submission.submission_id,
                            email_submissions.c.version == submission.version,
                            email_submissions.c.removed_at.is_(None),
                        )
                        .values(
                            **updated.model_dump(mode="python", exclude={"pending_payload"}),
                            pending_payload=updated.pending_payload,
                        )
                        .returning(email_submissions)
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    return None
                self._fence_email_grants_in_tx(
                    conn,
                    doc_id_value=row["doc_id"],
                    google_document_id=row["google_document_id"],
                    allowed_person_id=allowed_person_id,
                    allowed_team_ids=allowed_team_ids,
                    actor=actor,
                )
                return EmailSubmission.model_validate(dict(row))
        except SQLAlchemyError as exc:
            raise EmailStorageError(f"email sharing stage failed ({type(exc).__name__})") from None

    def change_email_submission(
        self,
        submission: EmailSubmission,
        values: dict,
        *,
        actor: str,
        now: datetime | None = None,
        live_at: datetime | None = None,
    ) -> EmailSubmission | None:
        updated = changed_email_submission(submission, values, actor, now=now)
        try:
            with self._engine.begin() as conn:
                conditions = (
                    []
                    if live_at is None
                    else [
                        email_submissions.c.create_lease_until > live_at,
                        email_submissions.c.create_attempt_id == submission.create_attempt_id,
                        email_submissions.c.removed_at.is_(None),
                    ]
                )
                row = (
                    conn.execute(
                        update(email_submissions)
                        .where(
                            email_submissions.c.submission_id == submission.submission_id,
                            email_submissions.c.version == submission.version,
                            *conditions,
                        )
                        .values(
                            **updated.model_dump(mode="python", exclude={"pending_payload"}),
                            pending_payload=updated.pending_payload,
                        )
                        .returning(email_submissions)
                    )
                    .mappings()
                    .one_or_none()
                )
                return EmailSubmission.model_validate(dict(row)) if row else None
        except IntegrityError:
            raise ValueError("Google document already linked") from None
        except SQLAlchemyError as exc:
            raise EmailStorageError(f"email storage write failed ({type(exc).__name__})") from None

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
        try:
            with self._engine.begin() as conn:
                row = (
                    conn.execute(
                        select(email_submissions)
                        .where(email_submissions.c.submission_id == submission.submission_id)
                        .with_for_update()
                    )
                    .mappings()
                    .one_or_none()
                )
                if (
                    not row
                    or row["version"] != submission.version
                    or row["removed_at"]
                    or not row["google_document_id"]
                ):
                    return False
                current = EmailSubmission.model_validate(dict(row))
                values, body, digest, now = email_catalog_values(current, result, actor)
                if not grants:
                    values["content_snapshot"] = None
                doc_id = values["id"]
                lock_key = int.from_bytes(
                    sha256(f"google-file:{current.google_document_id}".encode()).digest()[:8],
                    signed=True,
                )
                conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
                existing = self._get_doc_by_google_file_id(conn, current.google_document_id)
                if existing:
                    if existing.purged_at or not existing.active:
                        raise ValueError("email catalog identity retired")
                    doc_id = existing.id
                    values.pop("id")
                    values.pop("created_at")
                    values.pop("created_by")
                    conn.execute(update(docs).where(docs.c.id == doc_id).values(**values))
                    for table in (doc_grants, doc_tags):
                        conn.execute(delete(table).where(table.c.doc_id == doc_id))
                    if not (body and grants):
                        for table in (doc_content, doc_chunks):
                            conn.execute(delete(table).where(table.c.doc_id == doc_id))
                else:
                    conn.execute(insert(docs).values(**values))
                conn.execute(insert(doc_tags).values(doc_id=doc_id, tag="email"))
                if body and grants:
                    conn.execute(
                        pg_insert(doc_content)
                        .values(
                            doc_id=doc_id,
                            content_text=body,
                            content_hash=digest,
                            fetched_at=now,
                            updated_at=now,
                        )
                        .on_conflict_do_update(
                            index_elements=[doc_content.c.doc_id],
                            set_={
                                "content_text": body,
                                "content_hash": digest,
                                "fetched_at": now,
                                "updated_at": now,
                            },
                        )
                    )
                for grant in grants:
                    conn.execute(
                        insert(doc_grants).values(
                            doc_id=doc_id,
                            **grant.model_dump(),
                            origin="google_drive",
                            created_at=now,
                            created_by=actor,
                            expires_at=min(expires_at, grant.source_expires_at)
                            if grant.source_expires_at
                            else expires_at,
                        )
                    )
                updated = changed_email_submission(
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
                conn.execute(
                    update(email_submissions)
                    .where(email_submissions.c.submission_id == current.submission_id)
                    .values(
                        **updated.model_dump(mode="python", exclude={"pending_payload"}),
                        pending_payload=updated.pending_payload,
                    )
                )
                return True
        except SQLAlchemyError as exc:
            # Never propagate bound SQL parameters (which include content_text).
            raise EmailStorageError(f"email catalog write failed ({type(exc).__name__})") from None

    def purge_email_submission_catalog(
        self, submission_id: UUID, google_document_ids: list[str], *, actor: str
    ) -> EmailSubmission:
        try:
            with self._engine.begin() as conn:
                current = self.get_email_submission(submission_id)
                if current is None or not current.removed_at:
                    raise ValueError("email removal marker required")
                identities = (
                    set(current.removed_google_document_ids)
                    | set(google_document_ids)
                    | set(current.google_deletions)
                )
                if current.google_document_id:
                    identities.add(current.google_document_id)
                for file_id in sorted(identities):
                    lock_key = int.from_bytes(
                        sha256(f"google-file:{file_id}".encode()).digest()[:8], signed=True
                    )
                    conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
                row = (
                    conn.execute(
                        select(email_submissions)
                        .where(email_submissions.c.submission_id == submission_id)
                        .with_for_update()
                    )
                    .mappings()
                    .one()
                )
                current = EmailSubmission.model_validate(dict(row))
                identities.update(current.removed_google_document_ids)
                predicates = []
                if current.doc_id is not None:
                    predicates.append(docs.c.id == current.doc_id)
                if identities:
                    predicates.extend(
                        func.substring(docs.c.url_normalized, p).in_(identities)
                        for p in GOOGLE_ID_PATTERNS
                    )
                matches = (
                    conn.execute(
                        select(docs.c.id)
                        .where(or_(*predicates))
                        .order_by(docs.c.id)
                        .with_for_update()
                    )
                    .scalars()
                    .all()
                    if predicates
                    else []
                )
                for doc_id in matches:
                    self._purge_doc(conn, doc_id, actor=actor)
                if identities != set(current.removed_google_document_ids):
                    current = changed_email_submission(
                        current,
                        {"removed_google_document_ids": sorted(identities)},
                        actor,
                    )
                    conn.execute(
                        update(email_submissions)
                        .where(email_submissions.c.submission_id == submission_id)
                        .values(
                            **current.model_dump(mode="python", exclude={"pending_payload"}),
                            pending_payload=current.pending_payload,
                        )
                    )
                return current
        except SQLAlchemyError as exc:
            raise EmailStorageError(f"email catalog purge failed ({type(exc).__name__})") from None

    def reserve_email_outbound_send(
        self,
        *,
        person_id: UUID,
        now: datetime,
        member_hourly_limit: int,
        global_hourly_limit: int,
    ) -> bool:
        lock_key = int.from_bytes(
            sha256(b"email-outbound-rate-limit").digest()[:8],
            signed=True,
        )
        cutoff = now - timedelta(hours=1)
        with self._engine.begin() as conn:
            conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
            global_count = conn.execute(
                select(func.count())
                .select_from(email_outbound_sends)
                .where(email_outbound_sends.c.sent_at > cutoff)
            ).scalar_one()
            member_count = conn.execute(
                select(func.count())
                .select_from(email_outbound_sends)
                .where(
                    email_outbound_sends.c.person_id == person_id,
                    email_outbound_sends.c.sent_at > cutoff,
                )
            ).scalar_one()
            if global_count >= global_hourly_limit or member_count >= member_hourly_limit:
                return False
            conn.execute(
                insert(email_outbound_sends).values(
                    id=uuid4(),
                    person_id=person_id,
                    sent_at=now,
                )
            )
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
        with self._engine.begin() as conn:
            no_pending_del = ~func.jsonb_path_exists(
                email_submissions.c.google_deletions,
                literal_column("'$.* ? (@ == \"pending\")'::jsonpath"),
            )
            no_known_google_ids = and_(
                email_submissions.c.google_document_id.is_(None),
                func.coalesce(
                    func.array_length(email_submissions.c.removed_google_document_ids, 1), 0
                )
                == 0,
                email_submissions.c.google_deletions == literal_column("'{}'::jsonb"),
            )
            deleted = len(
                conn.execute(
                    delete(email_submissions)
                    .where(
                        email_submissions.c.created_at <= retention_cutoff,
                        no_known_google_ids,
                        no_pending_del,
                        or_(
                            and_(
                                email_submissions.c.persistence_status.in_(
                                    ("not_applicable", "pending", "failed")
                                ),
                                email_submissions.c.create_attempt_id.is_(None),
                            ),
                            email_submissions.c.persistence_status == "removed",
                        ),
                    )
                    .returning(email_submissions.c.submission_id)
                )
                .scalars()
                .all()
            )
            tombstoned = len(
                conn.execute(
                    update(email_submissions)
                    .where(
                        email_submissions.c.created_at <= retention_cutoff,
                        email_submissions.c.persistence_status == "removed",
                        ~no_known_google_ids,
                        no_pending_del,
                        or_(
                            email_submissions.c.google_document_id.is_(None),
                            email_submissions.c.google_deleted_at.is_not(None),
                        ),
                        or_(
                            email_submissions.c.verified_sender_email != "redacted@invalid",
                            email_submissions.c.outer_message_id.is_not(None),
                            email_submissions.c.subject.is_not(None),
                            email_submissions.c.submitter_label.is_not(None),
                            email_submissions.c.pending_payload.is_not(None),
                            email_submissions.c.doc_url.is_not(None),
                            email_submissions.c.next_reconcile_at.is_not(None),
                            email_submissions.c.next_attempt_at.is_not(None),
                        ),
                    )
                    .values(
                        verified_sender_email="redacted@invalid",
                        outer_message_id=None,
                        subject=None,
                        submitter_label=None,
                        pending_payload=None,
                        doc_url=None,
                        sharing_sync_pending=False,
                        next_attempt_at=None,
                        next_reconcile_at=None,
                        version=email_submissions.c.version + 1,
                        updated_at=now,
                        updated_by=actor,
                    )
                    .returning(email_submissions.c.submission_id)
                )
                .scalars()
                .all()
            )
            cleared = len(
                conn.execute(
                    update(email_submissions)
                    .where(
                        email_submissions.c.pending_payload.is_not(None),
                        email_submissions.c.failed_at.is_not(None),
                        email_submissions.c.failed_at <= payload_cutoff,
                        or_(
                            email_submissions.c.status == "failed",
                            email_submissions.c.persistence_status == "failed",
                        ),
                    )
                    .values(
                        pending_payload=None,
                        version=email_submissions.c.version + 1,
                        updated_at=now,
                        updated_by=actor,
                    )
                    .returning(email_submissions.c.submission_id)
                )
                .scalars()
                .all()
            )
            conn.execute(
                delete(email_processed_messages).where(
                    email_processed_messages.c.processed_at <= retention_cutoff
                )
            )
            conn.execute(
                delete(email_outbound_sends).where(email_outbound_sends.c.sent_at <= send_cutoff)
            )
            return deleted + tombstoned + cleared

    def is_ready(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return False
        return True

    def _visibility_clause(self, ctx: ActorContext):
        """None means 'no filter' (SEE_ALL). Otherwise a boolean SQL expression."""
        if ctx is SEE_ALL:
            return None
        if ctx is DENY:
            return false()
        if isinstance(ctx, Channel):
            return (
                select(doc_grants.c.id)
                .where(
                    doc_grants.c.doc_id == docs.c.id,
                    doc_grants.c.origin == "google_drive",
                    doc_grants.c.expires_at > func.now(),
                    doc_grants.c.grantee_type == "team",
                    doc_grants.c.grantee_id.in_(list(ctx.source_team_ids)),
                )
                .exists()
            )
        actor: Actor = ctx
        team_ids = list(actor.team_ids)
        grant_exists = (
            select(doc_grants.c.id)
            .where(
                doc_grants.c.doc_id == docs.c.id,
                or_(
                    doc_grants.c.origin == "manual",
                    doc_grants.c.expires_at > func.now(),
                ),
                or_(
                    and_(
                        doc_grants.c.origin == "manual",
                        doc_grants.c.grantee_type == "org",
                    ),
                    and_(
                        doc_grants.c.grantee_type == "person",
                        doc_grants.c.grantee_id == actor.person_id,
                    ),
                    and_(
                        doc_grants.c.origin == "manual",
                        doc_grants.c.grantee_type == "team",
                        doc_grants.c.grantee_id.in_(team_ids),
                    ),
                    and_(
                        doc_grants.c.origin != "manual",
                        doc_grants.c.grantee_type == "team",
                        doc_grants.c.grantee_id.in_(list(actor.source_team_ids)),
                    ),
                ),
            )
            .exists()
        )
        return grant_exists

    def search_chunks(
        self, *, query, embedding, visibility, k, min_cosine, coverage=None
    ) -> list[SearchHit]:
        embedding = validate_search(query, embedding, visibility, k, min_cosine)
        # One statement/snapshot for both paths. Materializing the authorized
        # corpus prevents either top-k branch from ranking invisible rows.
        authorized = (
            select(docs.c.id, docs.c.title, docs.c.url, docs.c.source_id)
            .where(docs.c.active.is_(True), self._visibility_clause(visibility))
            .cte("authorized_docs")
        )
        eligible = (
            select(
                authorized.c.id.label("doc_id"),
                authorized.c.title,
                authorized.c.url,
                authorized.c.source_id,
                doc_chunks.c.ordinal,
                doc_chunks.c.start_offset,
                doc_chunks.c.end_offset,
                doc_chunks.c.source_content_hash,
                doc_chunks.c.chunk_text,
                doc_chunks.c.embedding,
            )
            .select_from(doc_chunks.join(authorized, authorized.c.id == doc_chunks.c.doc_id))
            .where(
                doc_chunks.c.embedding_model == embedding.model,
                doc_chunks.c.dimensions == embedding.dimensions,
            )
            .cte("eligible")
            .prefix_with("MATERIALIZED")
        )
        columns = [c for c in eligible.c if c.name != "embedding"]
        tie = (eligible.c.doc_id, eligible.c.ordinal)
        cosine = cast(
            func.round(
                cast(1 - eligible.c.embedding.cosine_distance(embedding.vector), Numeric), 6
            ),
            Float,
        )
        vector = (
            select(*columns, literal("vector").label("branch"), cosine.label("branch_score"))
            .where(
                func.vector_norm(eligible.c.embedding) > 0,
                cosine >= min_cosine,
            )
            .order_by(cosine.desc(), *tie)
            .limit(candidate_limit(k))
            .subquery("vector_hits")
        )
        branches = [select(vector)]
        wanted = sorted(set(terms(query)))
        if wanted:
            # The same explicit tokenization as the offline adapter. Runtime
            # normalization avoids silently differing email/hyphen parsers.
            normalized = func.btrim(
                func.lower(
                    func.regexp_replace(
                        eligible.c.chunk_text.collate("C"), "[^A-Za-z0-9]+", " ", "g"
                    )
                )
            )
            tokens = func.string_to_array(normalized, " ")
            density = cast(
                sum(func.cardinality(func.array_positions(tokens, term)) for term in wanted), Float
            ) / func.greatest(func.cardinality(tokens), 1)
            config = literal_column("'simple'::regconfig")
            matches = func.to_tsvector(config, normalized).op("@@")(
                func.plainto_tsquery(config, " ".join(wanted))
            )
            keyword = (
                select(*columns, literal("keyword").label("branch"), density.label("branch_score"))
                .where(matches)
                .order_by(density.desc(), *tie)
                .limit(candidate_limit(k))
                .subquery("keyword_hits")
            )
            branches.append(select(keyword))
        try:
            with self._engine.connect() as conn:
                merged = union_all(*branches).subquery("candidates")
                stmt = select(merged)
                if coverage is not None:
                    # LEFT JOIN from the one aggregate row also reports a gap
                    # when both ranking branches returned zero candidates.
                    state = _authorized_index_coverage(authorized, embedding)
                    stmt = select(merged, state.c.status).select_from(
                        state.outerjoin(merged, true())
                    )
                rows = (
                    conn.execute(
                        stmt.order_by(
                            merged.c.branch,
                            merged.c.branch_score.desc(),
                            merged.c.doc_id,
                            merged.c.ordinal,
                        )
                    )
                    .mappings()
                    .all()
                )
        except SQLAlchemyError as exc:
            raise RetrievalUnavailable("retrieval storage unavailable") from exc
        ranked = {"vector": [], "keyword": []}
        if coverage is not None:
            coverage.status = ("complete", "unverified", "incomplete")[rows[0]["status"]]
        for row in rows:
            if row["branch"] is None:
                continue
            ranked[row["branch"]].append(
                SearchHit(
                    doc_id=row["doc_id"],
                    title=row["title"],
                    url=row["url"],
                    source_id=row["source_id"],
                    text=row["chunk_text"],
                    score=0,
                    chunk=ChunkCitation(**{name: row[name] for name in ChunkCitation.model_fields}),
                )
            )
        return fuse(ranked["vector"], ranked["keyword"], k)

    def _grants_for(self, conn, doc_id: UUID) -> list[DocGrant]:
        rows = conn.execute(
            select(doc_grants)
            .where(doc_grants.c.doc_id == doc_id)
            .order_by(doc_grants.c.created_at)
        ).all()
        return [
            DocGrant(
                grantee_type=r.grantee_type,
                grantee_id=r.grantee_id,
                grantee_label=None,
                created_at=r.created_at,
                created_by=r.created_by,
                origin=r.origin,
                source_permission_id=r.source_permission_id,
                source_principal=r.source_principal,
                source_role=r.source_role,
                source_inherited=r.source_inherited,
                source_inherited_from=list(r.source_inherited_from),
                source_expires_at=r.source_expires_at,
                expires_at=r.expires_at,
            )
            for r in rows
        ]

    def _tags_for(self, conn, doc_id: UUID) -> list[str]:
        rows = conn.execute(
            select(doc_tags.c.tag).where(doc_tags.c.doc_id == doc_id).order_by(doc_tags.c.tag)
        ).all()
        return [r.tag for r in rows]

    def _row_to_doc(self, conn, row, tags: list[str] | None = None) -> Doc:
        # tags may be supplied by a batched caller (list_docs) to avoid an N+1
        # per-doc SELECT; when None, hydrate this doc's tags on its own.
        return Doc(
            id=row.id,
            url=row.url,
            purged_at=row.purged_at,
            url_normalized=row.url_normalized,
            title=row.title,
            source_id=row.source_id,
            description=row.description,
            owning_team_id=row.owning_team_id,
            owning_team_label=row.owning_team_label,
            owning_person_id=row.owning_person_id,
            owning_person_label=row.owning_person_label,
            content_snapshot=row.content_snapshot,
            fetched_at=row.fetched_at,
            source_access_synced_at=row.source_access_synced_at,
            source_access_attempted_at=row.source_access_attempted_at,
            active=row.active,
            tags=self._tags_for(conn, row.id) if tags is None else tags,
            created_at=row.created_at,
            updated_at=row.updated_at,
            created_by=row.created_by,
            updated_by=row.updated_by,
        )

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
        with self._engine.begin() as conn:
            if file_id is not None:
                # Every Google insert (manual and discovery) takes the same
                # transaction-scoped lock. A row need not exist yet to lock it.
                # Retirements preserve rows, so checking both active and retired
                # identities here cannot miss an operator retirement during fetch.
                lock_key = int.from_bytes(
                    sha256(f"google-file:{file_id}".encode()).digest()[:8], signed=True
                )
                conn.execute(select(func.pg_advisory_xact_lock(lock_key)))
                existing = self._get_doc_by_google_file_id(conn, file_id)
                if existing is not None and existing.purged_at:
                    raise PurgedDocument("document was permanently purged")
                removed = conn.execute(
                    select(meeting_records.c.meeting_id).where(
                        or_(
                            meeting_records.c.google_document_id == file_id,
                            meeting_records.c.removed_google_document_ids.any(file_id),
                        ),
                        meeting_records.c.removed_at.is_not(None),
                    )
                ).first()
                if removed:
                    raise PurgedDocument("meeting was permanently removed")
                removed_email = conn.execute(
                    select(email_submissions.c.submission_id).where(
                        or_(
                            email_submissions.c.google_document_id == file_id,
                            email_submissions.c.removed_google_document_ids.any(file_id),
                        ),
                        email_submissions.c.removed_at.is_not(None),
                    )
                ).first()
                if removed_email:
                    raise PurgedDocument("email submission was permanently removed")
                if skip_existing_google:
                    existing = self._get_doc_by_google_file_id(conn, file_id)
                    if existing is not None:
                        raise ExistingGoogleDoc(existing)
            # Identity first, so a call that collides on both the id and the url fails
            # the same way here as in the in-memory adapter, which has no url
            # constraint to reach. The insert below would otherwise report the url
            # conflict and never surface the one the caller actually controls.
            if doc_id is not None:
                taken = conn.execute(select(docs.c.id).where(docs.c.id == doc_id)).one_or_none()
                if taken is not None:
                    raise DuplicateDocId(doc_id)
            # New docs are always active, so they fall under the partial unique
            # index on url_normalized WHERE active. A concurrent ingest that
            # already inserted an active row for this URL makes this a no-op:
            # on_conflict_do_nothing suppresses the IntegrityError (which would
            # otherwise poison the transaction) and RETURNING yields no row.
            # Signal that to the caller so ingest can fall back to dedup/merge.
            insert_doc = (
                pg_insert(docs)
                .values(
                    # Omitted when None so the column's gen_random_uuid() default applies.
                    **({"id": doc_id} if doc_id is not None else {}),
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
                    created_by=actor,
                    updated_by=actor,
                )
                .on_conflict_do_nothing(
                    index_elements=[docs.c.url_normalized],
                    index_where=text("active"),
                )
                .returning(docs)
            )
            try:
                row = conn.execute(insert_doc).one_or_none()
            except IntegrityError as e:
                # The check above has already rejected an id this transaction can see,
                # so reaching here means a concurrent insert took it in between. The
                # url_normalized conflict is absorbed by on_conflict_do_nothing, leaving
                # the primary key as the only unique violation; other integrity failures
                # (a bad source_id FK) must keep their own type.
                if doc_id is None or getattr(e.orig, "sqlstate", None) != "23505":
                    raise
                raise DuplicateDocId(doc_id) from e
            if row is None:
                raise DuplicateActiveUrl(url_normalized)
            for tag in set(tags):
                conn.execute(insert(doc_tags).values(doc_id=row.id, tag=tag))
            return self._row_to_doc(conn, row)

    def get_doc(self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL) -> Doc | None:
        clause = self._visibility_clause(visibility)
        stmt = select(docs).where(docs.c.id == doc_id)
        if clause is not None:
            stmt = stmt.where(clause)
        with self._engine.connect() as conn:
            row = conn.execute(stmt).one_or_none()
            if row is None:
                return None
            doc = self._row_to_doc(conn, row)
            return doc.model_copy(update={"grants": self._grants_for(conn, row.id)})

    def get_doc_by_normalized_url(self, url_normalized: str) -> Doc | None:
        with self._engine.connect() as conn:
            # Canonical dedup rule: among rows sharing a url_normalized, prefer
            # the active row, then break ties by earliest created_at (id as a
            # final deterministic tiebreak). This keeps a single stable "live"
            # row for a URL even when older rows have been soft-removed
            # (active=False, row retained). Without the `active` preference,
            # once the earliest row is soft-removed every re-ingest rediscovers
            # that dead row, skips the merge, and inserts another active
            # duplicate (bug #5). The in-memory adapter and the partial unique
            # index (url_normalized WHERE active) enforce this same rule.
            row = conn.execute(
                select(docs)
                .where(docs.c.url_normalized == url_normalized)
                .order_by(docs.c.active.desc(), docs.c.created_at, docs.c.id)
                .limit(1)
            ).first()
            return self._row_to_doc(conn, row) if row else None

    def get_doc_by_google_file_id(self, file_id: str) -> Doc | None:
        with self._engine.connect() as conn:
            return self._get_doc_by_google_file_id(conn, file_id)

    def _get_doc_by_google_file_id(self, conn, file_id: str) -> Doc | None:
        row = conn.execute(
            select(docs)
            .where(
                or_(
                    *(
                        func.substring(docs.c.url_normalized, p) == file_id
                        for p in GOOGLE_ID_PATTERNS
                    )
                )
            )
            .order_by(docs.c.active.desc(), docs.c.created_at, docs.c.id)
            .limit(1)
        ).first()
        return self._row_to_doc(conn, row) if row else None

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
        stmt = select(docs)
        conditions = []
        if active_only:
            conditions.append(docs.c.active.is_(True))
        if owning_team_id is not None:
            conditions.append(docs.c.owning_team_id == owning_team_id)
        if owning_person_id is not None:
            conditions.append(docs.c.owning_person_id == owning_person_id)
        if source_id is not None:
            conditions.append(docs.c.source_id == source_id)
        if has_content is not None:
            row_exists = (
                select(doc_content.c.doc_id).where(doc_content.c.doc_id == docs.c.id).exists()
            )
            conditions.append(row_exists if has_content else ~row_exists)
        clause = self._visibility_clause(visibility)
        if clause is not None:
            conditions.append(clause)
        if tag is not None:
            stmt = stmt.where(docs.c.id.in_(select(doc_tags.c.doc_id).where(doc_tags.c.tag == tag)))
        if conditions:
            stmt = stmt.where(and_(*conditions))
        stmt = stmt.order_by(docs.c.created_at)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
            # Hydrate all tags in one batched query (grouped in memory) instead
            # of a per-doc SELECT — same precedent as the batched grant lookup.
            # grants are intentionally omitted here (left as []) to avoid an
            # N+1 grant lookup per doc; only get_doc hydrates grants.
            ids = [r.id for r in rows]
            tags_by_doc: dict[UUID, list[str]] = {}
            if ids:
                tag_rows = conn.execute(
                    select(doc_tags.c.doc_id, doc_tags.c.tag)
                    .where(doc_tags.c.doc_id.in_(ids))
                    .order_by(doc_tags.c.tag)
                ).all()
                for tr in tag_rows:
                    tags_by_doc.setdefault(tr.doc_id, []).append(tr.tag)
            return [self._row_to_doc(conn, r, tags_by_doc.get(r.id, [])) for r in rows]

    def update_doc(self, doc_id: UUID, values: dict, *, actor: str) -> Doc | None:
        patch = dict(values)
        patch["updated_at"] = _now()
        patch["updated_by"] = actor
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    update(docs)
                    .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                    .values(**patch)
                    .returning(docs)
                ).one_or_none()
                return self._row_to_doc(conn, row) if row else None
        except SQLAlchemyError as exc:
            if "content_snapshot" in patch:
                raise ContentStorageError(
                    f"document metadata write failed ({type(exc).__name__})"
                ) from None
            raise

    def add_tag(self, doc_id: UUID, tag: str) -> bool:
        with self._engine.begin() as conn:
            exists = conn.execute(
                select(docs.c.id)
                .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                .with_for_update()
            ).one_or_none()
            if exists is None:
                return False
            already = conn.execute(
                select(doc_tags.c.tag).where(doc_tags.c.doc_id == doc_id, doc_tags.c.tag == tag)
            ).one_or_none()
            if already is None:
                conn.execute(insert(doc_tags).values(doc_id=doc_id, tag=tag))
            return True

    def remove_tag(self, doc_id: UUID, tag: str) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                delete(doc_tags).where(doc_tags.c.doc_id == doc_id, doc_tags.c.tag == tag)
            )
            return result.rowcount > 0

    def add_grant(self, doc_id, *, grantee_type, grantee_id, actor) -> bool:
        with self._engine.begin() as conn:
            exists = conn.execute(
                select(docs.c.id)
                .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                .with_for_update()
            ).one_or_none()
            if exists is None:
                return False
            already = conn.execute(
                select(doc_grants.c.id).where(
                    doc_grants.c.doc_id == doc_id,
                    doc_grants.c.origin == "manual",
                    doc_grants.c.grantee_type == grantee_type,
                    doc_grants.c.grantee_id.is_(None)
                    if grantee_id is None
                    else doc_grants.c.grantee_id == grantee_id,
                )
            ).one_or_none()
            if already is None:
                # Select-then-insert has a race under concurrency: two callers
                # can both pass the existence check above and one hits the
                # unique index. Use a SAVEPOINT so a duplicate-insert error
                # only rolls back the insert, not the whole transaction, and
                # is treated as idempotent success.
                try:
                    with conn.begin_nested():
                        conn.execute(
                            insert(doc_grants).values(
                                doc_id=doc_id,
                                grantee_type=grantee_type,
                                grantee_id=grantee_id,
                                created_by=actor,
                                origin="manual",
                            )
                        )
                except IntegrityError:
                    pass  # concurrent insert of the same grant — idempotent success
            return True

    def remove_grant(self, doc_id, *, grantee_type, grantee_id) -> bool:
        with self._engine.begin() as conn:
            result = conn.execute(
                delete(doc_grants).where(
                    doc_grants.c.doc_id == doc_id,
                    doc_grants.c.origin == "manual",
                    doc_grants.c.grantee_type == grantee_type,
                    doc_grants.c.grantee_id.is_(None)
                    if grantee_id is None
                    else doc_grants.c.grantee_id == grantee_id,
                )
            )
            return result.rowcount > 0

    def list_grants(self, doc_id) -> list[DocGrant]:
        with self._engine.connect() as conn:
            return self._grants_for(conn, doc_id)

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
        with self._engine.begin() as conn:
            if email_submission_id is not None and expected_email_version is not None:
                sub_row = (
                    conn.execute(
                        select(email_submissions.c.version, email_submissions.c.removed_at)
                        .where(email_submissions.c.submission_id == email_submission_id)
                        .with_for_update()
                    )
                    .mappings()
                    .one_or_none()
                )
                if (
                    sub_row is None
                    or sub_row["removed_at"] is not None
                    or sub_row["version"] != expected_email_version
                ):
                    raise StaleEmailSubmission("email submission changed during refresh")
            # Serialize complete replacements even when no grant rows exist yet.
            exists = conn.execute(
                select(docs.c.id)
                .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                .with_for_update()
            ).one_or_none()
            if exists is None:
                return False
            conn.execute(
                delete(doc_grants).where(
                    doc_grants.c.doc_id == doc_id,
                    doc_grants.c.origin == origin,
                )
            )
            for grant in grants:
                conn.execute(
                    insert(doc_grants).values(
                        doc_id=doc_id,
                        grantee_type=grant.grantee_type,
                        grantee_id=grant.grantee_id,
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
                )
            conn.execute(
                update(docs)
                .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                .values(
                    source_access_synced_at=synced_at,
                    source_access_attempted_at=synced_at,
                    updated_at=synced_at,
                    updated_by=actor,
                )
            )
            return True

    def upsert_doc_content(
        self, doc_id: UUID, *, content_text: str, content_hash: str, fetched_at: datetime | None
    ) -> None:
        now = _now()
        try:
            with self._engine.begin() as conn:
                current = conn.execute(
                    select(docs.c.purged_at).where(docs.c.id == doc_id).with_for_update()
                ).one_or_none()
                if current is not None and current.purged_at is not None:
                    return
                conn.execute(
                    pg_insert(doc_content)
                    .values(
                        doc_id=doc_id,
                        content_text=content_text,
                        content_hash=content_hash,
                        fetched_at=fetched_at,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[doc_content.c.doc_id],
                        set_={
                            "content_text": content_text,
                            "content_hash": content_hash,
                            "fetched_at": fetched_at,
                            "updated_at": now,
                        },
                    )
                )
        except SQLAlchemyError as exc:
            # Never propagate bound SQL parameters (which include content_text).
            raise ContentStorageError(
                f"document content write failed ({type(exc).__name__})"
            ) from None

    def get_doc_content(self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL) -> str | None:
        # Joined to `docs` because _visibility_clause builds its predicate from
        # docs columns (owning_*) and a correlated EXISTS over doc_grants.
        clause = self._visibility_clause(visibility)
        stmt = (
            select(doc_content.c.content_text)
            .select_from(doc_content.join(docs, docs.c.id == doc_content.c.doc_id))
            .where(doc_content.c.doc_id == doc_id)
        )
        if clause is not None:
            stmt = stmt.where(clause)
        with self._engine.connect() as conn:
            row = conn.execute(stmt).one_or_none()
            return row.content_text if row is not None else None

    def get_doc_content_meta(
        self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL
    ) -> DocContentMeta | None:
        # Joined to `docs` because _visibility_clause builds its predicate from
        # docs columns (owning_*) and a correlated EXISTS over doc_grants.
        clause = self._visibility_clause(visibility)
        stmt = (
            select(doc_content.c.content_hash, doc_content.c.fetched_at)
            .select_from(doc_content.join(docs, docs.c.id == doc_content.c.doc_id))
            .where(doc_content.c.doc_id == doc_id)
        )
        if clause is not None:
            stmt = stmt.where(clause)
        with self._engine.connect() as conn:
            row = conn.execute(stmt).one_or_none()
            if row is None:
                return None
            return DocContentMeta(content_hash=row.content_hash, fetched_at=row.fetched_at)

    def replace_doc_chunks(self, doc_id: UUID, chunks: list[DocChunk]) -> bool:
        validated = validate_doc_chunks(chunks)
        with self._engine.begin() as conn:
            # Lock the parent even when no chunks exist yet. Concurrent writers
            # serialize here before deleting/inserting, so sets cannot mix.
            existing = conn.execute(
                select(docs.c.id)
                .where(docs.c.id == doc_id, docs.c.purged_at.is_(None))
                .with_for_update()
            ).scalar_one_or_none()
            if existing is None:
                return False
            self._write_chunks(conn, doc_id, validated)
        return True

    def replace_doc_chunks_if_current(
        self,
        doc_id: UUID,
        expected_content_hash: str,
        chunks: list[DocChunk],
        *,
        expected_title_hash: str,
    ) -> bool:
        validated = validate_chunks_for_content(chunks, expected_content_hash, expected_title_hash)
        with self._engine.begin() as conn:
            # Same parent lock as replace_doc_chunks, so chunk writers serialize.
            doc = conn.execute(
                select(docs.c.active, docs.c.title).where(docs.c.id == doc_id).with_for_update()
            ).one_or_none()
            if (
                doc is None
                or not doc.active
                or content_hash(doc.title or "") != expected_title_hash
            ):
                return False
            # Also lock the content row: upsert_doc_content never touches
            # `docs`, so only this lock makes it wait until the check and the
            # write commit together. A newer upsert then lands after us and
            # its own indexing trigger replaces this set.
            current_hash = conn.execute(
                select(doc_content.c.content_hash)
                .where(doc_content.c.doc_id == doc_id)
                .with_for_update()
            ).scalar_one_or_none()
            if current_hash != expected_content_hash:
                return False
            self._write_chunks(conn, doc_id, validated, keep_other_models=True)
        return True

    @staticmethod
    def _write_chunks(
        conn, doc_id: UUID, validated: list[DocChunk], *, keep_other_models: bool = False
    ) -> None:
        stmt = delete(doc_chunks).where(doc_chunks.c.doc_id == doc_id)
        # An empty set clears every model: there is no text left to embed.
        if keep_other_models and validated:
            stmt = stmt.where(doc_chunks.c.embedding_model == validated[0].embedding_model)
        conn.execute(stmt)
        if validated:
            conn.execute(
                insert(doc_chunks),
                [{"doc_id": doc_id, **chunk.model_dump()} for chunk in validated],
            )

    def clear_doc_chunks_if_unindexable(self, doc_id: UUID) -> bool:
        with self._engine.begin() as conn:
            # Share the chunk writers' parent lock and recheck eligibility
            # after acquiring it. A newer successful index must survive a
            # cleanup based on an old inactive/contentless snapshot.
            active = conn.execute(
                select(docs.c.active).where(docs.c.id == doc_id).with_for_update()
            ).scalar_one_or_none()
            if active is None:
                return True
            if active:
                content_id = conn.execute(
                    select(doc_content.c.doc_id).where(doc_content.c.doc_id == doc_id)
                ).scalar_one_or_none()
                if content_id is not None:
                    return False
            conn.execute(delete(doc_chunks).where(doc_chunks.c.doc_id == doc_id))
        return True

    def delete_doc_content(self, doc_id: UUID, *, expected: DocContentMeta | None) -> bool:
        with self._engine.begin() as conn:
            # The chunk writers' parent lock: no index write can interleave.
            existing = conn.execute(
                select(docs.c.id).where(docs.c.id == doc_id).with_for_update()
            ).scalar_one_or_none()
            if existing is None:
                return False
            row = conn.execute(
                select(doc_content.c.content_hash, doc_content.c.fetched_at)
                .where(doc_content.c.doc_id == doc_id)
                .with_for_update()
            ).one_or_none()
            current = DocContentMeta(**row._mapping) if row is not None else None
            if current != expected:
                return False
            conn.execute(delete(doc_chunks).where(doc_chunks.c.doc_id == doc_id))
            conn.execute(delete(doc_content).where(doc_content.c.doc_id == doc_id))
        return True

    def get_doc_index_states(self, doc_id: UUID) -> dict[str, DocIndexState]:
        # One hash per set (validate_doc_chunks), so min() just picks the
        # shared value.
        stmt = (
            select(
                func.min(doc_chunks.c.source_content_hash).label("source_content_hash"),
                func.min(doc_chunks.c.source_title_hash).label("source_title_hash"),
                doc_chunks.c.embedding_model,
                func.count().label("chunk_count"),
            )
            .where(doc_chunks.c.doc_id == doc_id)
            .group_by(doc_chunks.c.embedding_model)
            .order_by(doc_chunks.c.embedding_model)
        )
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).mappings()
            return {row["embedding_model"]: DocIndexState(**row) for row in rows}

    def delete_doc_chunks_except(self, doc_id: UUID, keep_models: Sequence[str]) -> bool:
        with self._engine.begin() as conn:
            # The chunk writers' parent lock.
            conn.execute(select(docs.c.id).where(docs.c.id == doc_id).with_for_update())
            result = conn.execute(
                delete(doc_chunks).where(
                    doc_chunks.c.doc_id == doc_id,
                    doc_chunks.c.embedding_model.not_in(list(keep_models)),
                )
            )
        return result.rowcount > 0

    def list_docs_for_indexing(
        self,
        *,
        models: Sequence[str],
        stale_only: bool = True,
        after: UUID | None = None,
        limit: int = 100,
    ) -> list[UUID]:
        has_content = doc_content.c.doc_id.is_not(None)
        has_chunks = exists().where(doc_chunks.c.doc_id == docs.c.id)
        wanted = and_(docs.c.active.is_(True), has_content)
        if stale_only:
            title_hash = func.encode(
                func.sha256(func.convert_to(func.coalesce(docs.c.title, ""), "UTF8")), "hex"
            )

            # One hash pair per set, so any row of a model's set speaks for it.
            # A NULL (unknown) title hash never matches, so it stays due.
            def current_set(model: str):
                return exists().where(
                    doc_chunks.c.doc_id == docs.c.id,
                    doc_chunks.c.embedding_model == model,
                    doc_chunks.c.source_content_hash == doc_content.c.content_hash,
                    doc_chunks.c.source_title_hash == title_hash,
                )

            other_model = exists().where(
                doc_chunks.c.doc_id == docs.c.id,
                doc_chunks.c.embedding_model.not_in(list(models)),
            )
            # Whitespace-only text has nothing to embed: indexing it clears its
            # chunks and records nothing, so it is listed only while it has some.
            has_text = doc_content.c.content_text.regexp_match(_HAS_NON_WHITESPACE)
            wanted = and_(
                wanted,
                or_(*(~current_set(model) for model in models), other_model),
                or_(has_chunks, has_text),
            )
        orphaned = and_(has_chunks, or_(docs.c.active.is_(False), ~has_content))
        stmt = (
            select(docs.c.id)
            .select_from(docs.outerjoin(doc_content, doc_content.c.doc_id == docs.c.id))
            .where(or_(wanted, orphaned))
            .order_by(docs.c.id)
            .limit(limit)
        )
        if after is not None:
            stmt = stmt.where(docs.c.id > after)
        with self._engine.connect() as conn:
            return list(conn.execute(stmt).scalars())

    def source_freshness(
        self, source_ids: Sequence[str], model: str, since: datetime, now: datetime
    ) -> dict[str, int]:
        # A model set is replaced atomically and all its chunks share hashes.
        # Join ordinal zero so a multi-part document contributes exactly once.
        served = doc_chunks.alias("served")
        joined = (
            docs.join(sources, docs.c.source_id == sources.c.id)
            .outerjoin(doc_content, doc_content.c.doc_id == docs.c.id)
            .outerjoin(
                served,
                and_(
                    served.c.doc_id == docs.c.id,
                    served.c.embedding_model == model,
                    served.c.ordinal == 0,
                ),
            )
        )
        fetched = doc_content.c.fetched_at
        synced = docs.c.source_access_synced_at
        title_hash = func.encode(
            func.sha256(func.convert_to(func.coalesce(docs.c.title, ""), "UTF8")), "hex"
        )
        has_text = doc_content.c.content_text.regexp_match(_HAS_NON_WHITESPACE)
        conditions = {
            "content_current": and_(fetched > since, fetched <= now),
            "content_unknown": or_(fetched.is_(None), fetched > now),
            "access_current": and_(synced > since, synced <= now),
            "access_unknown": or_(synced.is_(None), synced > now),
            "index_current": or_(
                and_(~has_text, served.c.doc_id.is_(None)),
                and_(
                    has_text,
                    served.c.source_title_hash == title_hash,
                    served.c.source_content_hash == doc_content.c.content_hash,
                ),
            ),
            "index_unknown": or_(
                doc_content.c.doc_id.is_(None),
                and_(
                    has_text,
                    served.c.source_content_hash == doc_content.c.content_hash,
                    served.c.source_title_hash.is_(None),
                ),
            ),
        }
        stmt = (
            select(
                func.count().label("eligible"),
                *(
                    func.count().filter(condition).label(name)
                    for name, condition in conditions.items()
                ),
            )
            .select_from(joined)
            .where(docs.c.active, sources.c.content_fetch_enabled, docs.c.source_id.in_(source_ids))
        )
        with self._engine.connect() as conn:
            return dict(conn.execute(stmt).mappings().one())

    def get_index_coverage(self, models: Sequence[str]) -> IndexCoverage:
        indexable = and_(docs.c.active.is_(True), exists().where(doc_content.c.doc_id == docs.c.id))
        totals = select(
            doc_chunks.c.embedding_model,
            func.count(func.distinct(doc_chunks.c.doc_id)).label("docs"),
            func.count().label("chunks"),
            func.coalesce(func.sum(func.char_length(doc_chunks.c.chunk_text)), 0).label(
                "chunk_chars"
            ),
        ).group_by(doc_chunks.c.embedding_model)
        with self._engine.connect() as conn:
            indexable_docs = conn.execute(
                select(func.count()).select_from(docs).where(indexable)
            ).scalar_one()
            stored = {row.embedding_model: row for row in conn.execute(totals)}
            coverage = []
            for model in sorted({*stored, *models}):
                missing = conn.execute(
                    select(func.count())
                    .select_from(docs)
                    .where(
                        indexable,
                        exists().where(doc_chunks.c.doc_id == docs.c.id),
                        ~exists().where(
                            doc_chunks.c.doc_id == docs.c.id,
                            doc_chunks.c.embedding_model == model,
                        ),
                    )
                ).scalar_one()
                row = stored.get(model)
                coverage.append(
                    IndexModelCoverage(
                        model=model,
                        docs=row.docs if row else 0,
                        chunks=row.chunks if row else 0,
                        chunk_chars=row.chunk_chars if row else 0,
                        missing_docs=missing,
                    )
                )
        return IndexCoverage(indexable_docs=indexable_docs, models=coverage)

    def list_doc_chunks(
        self, doc_id: UUID, *, visibility: ActorContext = SEE_ALL
    ) -> list[DocChunk]:
        stmt = (
            select(*(doc_chunks.c[name] for name in DocChunk.model_fields))
            .select_from(doc_chunks.join(docs, docs.c.id == doc_chunks.c.doc_id))
            .where(doc_chunks.c.doc_id == doc_id)
            .order_by(doc_chunks.c.embedding_model, doc_chunks.c.ordinal)
        )
        clause = self._visibility_clause(visibility)
        if clause is not None:
            stmt = stmt.where(clause)
        with self._engine.connect() as conn:
            return [DocChunk(**row) for row in conn.execute(stmt).mappings()]

    # --- Sources ---

    def list_sources(self, *, active_only: bool = False) -> list[Source]:
        stmt = select(sources)
        if active_only:
            stmt = stmt.where(sources.c.active.is_(True))
        with self._engine.connect() as conn:
            return [_source_row_to_model(r) for r in conn.execute(stmt).all()]

    def get_source(self, source_id: str) -> Source | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(sources).where(sources.c.id == source_id)).one_or_none()
        return _source_row_to_model(row) if row else None

    # --- API keys (identical to team-tracking) ---

    def create_api_key(self, *, name, prefix, key_hash, scopes, actor) -> ApiKey:
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(api_keys)
                    .values(
                        name=name,
                        prefix=prefix,
                        key_hash=key_hash,
                        scopes=scopes,
                        created_by=actor,
                        updated_by=actor,
                    )
                    .returning(api_keys)
                ).one()
        except IntegrityError as e:
            raise ValueError(f"name or prefix already exists: {name!r} / {prefix!r}") from e
        return _api_key_row_to_model(row)

    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(api_keys).where(api_keys.c.prefix == prefix)).one_or_none()
        return _api_key_row_to_model(row) if row else None

    def get_api_key_hash(self, prefix: str) -> str | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(api_keys.c.key_hash).where(
                    api_keys.c.prefix == prefix,
                    api_keys.c.active.is_(True),
                    api_keys.c.revoked_at.is_(None),
                )
            ).one_or_none()
        return row.key_hash if row else None

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]:
        stmt = select(api_keys)
        if active_only:
            stmt = stmt.where(api_keys.c.active.is_(True), api_keys.c.revoked_at.is_(None))
        with self._engine.connect() as conn:
            return [_api_key_row_to_model(r) for r in conn.execute(stmt).all()]

    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        now = _now()
        with self._engine.begin() as conn:
            row = conn.execute(
                update(api_keys)
                .where(api_keys.c.id == api_key_id)
                .values(active=False, revoked_at=now, updated_at=now, updated_by=actor)
                .returning(api_keys)
            ).one_or_none()
        return _api_key_row_to_model(row) if row else None

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    update(api_keys).where(api_keys.c.id == api_key_id).values(last_used_at=_now())
                )
        except Exception:
            pass
