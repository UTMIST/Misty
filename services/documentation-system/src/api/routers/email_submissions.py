from typing import Literal
from uuid import UUID

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts.directory import DirectoryClient, DirectoryUnavailable
from contracts.email import (
    EmailDocWriteError,
    EmailDocWriter,
    EmailPollResult,
    EmailRetryResult,
    EmailStorageError,
    GmailClient,
    GmailError,
    ReceiptStatus,
    SubmissionStatus,
)
from contracts.embedder import Embedder
from contracts.storage import StorageAdapter
from platform_auth import AuthedKey
from src.api.auth import get_actor, get_on_behalf_actor, require_api_key, require_scope
from src.api.deps import (
    get_directory,
    get_email_doc_writer,
    get_embedder,
    get_gmail_client,
    get_storage,
    get_target_embedder,
)
from src.config import get_settings
from src.email_submissions import (
    EmailBadTeam,
    EmailConflict,
    EmailForbidden,
    EmailNotFound,
    EmailSubmissions,
)

router = APIRouter(prefix="/email-submissions", tags=["email submissions"])


def get_email_service(
    storage: StorageAdapter = Depends(get_storage),
    gmail: GmailClient = Depends(get_gmail_client),
    directory: DirectoryClient = Depends(get_directory),
    writer: EmailDocWriter = Depends(get_email_doc_writer),
    embedder: Embedder = Depends(get_embedder),
    target: Embedder | None = Depends(get_target_embedder),
) -> EmailSubmissions:
    return EmailSubmissions(
        storage,
        gmail,
        directory,
        get_settings(),
        writer=writer,
        embedder=embedder,
        target=target,
    )


def _submission_read_scope(
    actor_id: UUID | None = Depends(get_on_behalf_actor),
    key: AuthedKey = Depends(require_api_key),
) -> UUID | None:
    """Return submitter UUID filter, or None for an operator emails:admin caller."""
    if actor_id is not None:
        if not (key.has_scope("emails:read") or key.has_scope("emails:admin")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="missing scope: emails:read",
            )
        return actor_id
    if key.has_scope("emails:admin"):
        return None
    if key.has_scope("emails:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-On-Behalf-Of required without emails:admin",
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="missing scope: emails:read",
    )


def _submission_submitter_scope(
    actor_id: UUID | None = Depends(get_on_behalf_actor),
    key: AuthedKey = Depends(require_api_key),
) -> UUID:
    """Require an attested person context (X-On-Behalf-Of + act-as-user) and emails:write."""
    if not key.has_scope("emails:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="missing scope: emails:write",
        )
    if actor_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-On-Behalf-Of required for submitter sharing changes",
        )
    return actor_id


def _submission_remove_scope(
    actor_id: UUID | None = Depends(get_on_behalf_actor),
    key: AuthedKey = Depends(require_api_key),
) -> UUID | None:
    """Allow submitter removal (X-On-Behalf-Of + emails:write) or operator removal (emails:admin)."""
    if actor_id is not None:
        if not (key.has_scope("emails:write") or key.has_scope("emails:admin")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="missing scope: emails:write",
            )
        return actor_id
    if key.has_scope("emails:admin"):
        return None
    if key.has_scope("emails:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-On-Behalf-Of required without emails:admin",
        )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="missing scope: emails:write",
    )


class FailSubmissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    error_code: str = Field(pattern=r"^[a-z0-9_]{1,64}$")


class ShareSubmissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    team_ids: list[UUID] | None = Field(default=None, max_length=25)
    add_team_ids: list[UUID] | None = Field(default=None, max_length=25)
    remove_team_ids: list[UUID] | None = Field(default=None, max_length=25)
    expected_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_audience_mode(self) -> "ShareSubmissionBody":
        has_delta = self.add_team_ids is not None or self.remove_team_ids is not None
        if self.team_ids is not None and has_delta:
            raise ValueError("team_ids cannot be combined with add_team_ids or remove_team_ids")
        if self.team_ids is None and not has_delta:
            raise ValueError("provide team_ids or add_team_ids/remove_team_ids")
        return self


# Literal routes registered before /{submission_id}.
@router.post("/poll-runs/{run_id}")
def acquire_email_poll_run(
    run_id: UUID,
    storage: StorageAdapter = Depends(get_storage),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("emails:write")),
) -> dict[str, UUID]:
    if not storage.acquire_email_poll_run(run_id, actor=actor):
        raise HTTPException(status_code=409, detail="email poll run already active")
    return {"run_id": run_id}


@router.delete("/poll-runs/{run_id}")
def release_email_poll_run(
    run_id: UUID,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("emails:write")),
) -> dict[str, UUID]:
    if not storage.release_email_poll_run(run_id):
        raise HTTPException(status_code=409, detail="email poll run owner does not match")
    return {"run_id": run_id}


