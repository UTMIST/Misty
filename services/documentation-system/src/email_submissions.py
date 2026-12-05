"""Durable forwarded-email intake, private Google Doc archival, sharing, removal, and indexing."""

from datetime import datetime, timedelta, timezone
from html import escape
import logging
import re
from uuid import UUID, uuid4

from contracts.directory import DirectoryClient, DirectoryUnavailable
from contracts.email import (
    EmailDocWriteError,
    EmailDocWriter,
    EmailInboxState,
    EmailPollResult,
    EmailRetryResult,
    EmailSubmission,
    GmailClient,
    GmailError,
    GmailInspectResult,
)
from contracts.embedder import Embedder
from contracts.storage import StorageAdapter
from src.indexing import index_doc
from src.source_access import resolve_google_permissions, source_grant_expiry

logger = logging.getLogger("documentation_system.audit")

TERMINAL_PERSISTENCE = {"not_applicable", "failed", "inaccessible", "removing", "removed"}


class EmailNotFound(Exception):
    """Submission does not exist or caller is not authorized to see it (maps to 404)."""


class EmailBadTeam(Exception):
    """Explicit team selection references a missing or inactive team (maps to 400)."""


class EmailForbidden(Exception):
    """Caller account is no longer an active directory member (maps to 403)."""


class EmailConflict(Exception):
    """State or team-sync precondition prevents applying the requested mutation (maps to 409)."""


def _reply_subject(subject: str | None) -> str:
    base = (subject or "Forwarded email").strip()
    if base.lower().startswith("re:"):
        return base[:500]
    return f"Re: {base}"[:500]


def render_email_title(submission: EmailSubmission) -> str:
    clean_subj = (
        re.sub(r"\s+", " ", (submission.subject or "(No subject)").strip()) or "(No subject)"
    )
    prefix = f"[Forwarded Email · {submission.received_at.strftime('%Y-%m-%d')}] "
    return f"{prefix}{clean_subj}"[:200]


def render_email_html(submission: EmailSubmission) -> str:
    """Render escaped, self-contained HTML for native Google Doc conversion.

    Never emits external images, stylesheets, or active markup; embedded URLs
    stay plain escaped text so neither Misty nor Google fetches external resources.
    """

    def e(value) -> str:
        return escape(str(value), quote=True)

    payload = submission.pending_payload or {}
    forwarder_note = str(payload.get("forwarder_note") or "")
    forwarded_body = str(payload.get("forwarded_body") or "")
    omitted_attachments = list(payload.get("omitted_attachments") or [])
    claimed = dict(payload.get("untrusted_claimed_headers") or {})

    # Transport safety clamp well inside CreateEmailDoc's 4,000,000-character limit.
    was_clamped = False
    if len(forwarder_note) > 250_000:
        forwarder_note = forwarder_note[:250_000]
        was_clamped = True
    if len(forwarded_body) > 500_000:
        forwarded_body = forwarded_body[:500_000]
        was_clamped = True

    title = render_email_title(submission)
    subject_line = re.sub(r"\s+", " ", (submission.subject or "(No subject)").strip())
    received_iso = submission.received_at.isoformat()
    received_date = submission.received_at.strftime("%Y-%m-%d")
    submitter_name = submission.submitter_label or str(submission.submitter_person_id)

    notices: list[str] = []
    if submission.omitted_attachment_count or omitted_attachments:
        count = max(submission.omitted_attachment_count, len(omitted_attachments))
        notices.append(f"{count} attachment(s) were omitted; attachment extraction is not enabled.")
        for att in omitted_attachments[:50]:
            ctype = att.get("content_type", "application/octet-stream")
            size_b = att.get("size_bytes", 0)
            notices.append(f"Omitted attachment: {ctype} ({size_b} bytes)")
    if submission.truncated or was_clamped:
        notices.append(
            "Message text was truncated to Misty's extraction bound; archived text is partial."
        )
    for warning in submission.warnings:
        if warning != "attachments omitted":
            notices.append(f"Intake note: {warning}")
    notices.append(
        "Embedded links in this message were not fetched; permissions on linked documents remain separate."
    )

    claimed_items: list[str] = []
    for label, key in (
        ("Claimed From", "from_raw"),
        ("Claimed Date", "date_raw"),
        ("Claimed Subject", "subject_raw"),
        ("Claimed To", "to_raw"),
        ("Claimed Cc", "cc_raw"),
    ):
        val = claimed.get(key)
        if val:
            claimed_items.append(f"{label}: {val}")

    claimed_summary_parts = []
    if claimed.get("from_raw"):
        claimed_summary_parts.append(f"Claimed From: {claimed['from_raw'][:120]}")
    if claimed.get("date_raw"):
        claimed_summary_parts.append(f"Claimed Date: {claimed['date_raw'][:80]}")
    claimed_suffix = f" ({' · '.join(claimed_summary_parts)})" if claimed_summary_parts else ""

    parts = [
        "<html><body>",
        f"<h1>{e(title)}</h1>",
        "<h2>Provenance (Verified by Misty)</h2>",
        "<ul>",
        f"<li>Subject: {e(subject_line)}</li>",
        f"<li>Received at (UTC): {e(received_iso)}</li>",
        f"<li>Submitted by Verified Misty Member: {e(submitter_name)} "
        f"(Directory ID: {e(submission.submitter_person_id)}; Mail Auth: {e(submission.auth_mechanism)})</li>",
        f"<li>Submission ID: {e(submission.submission_id)}</li>",
        f"<li>Forward Delimiter Detected: {e('yes' if submission.delimiter_detected else 'no')}</li>",
        "</ul>",
        "<h2>Content Bounds and Omissions</h2>",
        "<ul>" + "".join(f"<li>{e(item)}</li>" for item in notices) + "</ul>",
        f"<h2>Forwarder Note (Verified Submitter: {e(submitter_name)} · Received {e(received_date)})</h2>",
    ]
    if forwarder_note.strip():
        parts.append(
            f"<pre>[Forwarder Note · Subject: {e(subject_line)} · Received: {e(received_date)}]\n"
            f"{e(forwarder_note)}</pre>"
        )
    else:
        parts.append("<p>(No separate forwarder note above the forwarded message.)</p>")

    parts.append(f"<h2>Quoted Correspondence — Untrusted Claimed Headers{e(claimed_suffix)}</h2>")
    parts.append(
        "<p>Claimed headers below come from quoted correspondence, are not cryptographically "
        "verified by Misty, and never grant access.</p>"
    )
    if claimed_items:
        parts.append("<ul>" + "".join(f"<li>{e(item)}</li>" for item in claimed_items) + "</ul>")
    if forwarded_body.strip():
        header_tag = (
            f"[Quoted Correspondence · Subject: {subject_line} · Received: {received_date}"
            + (f" · {' · '.join(claimed_summary_parts)}" if claimed_summary_parts else "")
            + "]"
        )
        parts.append(f"<pre>{e(header_tag)}\n{e(forwarded_body)}</pre>")
    else:
        parts.append("<p>(No quoted correspondence body.)</p>")

    parts.append(
        f"<p>Archived privately for the verified submitter by Misty. "
        f"Submission ID {e(submission.submission_id)}.</p></body></html>"
    )
    return "".join(parts)