@router.post("/poll", response_model=EmailPollResult)
def poll_email_submissions(
    request: Request,
    response: Response,
    limit: int = Query(default=25, ge=1, le=100),
    max_pages: int = Query(default=5, ge=1, le=20),
    page_token: str | None = Query(default=None, min_length=1, max_length=4096),
    advance_watermark: bool = Query(default=True),
    run_id: UUID | None = Query(default=None),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("emails:write")),
    service: EmailSubmissions = Depends(get_email_service),
) -> EmailPollResult:
    completion_headers = (
        {"X-Misty-Email-Poll-Completed": str(run_id)} if run_id is not None else None
    )
    try:
        result = service.poll(
            limit=limit,
            max_pages=max_pages,
            page_token=page_token,
            advance_watermark=advance_watermark,
            actor=actor,
            disconnected=lambda: from_thread.run(request.is_disconnected),
        )
    except EmailStorageError:
        raise HTTPException(
            status_code=503,
            detail={"code": "email_storage_unavailable", "uncertain": True},
            headers=completion_headers,
        ) from None
    except GmailError as exc:
        code = 503 if exc.code == "gmail_not_configured" else 502
        raise HTTPException(
            status_code=code,
            detail={"code": exc.code, "uncertain": exc.uncertain},
            headers=completion_headers,
        ) from None
    if run_id is not None:
        response.headers["X-Misty-Email-Poll-Completed"] = str(run_id)
    request.state.audit_extra = {
        "accepted": result.accepted,
        "duplicates": result.duplicates,
        "complete": result.complete,
    }
    return result


@router.post("/retry-due", response_model=EmailRetryResult)
def retry_due_email_submissions(
    limit: int = Query(default=25, ge=1, le=100),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("emails:write")),
    service: EmailSubmissions = Depends(get_email_service),
) -> EmailRetryResult:
    try:
        return service.retry_due(limit=limit, actor=actor)
    except EmailStorageError:
        raise HTTPException(
            status_code=503,
            detail={"code": "email_storage_unavailable", "uncertain": True},
        ) from None


@router.get("")
def list_email_submissions(
    status_filter: SubmissionStatus | None = Query(default=None, alias="status"),
    receipt_status: ReceiptStatus | None = None,
    submitter_filter: UUID | None = Depends(_submission_read_scope),
    service: EmailSubmissions = Depends(get_email_service),
) -> list[dict]:
    rows = service.storage.list_email_submissions(
        submitter_person_id=submitter_filter,
        status=status_filter,
        receipt_status=receipt_status,
    )
    return [r.public() for r in rows]


@router.get("/{submission_id}")
def get_email_submission(
    submission_id: UUID,
    submitter_filter: UUID | None = Depends(_submission_read_scope),
    service: EmailSubmissions = Depends(get_email_service),
) -> dict:
    sub = service.storage.get_email_submission(submission_id)
    if sub is None or (
        submitter_filter is not None and sub.submitter_person_id != submitter_filter
    ):
        raise HTTPException(status_code=404, detail="email submission not found")
    return sub.public()


@router.put("/{submission_id}/sharing")
def update_email_submission_sharing(
    submission_id: UUID,
    body: ShareSubmissionBody,
    caller_person_id: UUID = Depends(_submission_submitter_scope),
    actor: str = Depends(get_actor),
    service: EmailSubmissions = Depends(get_email_service),
) -> dict:
    try:
        updated = service.update_sharing(
            submission_id,
            caller_person_id=caller_person_id,
            team_ids=body.team_ids,
            add_team_ids=body.add_team_ids,
            remove_team_ids=body.remove_team_ids,
            expected_version=body.expected_version,
            actor=actor,
        )
    except EmailNotFound:
        raise HTTPException(status_code=404, detail="email submission not found") from None
    except EmailBadTeam as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except EmailForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except EmailConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except DirectoryUnavailable:
        raise HTTPException(status_code=503, detail="directory unavailable") from None
    except EmailStorageError:
        raise HTTPException(
            status_code=503,
            detail={"code": "email_storage_unavailable", "uncertain": True},
        ) from None
    except EmailDocWriteError as exc:
        code = 503 if exc.code == "writer_not_configured" else 502 if exc.uncertain else 409
        raise HTTPException(
            status_code=code,
            detail={"code": exc.code, "uncertain": exc.uncertain},
        ) from None
    return updated.public()


@router.post("/{submission_id}/remove")
def remove_email_submission(
    submission_id: UUID,
    caller_person_id: UUID | None = Depends(_submission_remove_scope),
    actor: str = Depends(get_actor),
    service: EmailSubmissions = Depends(get_email_service),
) -> dict:
    try:
        removed = service.remove(
            submission_id,
            actor=actor,
            caller_person_id=caller_person_id,
        )
    except EmailStorageError:
        raise HTTPException(
            status_code=503,
            detail={"code": "email_storage_unavailable", "uncertain": True},
        ) from None
    if removed is None:
        raise HTTPException(status_code=404, detail="email submission not found")
    return removed.public()


@router.post("/{submission_id}/fail")
def fail_email_submission(
    submission_id: UUID,
    body: FailSubmissionBody,
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("emails:admin")),
    service: EmailSubmissions = Depends(get_email_service),
) -> dict:
    try:
        updated = service.mark_failed(submission_id, error_code=body.error_code, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail="email submission not found")
    return updated.public()


@router.post("/{submission_id}/retry-notifications")
def retry_submission_notifications(
    submission_id: UUID,
    kind: Literal["receipt", "failure_notice"] = Query(default="receipt"),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("emails:admin")),
    service: EmailSubmissions = Depends(get_email_service),
) -> dict:
    sub = service.storage.get_email_submission(submission_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="email submission not found")
    status_field = f"{kind}_status"
    cur = getattr(sub, status_field)
    if cur == "failed":
        now = service.now()
        sub = (
            service.storage.change_email_submission(
                sub,
                {
                    status_field: "pending",
                    f"{kind}_attempts": 0,
                    "next_attempt_at": now,
                },
                actor=actor,
                now=now,
            )
            or sub
        )
    service._advance_slot(submission_id, kind=kind, actor=actor)
    latest = service.storage.get_email_submission(submission_id)
    if latest is None:
        raise HTTPException(status_code=404, detail="email submission not found")
    return latest.public()