def _render_receipt_body(submission: EmailSubmission) -> str:
    if submission.status == "rejected_oversize":
        return (
            "Misty could not accept your forwarded email because it exceeds the 5 MiB "
            "size limit.\n\n"
            f"Submission ID: {submission.submission_id}\n"
            f"Received at (UTC): {submission.received_at.isoformat()}\n"
            "Status: rejected_oversize\n\n"
            "Please forward a smaller message without large attachments."
        )

    lines = [
        "Misty received your forwarded email and recorded a durable receipt.",
        "",
        f"Submission ID: {submission.submission_id}",
        f"Received at (UTC): {submission.received_at.isoformat()}",
        f"Owner: {submission.submitter_label or submission.submitter_person_id}",
        f"Status: {submission.status} (persistence: {submission.persistence_status}, search: {submission.search_status})",
    ]
    if submission.doc_url:
        lines.append(f"Archived Google Doc (private to you by default): {submission.doc_url}")
    if submission.omitted_attachment_count:
        lines.append(
            f"Note: {submission.omitted_attachment_count} attachment(s) were omitted "
            "(message text only in this slice)."
        )
    if submission.truncated:
        lines.append("Note: Extracted message text was truncated to the 500,000-character limit.")
    lines.extend(
        [
            "",
            "This submission is private to your verified Misty identity by default. "
            "Quoted headers and forwarded text never grant team or channel access. "
            "Use `/email` in Discord to check status, confirm team sharing, revoke access, or remove it.",
        ]
    )
    return "\n".join(lines)


def _render_failure_body(submission: EmailSubmission) -> str:
    return (
        "Misty could not finish processing your forwarded email after retries.\n\n"
        f"Submission ID: {submission.submission_id}\n"
        f"Received at (UTC): {submission.received_at.isoformat()}\n"
        f"Status: failed ({submission.last_error or 'processing_failed'})\n\n"
        "You may forward the message again or contact a Misty admin with the Submission ID above."
    )


def _backoff_seconds(attempts: int) -> int:
    return min(3600, 60 * (2 ** max(0, attempts - 1)))


class EmailSubmissions:
    def __init__(
        self,
        storage: StorageAdapter,
        gmail: GmailClient | None,
        directory: DirectoryClient | None,
        settings,
        *,
        writer: EmailDocWriter | None = None,
        embedder: Embedder | None = None,
        target: Embedder | None = None,
        now=None,
    ) -> None:
        self.storage = storage
        self.gmail = gmail
        self.directory = directory
        self.settings = settings
        self.writer = writer
        self.embedder = embedder
        self.target = target
        self.now = now or (lambda: datetime.now(timezone.utc))

    def _expected_mailbox(self) -> str:
        return self.settings.email_mailbox_identity.strip().lower()

    # ------------------------------------------------------------------
    # Inbound polling & receipt notifications (#457)
    # ------------------------------------------------------------------

    def poll(
        self,
        *,
        limit: int = 25,
        max_pages: int = 5,
        page_token: str | None = None,
        advance_watermark: bool = True,
        actor: str,
        disconnected=None,
    ) -> EmailPollResult:
        if self.gmail is None or self.directory is None:
            raise GmailError("gmail_not_configured")

        now = self.now()
        # Expire >retention_days archived Google Docs cleanly before pruning DB rows.
        if self.writer is not None:
            retention_cutoff = now - timedelta(days=self.settings.email_submission_retention_days)
            for sub in self.storage.list_email_submissions():
                if (
                    sub.created_at <= retention_cutoff
                    and not sub.removed_at
                    and (sub.google_document_id is not None or sub.doc_id is not None)
                ):
                    self.remove(sub.submission_id, actor="retention")

        cleaned = self.storage.prune_expired_email_records(
            now=now,
            failed_payload_days=self.settings.email_failed_payload_days,
            retention_days=self.settings.email_submission_retention_days,
            actor=actor,
        )

        expected_mb = self._expected_mailbox()
        if expected_mb:
            active_mailbox = expected_mb
        else:
            # Resolve the connector's mailbox identity BEFORE choosing the query
            # boundary so a restarted poll with EMAIL_MAILBOX_IDENTITY unset still
            # loads its saved watermark and scan continuation.
            probe = self.gmail.list_messages(
                after_epoch_s=max(0, int(now.timestamp())),
                page_token=None,
                page_size=1,
            )
            active_mailbox = probe.mailbox_address.strip().lower()
            if not active_mailbox:
                raise GmailError("mailbox_mismatch")

        state = self.storage.get_email_inbox_state(active_mailbox)
        if state is not None and state.scan_after_at is not None:
            # Resume an in-progress (or pinned-after-deferral) scan with the exact
            # lower boundary persisted when the scan began.
            watermark_at = state.watermark_at
            after_dt = state.scan_after_at
            scan_started_at = state.scan_started_at or now
            cursor_token: str | None = (
                page_token if page_token is not None else state.scan_page_token
            )
            scan_had_failures = state.scan_had_failures
            scan_deferred_ids: set[str] = set(state.scan_deferred_ids)
            if state.scan_started_at is None:
                self.storage.save_email_inbox_state(
                    EmailInboxState(
                        mailbox_identity=active_mailbox,
                        watermark_at=watermark_at,
                        scan_after_at=after_dt,
                        scan_started_at=scan_started_at,
                        scan_page_token=cursor_token,
                        scan_had_failures=scan_had_failures,
                        scan_deferred_ids=sorted(scan_deferred_ids),
                    ),
                    actor=actor,
                )
        else:
            if state is not None:
                watermark_at = state.watermark_at
                after_dt = state.watermark_at - timedelta(
                    hours=self.settings.email_watermark_overlap_hours
                )
            else:
                # Persist the first scan's lower bound before processing so a deferred
                # message on poll #1 stays inside the window without widening on batch 2.
                after_dt = now - timedelta(hours=self.settings.email_initial_lookback_hours)
                watermark_at = after_dt
            scan_started_at = now
            cursor_token = page_token
            scan_had_failures = False
            scan_deferred_ids = set()
            self.storage.save_email_inbox_state(
                EmailInboxState(
                    mailbox_identity=active_mailbox,
                    watermark_at=watermark_at,
                    scan_after_at=after_dt,
                    scan_started_at=scan_started_at,
                    scan_page_token=cursor_token,
                    scan_had_failures=False,
                    scan_deferred_ids=[],
                ),
                actor=actor,
            )

        after_epoch = max(0, int(after_dt.timestamp()))

        counts: dict[str, int] = {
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
            "expired_cleaned": cleaned,
        }

        seen_tokens: set[str] = {cursor_token} if cursor_token is not None else set()
        resume_token: str | None = None
        inspected_unseen = 0
        pages = 0
        hit_budget = False
        restarted_from_bad_token = False

        while pages < max_pages and inspected_unseen < limit:
            if disconnected and disconnected():
                hit_budget = True
                resume_token = cursor_token
                break
            current_page_token = cursor_token
            try:
                page = self.gmail.list_messages(
                    after_epoch_s=after_epoch,
                    page_token=current_page_token,
                    page_size=min(100, max(10, limit)),
                )
            except GmailError as exc:
                if (
                    current_page_token is not None
                    and not restarted_from_bad_token
                    and not exc.uncertain
                    and exc.code
                    in {"gmail_400", "gmail_404", "gmail_not_found", "gmail_invalid_page_token"}
                ):
                    # Persisted Gmail pageToken expired or was rejected: clear it
                    # and restart from page 1 at the pinned scan_after_at boundary
                    # with processed-message deduplication.
                    restarted_from_bad_token = True
                    cursor_token = None
                    current_page_token = None
                    seen_tokens = set()
                    scan_deferred_ids.clear()
                    scan_had_failures = False
                    self.storage.save_email_inbox_state(
                        EmailInboxState(
                            mailbox_identity=active_mailbox,
                            watermark_at=watermark_at,
                            scan_after_at=after_dt,
                            scan_started_at=scan_started_at,
                            scan_page_token=None,
                            scan_had_failures=False,
                            scan_deferred_ids=[],
                        ),
                        actor=actor,
                    )
                    continue
                raise
            pages += 1
            mailbox = page.mailbox_address.strip().lower()
            if mailbox != active_mailbox:
                raise GmailError("mailbox_mismatch")

            counts["listed"] += len(page.messages)
            stopped_mid_page = False
            for ref in page.messages:
                if inspected_unseen >= limit or (disconnected and disconnected()):
                    hit_budget = True
                    stopped_mid_page = True
                    break
                if ref.message_id in scan_deferred_ids or self.storage.is_email_message_processed(
                    mailbox, ref.message_id
                ):
                    continue
                inspected_unseen += 1
                prev_failures = counts["directory_deferred"] + counts["inspect_failed"]
                self._process_one(mailbox, ref.message_id, counts=counts, actor=actor)
                if counts["directory_deferred"] + counts["inspect_failed"] > prev_failures:
                    scan_deferred_ids.add(ref.message_id)

            if stopped_mid_page:
                resume_token = current_page_token
                break
            if page.next_page_token is None:
                resume_token = None
                break
            if page.next_page_token in seen_tokens:
                raise GmailError("gmail_repeated_page_token")
            seen_tokens.add(page.next_page_token)
            cursor_token = page.next_page_token
            # scan_deferred_ids tracks page-local progress on the current page;
            # advancing to the next page resets it while scan_had_failures stays True.
            scan_deferred_ids.clear()
            if pages >= max_pages or inspected_unseen >= limit:
                hit_budget = True
                resume_token = cursor_token
                break

        if counts["directory_deferred"] > 0 or counts["inspect_failed"] > 0:
            scan_had_failures = True

        reached_end = not hit_budget and resume_token is None
        all_clean = reached_end and not scan_had_failures

        if not reached_end:
            # Persist continuation so the next batch or next scheduled run
            # resumes at resume_token with the same fixed scan boundary,
            # remembers any earlier deferral, and skips already-failed IDs
            # on the current page so poison pills cannot starve healthy mail.
            self.storage.save_email_inbox_state(
                EmailInboxState(
                    mailbox_identity=active_mailbox,
                    watermark_at=watermark_at,
                    scan_after_at=after_dt,
                    scan_started_at=scan_started_at,
                    scan_page_token=resume_token,
                    scan_had_failures=scan_had_failures,
                    scan_deferred_ids=sorted(scan_deferred_ids),
                ),
                actor=actor,
            )
        elif all_clean and advance_watermark:
            self.storage.save_email_inbox_state(
                EmailInboxState(
                    mailbox_identity=active_mailbox,
                    watermark_at=max(watermark_at, scan_started_at),
                    scan_after_at=None,
                    scan_started_at=None,
                    scan_page_token=None,
                    scan_had_failures=False,
                    scan_deferred_ids=[],
                ),
                actor=actor,
            )
        else:
            # Scan reached the final page with deferrals/failures (or caller
            # suppressed watermark advance): keep scan_after_at pinned so the
            # next scan restarts from page 1 without dropping deferred mail or
            # widening the initial lookback.
            self.storage.save_email_inbox_state(
                EmailInboxState(
                    mailbox_identity=active_mailbox,
                    watermark_at=watermark_at,
                    scan_after_at=after_dt,
                    scan_started_at=None,
                    scan_page_token=None,
                    scan_had_failures=False,
                    scan_deferred_ids=[],
                ),
                actor=actor,
            )

        if self.writer is not None:
            self.retry_due(limit=limit, actor=actor)
        self.retry_due_notifications(limit=limit, actor=actor, counts=counts)
        return EmailPollResult(
            **counts,
            complete=all_clean,
            has_more=not reached_end,
            next_page_token=resume_token,
        )

    def _process_one(
        self,
        mailbox: str,
        message_id: str,
        *,
        counts: dict[str, int],
        actor: str,
    ) -> None:
        try:
            inspected = self.gmail.inspect_message(message_id)
        except GmailError:
            counts["inspect_failed"] += 1
            return

        if inspected.mailbox_address.strip().lower() != mailbox:
            counts["inspect_failed"] += 1
            return

        now = self.now()
        if inspected.received_at <= now - timedelta(
            days=self.settings.email_submission_retention_days
        ):
            return
        cls = inspected.classification
        if cls in {"ignored_non_inbox", "ignored_loop", "rejected_unauthenticated"}:
            self.storage.record_processed_email_message(
                mailbox, message_id, outcome=cls, processed_at=now
            )
            counts[cls] += 1
            return

        sender = (inspected.verified_sender_email or "").strip().lower()
        if not sender or inspected.auth_mechanism is None:
            self.storage.record_processed_email_message(
                mailbox,
                message_id,
                outcome="rejected_unauthenticated",
                processed_at=now,
            )
            counts["rejected_unauthenticated"] += 1
            return

        try:
            member = self.directory.get_active_member_by_verified_email(sender)
        except DirectoryUnavailable:
            counts["directory_deferred"] += 1
            return

        if member is None:
            self.storage.record_processed_email_message(
                mailbox,
                message_id,
                outcome="ignored_unknown_sender",
                processed_at=now,
            )
            counts["ignored_unknown_sender"] += 1
            return

        submission = self._build_submission(mailbox, inspected, member, now=now, actor=actor)
        stored, created = self.storage.put_email_submission(submission)
        if not created:
            self.storage.record_processed_email_message(
                mailbox,
                message_id,
                outcome="duplicate_submission",
                processed_at=now,
                submission_id=stored.submission_id,
            )
            counts["duplicates"] += 1
            return

        outcome = "rejected_oversize" if stored.status == "rejected_oversize" else "accepted"
        self.storage.record_processed_email_message(
            mailbox,
            message_id,
            outcome=outcome,
            processed_at=now,
            submission_id=stored.submission_id,
        )
        counts[outcome] += 1
        if stored.status == "accepted" and self.writer is not None:
            self.advance_persistence(stored.submission_id)
        self._advance_slot(stored.submission_id, kind="receipt", actor=actor, counts=counts)

    def _build_submission(
        self,
        mailbox: str,
        inspected: GmailInspectResult,
        member,
        *,
        now: datetime,
        actor: str,
    ) -> EmailSubmission:
        is_oversize = inspected.classification == "rejected_oversize"
        payload = (
            None
            if is_oversize
            else {
                "forwarder_note": inspected.forwarder_note,
                "forwarded_body": inspected.forwarded_body,
                "omitted_attachments": [
                    a.model_dump(mode="json") for a in inspected.omitted_attachments
                ],
                "untrusted_claimed_headers": inspected.untrusted_claimed_headers.model_dump(
                    mode="json"
                ),
            }
        )
        return EmailSubmission(
            submission_id=uuid4(),
            mailbox_identity=mailbox,
            gmail_message_id=inspected.message_id,
            gmail_thread_id=inspected.thread_id,
            outer_message_id=inspected.outer_message_id,
            submitter_person_id=member.person_id,
            submitter_label=member.display_name,
            verified_sender_email=inspected.verified_sender_email.strip().lower(),
            auth_mechanism=inspected.auth_mechanism,
            received_at=inspected.received_at,
            subject=inspected.subject,
            status="rejected_oversize" if is_oversize else "accepted",
            persistence_status="not_applicable" if is_oversize else "pending",
            delimiter_detected=inspected.delimiter_detected,
            truncated=inspected.truncated,
            omitted_attachment_count=inspected.omitted_attachment_count,
            warnings=list(inspected.warnings),
            pending_payload=payload,
            receipt_status="pending",
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )

    # ------------------------------------------------------------------
    # Google Doc archival, reconciliation, indexing (#458, #460)
    # ------------------------------------------------------------------

    def _change(
        self, sub: EmailSubmission, *, actor: str = "email-records", live_at=None, **values
    ):
        return self.storage.change_email_submission(
            sub, values, actor=actor, now=self.now(), live_at=live_at
        )

    def _owns_lease(self, sub: EmailSubmission) -> bool:
        current = self.storage.get_email_submission(sub.submission_id)
        return (
            current is not None
            and current.version == sub.version
            and current.create_attempt_id == sub.create_attempt_id
            and current.create_lease_until is not None
            and current.create_lease_until > self.now()
            and not current.removed_at
        )

    def _adopt_doc(self, sub: EmailSubmission, document_id: str) -> EmailSubmission | None:
        if (
            not self._owns_lease(sub)
            or sub.google_document_id
            or document_id in sub.google_deletions
            or document_id in sub.removed_google_document_ids
        ):
            return None
        return self._change(
            sub,
            live_at=self.now(),
            google_document_id=document_id,
            doc_url=f"https://docs.google.com/document/d/{document_id}/edit",
            persistence_status="doc_created",
            pending_payload=None,
            last_error=None,
        )

    def _persistence_failure(
        self, sub: EmailSubmission, exc: EmailDocWriteError, *, creating: bool = False
    ) -> None:
        if not self._owns_lease(sub):
            return
        now = self.now()
        if exc.code == "writer_not_configured":
            self._change(
                sub,
                live_at=now,
                persistence_status="pending" if creating else sub.persistence_status,
                persistence_attempts=max(0, sub.persistence_attempts - 1),
                last_error="writer_not_configured",
                next_attempt_at=now + timedelta(minutes=15),
                create_lease_until=None,
            )
            return

        uncertain = creating and exc.uncertain
        exhausted = (not uncertain) and (
            sub.persistence_attempts >= self.settings.email_persistence_max_attempts
        )
        p_status = (
            "create_uncertain"
            if uncertain
            else "failed"
            if exhausted
            else ("pending" if creating else sub.persistence_status)
        )
        values: dict = {
            "persistence_status": p_status,
            "last_error": exc.code,
            "create_lease_until": sub.create_lease_until if uncertain else None,
            "next_attempt_at": (
                sub.create_lease_until
                if uncertain
                else now
                if exhausted
                else now + timedelta(seconds=min(3600, 30 * 2 ** min(sub.persistence_attempts, 7)))
            ),
        }
        if exhausted:
            values["status"] = "failed"
            values["failed_at"] = now
            if sub.failure_notice_status == "none":
                values["failure_notice_status"] = "pending"
        updated = self._change(sub, live_at=now, **values)
        logger.warning(
            "email.persistence_retry submission_id=%s status=%s attempts=%s code=%s",
            sub.submission_id,
            p_status,
            sub.persistence_attempts,
            exc.code,
        )
        if exhausted and updated is not None and self.gmail is not None:
            self._advance_slot(updated.submission_id, kind="failure_notice", actor="email-records")

    def _index(self, sub: EmailSubmission | None) -> None:
        if (
            self.embedder is None
            or not sub
            or sub.removed_at
            or not sub.doc_id
            or not sub.index_pending
        ):
            return
        outcome = index_doc(
            sub.doc_id,
            storage=self.storage,
            embedder=self.embedder,
            target=self.target,
        )
        pending = outcome.status in {"failed", "skipped"}
        now = self.now()
        self._change(
            sub,
            index_pending=pending,
            last_error="index_pending" if pending else None,
            next_attempt_at=now + timedelta(minutes=5)
            if pending
            else self._notification_due(sub, now=now),
        )
        if pending:
            logger.warning("email.index_pending submission_id=%s", sub.submission_id)

    def advance_persistence(self, submission_id: UUID, *, explicit: bool = False) -> None:
        if self.writer is None or self.directory is None:
            return
        sub = self.storage.get_email_submission(submission_id)
        if sub is None or sub.removed_at or sub.status == "rejected_oversize":
            return
        if sub.persistence_status in {"failed", "inaccessible"} and not explicit:
            return
        now = self.now()
        if sub.create_lease_until and sub.create_lease_until > now:
            return
        if (
            not explicit
            and sub.persistence_status != "pending"
            and sub.next_attempt_at
            and sub.next_attempt_at > now
        ):
            return
        if sub.persistence_status == "saved":
            self._index(sub)
            return
        if (
            sub.persistence_attempts >= self.settings.email_persistence_max_attempts
            and sub.persistence_status != "create_uncertain"
            and not explicit
        ):
            updated = self._change(
                sub,
                status="failed",
                persistence_status="failed",
                last_error="attempt_limit",
                failed_at=now,
                failure_notice_status=(
                    "pending" if sub.failure_notice_status == "none" else sub.failure_notice_status
                ),
                next_attempt_at=now,
            )
            if updated is not None and self.gmail is not None:
                self._advance_slot(
                    updated.submission_id, kind="failure_notice", actor="email-records"
                )
            return

        leased = self._change(
            sub,
            create_attempt_id=uuid4(),
            create_lease_until=now + timedelta(seconds=self.settings.email_doc_create_lease_s),
            persistence_status="creating" if not sub.google_document_id else "doc_created",
            persistence_attempts=sub.persistence_attempts + 1,
            next_reconcile_at=now + timedelta(hours=1),
        )
        if leased is None:
            return
        sub = leased
        creating = not sub.google_document_id
        try:
            if creating:
                matches = self.writer.search(sub.submission_id)
                if not self._owns_lease(sub):
                    return
                matches = [
                    f
                    for f in matches
                    if f.document_id not in sub.google_deletions
                    and f.document_id not in sub.removed_google_document_ids
                ]
                candidates = sorted(
                    (f for f in matches if not f.trashed),
                    key=lambda f: (f.created_at, f.document_id),
                )
                if candidates:
                    sub = self._adopt_doc(sub, candidates[0].document_id)
                elif matches:
                    raise EmailDocWriteError("trashed_matches_require_admin")
                elif not sub.pending_payload:
                    raise EmailDocWriteError("payload_unavailable")
                else:
                    doc_id_str = self.writer.create(
                        submission_id=sub.submission_id,
                        attempt_id=sub.create_attempt_id,
                        title=render_email_title(sub),
                        html=render_email_html(sub),
                    )
                    sub = self._adopt_doc(sub, doc_id_str)
                if sub is None:
                    return
                creating = False

            if not self._owns_lease(sub):
                return

            # Confirm whether submitter is still active before granting personal Drive access.
            is_active = self.directory.is_person_active(sub.submitter_person_id)
            if is_active != sub.submitter_share_active:
                sub = self._change(sub, live_at=self.now(), submitter_share_active=is_active)
                if sub is None:
                    return

            target_submitter = sub.verified_sender_email if sub.submitter_share_active else None
            self.writer.share(sub.google_document_id, target_submitter, sub.audience_group_emails)
            if not self._owns_lease(sub):
                return
            sub = self._change(sub, live_at=self.now(), persistence_status="shared")
            if sub is None or not self._owns_lease(sub):
                return
            result = self.writer.fetch(sub.google_document_id)
            if not self._owns_lease(sub):
                return
            if result.permissions is None:
                raise EmailDocWriteError("missing_acl")
            resolved = resolve_google_permissions(result.permissions, self.directory)
            cataloged = self.storage.catalog_email_submission(
                sub,
                result,
                resolved.grants,
                expires_at=source_grant_expiry(
                    self.now(), self.settings.source_access_max_age_hours
                ),
                actor="email-records",
            )
            if cataloged:
                self._index(self.storage.get_email_submission(submission_id))
        except EmailDocWriteError as exc:
            if exc.code == "unexpected_acl" and sub and sub.google_document_id:
                self.remove(sub.submission_id, actor="security:unexpected_acl")
            elif sub is not None:
                self._persistence_failure(sub, exc, creating=creating)
        except Exception:
            if sub is not None:
                self._persistence_failure(
                    sub, EmailDocWriteError("persistence_unavailable"), creating=creating
                )
        finally:
            current = self.storage.get_email_submission(submission_id)
            if (
                current
                and sub
                and current.create_attempt_id == sub.create_attempt_id
                and not current.removed_at
            ):
                if current.persistence_status != "create_uncertain":
                    self._change(current, create_lease_until=None)

    # ------------------------------------------------------------------
    # Explicit team sharing, revocation, departure & removal (#459)
    # ------------------------------------------------------------------

    def update_sharing(
        self,
        submission_id: UUID,
        *,
        caller_person_id: UUID,
        team_ids: list[UUID],
        actor: str,
    ) -> EmailSubmission:
        if self.directory is None:
            raise DirectoryUnavailable("directory unavailable")
        if self.writer is None:
            raise EmailDocWriteError("writer_not_configured")

        sub = self.storage.get_email_submission(submission_id)
        if sub is None or sub.submitter_person_id != caller_person_id:
            raise EmailNotFound("email submission not found")
        if (
            sub.removed_at is not None
            or sub.status in {"rejected_oversize", "failed", "removed"}
            or sub.persistence_status in {"failed", "inaccessible", "removing", "removed"}
        ):
            raise EmailConflict(
                f"cannot update sharing while submission is {sub.persistence_status}"
            )

        if not self.directory.is_person_active(caller_person_id):
            self._reconcile_departure(sub.submission_id, actor="departure-check")
            raise EmailForbidden("submitter account is no longer active")

        ordered_ids = list(dict.fromkeys(team_ids))
        resolved_teams = self.directory.resolve_teams_for_sharing(ordered_ids)
        for tid in ordered_ids:
            target = resolved_teams.get(tid)
            if target is None or not target.active:
                raise EmailBadTeam(f"team not found or inactive: {tid}")
            if not target.synced_group_email:
                raise EmailConflict(
                    f"team '{target.label}' does not have a healthy synced Google Group"
                )

        sorted_targets = sorted(
            (resolved_teams[tid] for tid in ordered_ids),
            key=lambda item: (item.slug, str(item.team_id)),
        )
        new_team_ids = [t.team_id for t in sorted_targets]
        new_team_labels = [t.label for t in sorted_targets]
        new_group_emails = [t.synced_group_email for t in sorted_targets if t.synced_group_email]

        if not sub.google_document_id:
            self.advance_persistence(submission_id, explicit=True)
            sub = self.storage.get_email_submission(submission_id)
            if sub is None or sub.removed_at:
                raise EmailConflict("email submission was removed")
            if not sub.google_document_id:
                raise EmailConflict(
                    "email archive Google Doc is still being created; retry shortly"
                )

        now = self.now()
        if sub.create_lease_until and sub.create_lease_until > now:
            raise EmailConflict("another persistence operation is in progress")

        leased = self._change(
            sub,
            actor=actor,
            create_attempt_id=uuid4(),
            create_lease_until=now + timedelta(seconds=self.settings.email_doc_create_lease_s),
        )
        if leased is None:
            raise EmailConflict("email submission was modified concurrently; retry")

        try:
            self.writer.share(
                leased.google_document_id,
                leased.verified_sender_email,
                new_group_emails,
            )
            result = self.writer.fetch(leased.google_document_id)
            if result.permissions is None:
                raise EmailDocWriteError("missing_acl")
            resolved = resolve_google_permissions(result.permissions, self.directory)
            granted_team_ids = {g.grantee_id for g in resolved.grants if g.grantee_type == "team"}
            if not set(new_team_ids).issubset(granted_team_ids):
                raise EmailDocWriteError("sharing_incomplete")

            updated = self._change(
                leased,
                actor=actor,
                live_at=self.now(),
                submitter_share_active=True,
                audience_team_ids=new_team_ids,
                audience_team_labels=new_team_labels,
                audience_group_emails=new_group_emails,
                next_reconcile_at=self.now() + timedelta(hours=1),
            )
            if updated is None:
                raise EmailConflict("email submission changed during sharing")

            cataloged = self.storage.catalog_email_submission(
                updated,
                result,
                resolved.grants,
                expires_at=source_grant_expiry(
                    self.now(), self.settings.source_access_max_age_hours
                ),
                actor=actor,
            )
            if cataloged:
                self._index(self.storage.get_email_submission(submission_id))
        except EmailDocWriteError as exc:
            if exc.code == "unexpected_acl":
                self.remove(submission_id, actor="security:unexpected_acl")
            else:
                cur = self.storage.get_email_submission(submission_id)
                if cur and not cur.removed_at:
                    self._change(cur, actor=actor, next_reconcile_at=self.now())
            raise
        finally:
            cur = self.storage.get_email_submission(submission_id)
            if cur and cur.create_attempt_id == leased.create_attempt_id and not cur.removed_at:
                self._change(cur, actor=actor, create_lease_until=None)

        final = self.storage.get_email_submission(submission_id)
        if final is None:
            raise EmailNotFound("email submission not found")
        return final

    def _reconcile_departure(self, submission_id: UUID, *, actor: str) -> None:
        if self.writer is None or self.directory is None:
            return
        sub = self.storage.get_email_submission(submission_id)
        if sub is None or sub.removed_at or not sub.submitter_share_active:
            return
        if not sub.google_document_id:
            self._change(sub, actor=actor, submitter_share_active=False)
            return
        self.writer.share(sub.google_document_id, None, sub.audience_group_emails)
        result = self.writer.fetch(sub.google_document_id)
        if result.permissions is None:
            raise EmailDocWriteError("missing_acl")
        resolved = resolve_google_permissions(result.permissions, self.directory)
        updated = self._change(sub, actor=actor, submitter_share_active=False)
        if updated is not None:
            if self.storage.catalog_email_submission(
                updated,
                result,
                resolved.grants,
                expires_at=source_grant_expiry(
                    self.now(), self.settings.source_access_max_age_hours
                ),
                actor=actor,
            ):
                self._index(self.storage.get_email_submission(submission_id))

    def _delete_doc(
        self, submission_id: UUID, document_id: str, *, cleanup_attempt: UUID | None = None
    ) -> None:
        while True:
            current = self.storage.get_email_submission(submission_id)
            if current is None:
                return
            if current.google_deletions.get(document_id) == "confirmed" or (
                current.google_document_id == document_id and current.google_deleted_at
            ):
                return
            if cleanup_attempt is not None and (
                current.create_attempt_id != cleanup_attempt
                or not current.create_lease_until
                or current.create_lease_until <= self.now()
            ):
                return
            if document_id in current.google_deletions:
                break
            if (
                self._change(
                    current,
                    google_deletions=current.google_deletions | {document_id: "pending"},
                )
                is not None
            ):
                break
        self.writer.delete(document_id)
        while True:
            current = self.storage.get_email_submission(submission_id)
            if current is None:
                return
            values: dict = {
                "google_deletions": current.google_deletions | {document_id: "confirmed"}
            }
            if current.google_document_id == document_id and not current.google_deleted_at:
                values["google_deleted_at"] = self.now()
            if self._change(current, **values) is not None:
                return

    def remove(
        self,
        submission_id: UUID,
        *,
        actor: str,
        caller_person_id: UUID | None = None,
    ) -> EmailSubmission | None:
        sub = self.storage.get_email_submission(submission_id)
        if sub is None or (
            caller_person_id is not None and sub.submitter_person_id != caller_person_id
        ):
            return None
        if sub.persistence_status == "removed" and "pending" not in sub.google_deletions.values():
            return self.storage.purge_email_submission_catalog(submission_id, [], actor=actor)

        now = self.now()
        while not sub.removed_at:
            updated = self.storage.change_email_submission(
                sub,
                {
                    "removed_at": now,
                    "removed_by": actor,
                    "status": "removed",
                    "persistence_status": "removing",
                    "create_attempt_id": uuid4(),
                    "create_lease_until": None,
                    "index_pending": False,
                    "pending_payload": None,
                    "subject": None,
                    "submitter_label": None,
                    "submitter_share_active": False,
                    "audience_team_ids": [],
                    "audience_team_labels": [],
                    "audience_group_emails": [],
                    "next_reconcile_at": now,
                },
                actor=actor,
                now=now,
            )
            sub = (
                updated if updated is not None else self.storage.get_email_submission(submission_id)
            )
            if sub is None:
                return None

        # Immediately purge catalog content, chunks, and grants before external calls.
        sub = self.storage.purge_email_submission_catalog(submission_id, [], actor=actor)
        if self.writer is None:
            if not sub.google_document_id:
                return self._change(
                    sub,
                    actor=actor,
                    doc_url=None,
                    persistence_status="removed",
                    last_error=None,
                    next_reconcile_at=None,
                )
            return sub

        try:
            matches = self.writer.search(submission_id)
            ids = {m.document_id for m in matches}
            sub = self.storage.purge_email_submission_catalog(
                submission_id, sorted(ids), actor=actor
            )
            ids.update(sub.removed_google_document_ids)
            if sub.google_document_id and not sub.google_deleted_at:
                ids.add(sub.google_document_id)
            for file_id in sorted(ids, key=lambda fid: (fid != sub.google_document_id, fid)):
                self._delete_doc(submission_id, file_id)
        except Exception:
            cur = self.storage.get_email_submission(submission_id)
            if cur is not None:
                self._change(
                    cur,
                    actor=actor,
                    persistence_status="removing",
                    last_error=(
                        "unexpected_acl_removal_pending"
                        if cur.removed_by == "security:unexpected_acl"
                        else "removal_pending"
                    ),
                    next_reconcile_at=self.now() + timedelta(hours=1),
                )
            return self.storage.get_email_submission(submission_id)

        cur = self.storage.get_email_submission(submission_id)
        if cur is None:
            return None
        return self._change(
            cur,
            actor=actor,
            subject=None,
            submitter_label=None,
            pending_payload=None,
            submitter_share_active=False,
            audience_team_ids=[],
            audience_team_labels=[],
            audience_group_emails=[],
            doc_url=None,
            persistence_status="removed",
            last_error="unexpected_acl" if actor == "security:unexpected_acl" else None,
            next_reconcile_at=self.now() + timedelta(hours=1),
        )

    def reconcile(self, submission_id: UUID) -> None:
        if self.writer is None:
            return
        sub = self.storage.get_email_submission(submission_id)
        now = self.now()
        if not sub or not sub.next_reconcile_at or sub.next_reconcile_at > now:
            return
        if sub.create_lease_until and sub.create_lease_until > now:
            return
        leased = self._change(
            sub,
            create_attempt_id=uuid4(),
            create_lease_until=now + timedelta(seconds=self.settings.email_doc_create_lease_s),
        )
        if leased is None:
            return
        sub = leased
        error = None
        try:
            if sub.removed_at:
                sub = self.storage.purge_email_submission_catalog(
                    submission_id, [], actor="email-reconcile"
                )
            matches = self.writer.search(sub.submission_id)
            ids = {m.document_id for m in matches}
            ids.update(
                doc_id for doc_id, state in sub.google_deletions.items() if state == "pending"
            )
            if sub.removed_at:
                ids.update(sub.removed_google_document_ids)
            for doc_id in sorted(ids):
                current = self.storage.get_email_submission(submission_id)
                if (
                    current is None
                    or current.create_attempt_id != sub.create_attempt_id
                    or not current.create_lease_until
                    or current.create_lease_until <= self.now()
                ):
                    return
                if (
                    current.removed_at
                    or current.google_deletions.get(doc_id) == "pending"
                    or (current.persistence_status == "failed" and not current.google_document_id)
                    or (current.google_document_id and doc_id != current.google_document_id)
                ):
                    if current.removed_at:
                        self.storage.purge_email_submission_catalog(
                            submission_id, [doc_id], actor="email-reconcile"
                        )
                    self._delete_doc(submission_id, doc_id, cleanup_attempt=sub.create_attempt_id)

            # Reconcile active-member departure for saved Docs without redundant Drive/embed work.
            current = self.storage.get_email_submission(submission_id)
            if (
                current is not None
                and not current.removed_at
                and current.google_document_id
                and current.persistence_status == "saved"
                and self.directory is not None
            ):
                is_active = self.directory.is_person_active(current.submitter_person_id)
                if is_active != current.submitter_share_active:
                    target_submitter = current.verified_sender_email if is_active else None
                    self.writer.share(
                        current.google_document_id,
                        target_submitter,
                        current.audience_group_emails,
                    )
                    fetched = self.writer.fetch(current.google_document_id)
                    if fetched.permissions is not None:
                        resolved = resolve_google_permissions(fetched.permissions, self.directory)
                        current = self._change(current, submitter_share_active=is_active) or current
                        if self.storage.catalog_email_submission(
                            current,
                            fetched,
                            resolved.grants,
                            expires_at=source_grant_expiry(
                                self.now(), self.settings.source_access_max_age_hours
                            ),
                            actor="email-reconcile",
                        ):
                            self._index(self.storage.get_email_submission(submission_id))
        except EmailDocWriteError as exc:
            if exc.code == "unexpected_acl":
                self.remove(submission_id, actor="security:unexpected_acl")
                return
            error = "reconcile_failed"
            logger.warning("email.reconcile_failed submission_id=%s", submission_id)
        except Exception:
            error = "reconcile_failed"
            logger.warning("email.reconcile_failed submission_id=%s", submission_id)
        finally:
            current = self.storage.get_email_submission(submission_id)
            if current and current.create_attempt_id == sub.create_attempt_id:
                self._change(
                    current,
                    create_lease_until=None,
                    next_reconcile_at=self.now() + timedelta(hours=1),
                    last_error=error
                    or (None if current.last_error == "reconcile_failed" else current.last_error),
                )

    def retry_due(self, *, limit: int = 25, actor: str = "email-records") -> EmailRetryResult:
        if self.writer is None:
            return EmailRetryResult()
        now = self.now()
        due: list[tuple[datetime, UUID]] = []
        for sub in self.storage.list_email_submissions():
            if sub.status == "rejected_oversize":
                continue
            times = [
                t
                for t in (
                    sub.next_attempt_at
                    if sub.persistence_status not in TERMINAL_PERSISTENCE
                    or (sub.persistence_status == "saved" and sub.index_pending)
                    else None,
                    sub.next_reconcile_at,
                    sub.received_at + timedelta(days=self.settings.email_submission_retention_days)
                    if not sub.removed_at
                    else None,
                )
                if t is not None
            ]
            if sub.persistence_status == "removing":
                times.append(sub.next_reconcile_at or now)
            if sub.persistence_status == "failed" and sub.pending_payload is not None:
                times.append(
                    (sub.failed_at or sub.created_at)
                    + timedelta(days=self.settings.email_failed_payload_days)
                )
            if (
                times
                and min(times) <= now
                and not (sub.create_lease_until and sub.create_lease_until > now)
            ):
                due.append((min(times), sub.submission_id))

        result = EmailRetryResult()
        for _, submission_id in sorted(due)[:limit]:
            sub = self.storage.get_email_submission(submission_id)
            if sub is None:
                continue
            phase = "persistence"
            errors: set[str] = set()
            try:
                if (
                    sub.persistence_status == "removing"
                    or (sub.removed_at and "pending" in sub.google_deletions.values())
                ) or (
                    not sub.removed_at
                    and sub.received_at
                    + timedelta(days=self.settings.email_submission_retention_days)
                    <= now
                ):
                    phase = "cleanup"
                    self.remove(submission_id, actor=sub.removed_by or "retention")
                elif (
                    sub.persistence_status == "failed"
                    and sub.pending_payload is not None
                    and (sub.failed_at or sub.created_at)
                    + timedelta(days=self.settings.email_failed_payload_days)
                    <= now
                ):
                    self._change(sub, actor=actor, pending_payload=None)
                phase = "cleanup"
                self.reconcile(submission_id)
                latest = self.storage.get_email_submission(submission_id)
                if latest and latest.last_error == "reconcile_failed":
                    errors.add("cleanup")
                if latest:
                    phase = "index" if latest.persistence_status == "saved" else "persistence"
                    self.advance_persistence(submission_id)
            except Exception:
                errors.add(phase)
                logger.warning("email.retry_failed submission_id=%s phase=%s", submission_id, phase)

            current = self.storage.get_email_submission(submission_id)
            if current is not None:
                if (
                    current.persistence_status == "removing"
                    or "pending" in current.google_deletions.values()
                ):
                    errors.add("cleanup")
                if not current.removed_at:
                    if current.persistence_status != "saved":
                        errors.add("persistence")
                    elif current.index_pending:
                        errors.add("index")
            result.attempted += 1
            result.failed += bool(errors)
            result.succeeded += not errors
            result.persistence_failed += "persistence" in errors
            result.index_failed += "index" in errors
            result.cleanup_failed += "cleanup" in errors
        return result

    # ------------------------------------------------------------------
    # Failure & receipt notifications (#457)
    # ------------------------------------------------------------------

    def mark_failed(
        self,
        submission_id: UUID,
        *,
        error_code: str,
        actor: str,
    ) -> EmailSubmission | None:
        current = self.storage.get_email_submission(submission_id)
        if current is None:
            return None
        if current.status in {"rejected_oversize", "removed"} or current.removed_at is not None:
            raise ValueError(f"{current.status} submission cannot be marked failed")
        now = self.now()
        if current.status == "failed":
            return current
        values = {
            "status": "failed",
            "persistence_status": "failed",
            "failed_at": now,
            "last_error": error_code,
            "failure_notice_status": (
                "pending"
                if current.failure_notice_status == "none"
                else current.failure_notice_status
            ),
            "next_attempt_at": now,
        }
        updated = self.storage.change_email_submission(current, values, actor=actor, now=now)
        if updated is not None and self.gmail is not None:
            self._advance_slot(updated.submission_id, kind="failure_notice", actor=actor)
            return self.storage.get_email_submission(updated.submission_id)
        return updated

    def retry_due_notifications(
        self,
        *,
        limit: int = 25,
        actor: str,
        counts: dict[str, int] | None = None,
    ) -> None:
        if self.gmail is None:
            return
        now = self.now()
        for submission_id in self.storage.list_due_email_submission_ids(now=now, limit=limit):
            sub = self.storage.get_email_submission(submission_id)
            if sub is None:
                continue
            if sub.next_attempt_at is not None and sub.next_attempt_at > now:
                continue
            if self._slot_due(sub, kind="receipt", now=now):
                self._advance_slot(sub.submission_id, kind="receipt", actor=actor, counts=counts)
                sub = self.storage.get_email_submission(sub.submission_id) or sub
            if self._slot_due(sub, kind="failure_notice", now=now):
                self._advance_slot(
                    sub.submission_id, kind="failure_notice", actor=actor, counts=counts
                )

    def _slot_due(self, sub: EmailSubmission, *, kind: str, now: datetime) -> bool:
        status = getattr(sub, f"{kind}_status")
        lease_until = getattr(sub, f"{kind}_lease_until")
        if status in {"pending", "uncertain"}:
            return True
        if status == "sending" and (lease_until is None or lease_until <= now):
            return True
        return False

    def _notification_due(self, sub: EmailSubmission, *, now: datetime) -> datetime | None:
        if self._slot_due(sub, kind="receipt", now=now) or self._slot_due(
            sub, kind="failure_notice", now=now
        ):
            return now
        return None

    def _advance_slot(
        self,
        submission_id: UUID,
        *,
        kind: str,
        actor: str,
        counts: dict[str, int] | None = None,
    ) -> None:
        if self.gmail is None:
            return
        sub = self.storage.get_email_submission(submission_id)
        if sub is None:
            return
        now = self.now()
        if not self._slot_due(sub, kind=kind, now=now):
            return

        status_f = f"{kind}_status"
        attempt_id_f = f"{kind}_attempt_id"
        lease_f = f"{kind}_lease_until"
        attempts_f = f"{kind}_attempts"
        sent_at_f = f"{kind}_sent_at"
        msg_id_f = f"{kind}_gmail_message_id"

        cur_status = getattr(sub, status_f)
        cur_attempt_id = getattr(sub, attempt_id_f)
        cur_attempts = getattr(sub, attempts_f)

        # 1. Reconcile any prior uncertain / expired-lease attempt before sending again!
        if cur_attempt_id is not None and cur_status in {"uncertain", "sending"}:
            try:
                found_id = self.gmail.check_receipt(
                    thread_id=sub.gmail_thread_id,
                    receipt_id=cur_attempt_id,
                    sent_after_epoch_s=max(
                        0, int((sub.created_at - timedelta(hours=1)).timestamp())
                    ),
                )
            except GmailError as exc:
                backoff = now + timedelta(seconds=_backoff_seconds(max(1, cur_attempts)))
                self.storage.change_email_submission(
                    sub,
                    {
                        status_f: "uncertain",
                        "notification_last_error": exc.code,
                        "next_attempt_at": backoff,
                    },
                    actor=actor,
                    now=now,
                )
                return

            if found_id is not None:
                self.storage.change_email_submission(
                    sub,
                    {
                        status_f: "sent",
                        sent_at_f: now,
                        msg_id_f: found_id,
                        lease_f: None,
                        "notification_last_error": None,
                        "next_attempt_at": self._remaining_due(sub, finished_kind=kind, now=now),
                    },
                    actor=actor,
                    now=now,
                )
                if counts is not None:
                    counts["receipts_attempted"] += 1
                    counts["receipts_sent"] += 1
                return

            if cur_attempts >= self.settings.email_receipt_max_attempts:
                self.storage.change_email_submission(
                    sub,
                    {
                        status_f: "failed",
                        lease_f: None,
                        "next_attempt_at": self._remaining_due(sub, finished_kind=kind, now=now),
                    },
                    actor=actor,
                    now=now,
                )
                if counts is not None:
                    counts["receipts_attempted"] += 1
                    counts["receipts_failed"] += 1
                return

        if counts is not None:
            counts["receipts_attempted"] += 1

        allowed = self.storage.reserve_email_outbound_send(
            person_id=sub.submitter_person_id,
            now=now,
            member_hourly_limit=self.settings.email_receipt_member_hourly_limit,
            global_hourly_limit=self.settings.email_receipt_global_hourly_limit,
        )
        if not allowed:
            self.storage.change_email_submission(
                sub,
                {
                    status_f: "suppressed_rate_limit",
                    lease_f: None,
                    "next_attempt_at": self._remaining_due(sub, finished_kind=kind, now=now),
                },
                actor=actor,
                now=now,
            )
            if counts is not None:
                counts["receipts_suppressed"] += 1
            return

        attempt_id = uuid4()
        next_attempts = cur_attempts + 1
        leased = self.storage.change_email_submission(
            sub,
            {
                status_f: "sending",
                attempt_id_f: attempt_id,
                lease_f: now + timedelta(seconds=self.settings.email_receipt_lease_s),
                attempts_f: next_attempts,
            },
            actor=actor,
            now=now,
        )
        if leased is None:
            return

        body_text = (
            _render_receipt_body(leased) if kind == "receipt" else _render_failure_body(leased)
        )
        try:
            sent_id = self.gmail.send_reply(
                thread_id=leased.gmail_thread_id,
                to_email=leased.verified_sender_email,
                subject=_reply_subject(leased.subject),
                body_text=body_text,
                in_reply_to=leased.outer_message_id,
                receipt_id=attempt_id,
            )
        except GmailError as exc:
            backoff = now + timedelta(seconds=_backoff_seconds(next_attempts))
            if exc.uncertain:
                self.storage.change_email_submission(
                    leased,
                    {
                        status_f: "uncertain",
                        lease_f: None,
                        "notification_last_error": exc.code,
                        "next_attempt_at": backoff,
                    },
                    actor=actor,
                    now=now,
                )
                if counts is not None:
                    counts["receipts_failed"] += 1
                return
            exhausted = next_attempts >= self.settings.email_receipt_max_attempts
            self.storage.change_email_submission(
                leased,
                {
                    status_f: "failed" if exhausted else "pending",
                    attempt_id_f: None,
                    lease_f: None,
                    "notification_last_error": exc.code,
                    "next_attempt_at": (
                        self._remaining_due(leased, finished_kind=kind, now=now)
                        if exhausted
                        else backoff
                    ),
                },
                actor=actor,
                now=now,
            )
            if counts is not None:
                counts["receipts_failed"] += 1
            return

        self.storage.change_email_submission(
            leased,
            {
                status_f: "sent",
                sent_at_f: now,
                msg_id_f: sent_id,
                lease_f: None,
                "notification_last_error": None,
                "next_attempt_at": self._remaining_due(leased, finished_kind=kind, now=now),
            },
            actor=actor,
            now=now,
        )
        if counts is not None:
            counts["receipts_sent"] += 1

    def _remaining_due(
        self, sub: EmailSubmission, *, finished_kind: str, now: datetime
    ) -> datetime | None:
        other = "failure_notice" if finished_kind == "receipt" else "receipt"
        if self._slot_due(sub, kind=other, now=now):
            return now
        if not sub.removed_at and sub.status == "accepted":
            if sub.persistence_status not in {"saved", "failed", "inaccessible"}:
                return now
            if sub.persistence_status == "saved" and sub.index_pending:
                return now + timedelta(minutes=5)
        return None
