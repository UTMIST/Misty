import logging
from asyncio import sleep
from contextlib import contextmanager
from functools import wraps
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from starlette.concurrency import run_in_threadpool

from platform_auth.telemetry import active_span, span, trace_headers

from contracts.directory import DirectoryClient, DirectoryTimeout, DirectoryUnavailable
from contracts.login import (
    CmsAccessOut,
    ComputeAccessOut,
    RecruitmentAccessOut,
    EmailConfirmIn,
    EmailConfirmOut,
    EmailStartIn,
    EmailStartOut,
    IssuerOut,
    LoginChallenge,
    PersonStatusOut,
    VerificationCheckRejected,
    VerificationClient,
    VerificationRateLimited,
    VerificationTimeout,
    VerificationUnavailable,
)
from contracts.storage import StorageAdapter
from src import login_policy as policy
from src.api.auth import AuthedKey, require_scope
from src.api.deps import get_directory, get_storage, get_verification
from src.config import get_settings

logger = logging.getLogger("gateway.login")
router = APIRouter(prefix="/v1/auth", tags=["email login"])


def _upstream_outcome(exc):
    return "timeout" if isinstance(exc, (DirectoryTimeout, VerificationTimeout)) else "unavailable"


@contextmanager
def _component(operation, **options):
    with span(operation, service="gateway", **options) as call:
        try:
            yield call
        except VerificationRateLimited:
            call.outcome("cooldown")
            raise
        except (DirectoryUnavailable, VerificationUnavailable) as exc:
            call.outcome(_upstream_outcome(exc))
            raise
        except HTTPException as exc:
            call.outcome(
                {400: "denied", 429: "rate_limited", 503: "unavailable"}.get(
                    exc.status_code, "failed"
                )
            )
            raise


def _operation(name):
    def observe(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            with _component(name):
                return handler(*args, **kwargs)

        return wrapped

    return observe


def _issuer() -> str:
    return f"misty:{get_settings().gateway_env}"


def _login_key(scope: str):
    """require_scope, refusing a key named like the MCP login page.

    Challenges and quotas are filed under the key's name, and `mcp` is the
    browser sign-in's. `gateway-keys issue` refuses the name; this covers a key
    issued before it was reserved, which must be reissued under another name.
    """
    authenticated = require_scope(scope)

    def check(key: AuthedKey = Depends(authenticated)) -> AuthedKey:
        if key.name == policy.MCP_APP_NAME:
            raise HTTPException(403, "this key's name is reserved; reissue it under another name")
        return key

    return check


def _enabled():
    if not get_settings().email_login_enabled:
        raise HTTPException(503, "email login unavailable")


def _quota(storage, app_name: str, operation, client_ip=None):
    _enabled()
    if not storage.allow_login_request(
        app_name,
        operation,
        client_ip,
        policy.now(),
        status_limit=get_settings().login_status_per_minute,
    ):
        raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": "60"})


def _eligible(person: dict | None, email: str | None = None) -> UUID | None:
    if person is None:
        return None
    # Reject malformed upstream data, including truthy strings for active.
    try:
        if not isinstance(person, dict) or not isinstance(person.get("id"), str):
            raise ValueError()
        person_id = UUID(person["id"])
        if type(person["active"]) is not bool or not isinstance(person["primary_email"], str):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise DirectoryUnavailable("invalid directory person response") from None
    if not person["active"] or (email is not None and person["primary_email"].lower() != email):
        return None
    return person_id


def _send_and_activate(challenge, storage, directory, verification):
    if policy.now() >= challenge.expires_at:
        return "expired"
    with _component("login.directory") as call:
        person_id = _eligible(directory.get_person_by_email(challenge.email), challenge.email)
        if person_id is None:
            call.outcome("ineligible")
            return "ineligible"
    if policy.now() >= challenge.expires_at:
        return "expired"
    with _component("login.send"):
        verification.request_code(f"gateway-login:{challenge.id}", challenge.email)
    return "success" if storage.activate_login(challenge.id, person_id, policy.now()) else "expired"


async def _deliver(challenge, storage, directory, verification, parent=None):
    with _component("login.delivery", parent=parent) as call:
        call.outcome(await _attempt_delivery(challenge, storage, directory, verification))


async def _attempt_delivery(challenge, storage, directory, verification):
    # Runs after the generic response has been sent. Upstream latency and failures
    # must not disclose account existence. No retries after ambiguous delivery.
    for attempt in range(2):
        try:
            return await run_in_threadpool(
                _send_and_activate, challenge, storage, directory, verification
            )
        except VerificationRateLimited as exc:
            # Only an explicit pre-send throttle is safe to retry. Keep the same
            # challenge and quota reservation; never wait in a worker thread.
            if (
                attempt == 0
                and policy.now() + timedelta(seconds=exc.retry_after) < challenge.expires_at
            ):
                await sleep(exc.retry_after)
                continue
            result = "cooldown"
        except (DirectoryUnavailable, VerificationUnavailable) as exc:
            result = _upstream_outcome(exc)
        except Exception:
            # Exceptions may carry URLs, SQL parameters or provider response bodies.
            result = "failed"
        logger.warning("email login delivery failed")
        return result


def start_login(
    app_name: str, email: str, client_ip: str, storage: StorageAdapter
) -> tuple[LoginChallenge, bool]:
    """Admit and reserve a login challenge filed under `app_name`.

    Shared by /v1/auth/email/start (app name = the caller's gw_ key) and the
    MCP login page (app name `mcp`). Returns the challenge and whether the
    caller must schedule `_deliver` after sending its response; delivery never
    runs before the generic response, so timing cannot reveal membership.
    Raises HTTPException 503 (login off) or 429 (quota).
    """
    _quota(storage, app_name, "start", client_ip)
    now = policy.now()
    challenge = LoginChallenge(
        id=uuid4(), owner=app_name, email=email, created_at=now, expires_at=now + policy.TTL
    )
    # Mailbox throttling returns an indistinguishable, nonredeemable challenge.
    return challenge, storage.reserve_login(challenge)


def confirm_login(
    app_name: str,
    challenge_id: UUID,
    code: str,
    client_ip: str,
    storage: StorageAdapter,
    directory: DirectoryClient,
    verification: VerificationClient,
) -> tuple[UUID, str]:
    """Redeem a challenge started under the same `app_name`; return (person_id, email).

    Raises HTTPException 503 (login off), 429 (quota) or 400 (any invalid,
    expired, foreign or exhausted challenge, wrong code, or no longer a member).
    """
    _quota(storage, app_name, "confirm", client_ip)
    invalid = HTTPException(400, "invalid or expired login challenge")
    challenge = storage.admit_login_attempt(challenge_id, app_name, policy.now())
    if challenge is None:
        raise invalid
    # Unknown/inactive/pending challenges take the same private verification
    # path: otherwise latency or an outage's 400/503 difference reveals members.
    with _component("login.check") as call:
        try:
            email = verification.confirm_code(f"gateway-login:{challenge.id}", code)
            if email is None:
                call.outcome("denied")
        except VerificationCheckRejected as exc:
            call.outcome(exc.reason)
            email = None
    if challenge.person_id is None or email != challenge.email:
        raise invalid
    with _component("login.directory") as call:
        person_id = _eligible(directory.get_person(str(challenge.person_id)), challenge.email)
        if person_id != challenge.person_id:
            call.outcome("ineligible")
    if person_id != challenge.person_id:
        raise invalid
    with _component("login.redeem"):
        if not storage.redeem_login(challenge.id, app_name, policy.now()):
            raise invalid
    return person_id, challenge.email


@router.post("/email/start", response_model=EmailStartOut, status_code=202)
@_operation("login.start")
def start(
    payload: EmailStartIn,
    background: BackgroundTasks,
    response: Response,
    key: AuthedKey = Depends(_login_key("auth:email")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
    verification: VerificationClient = Depends(get_verification),
) -> EmailStartOut:
    challenge, deliver = start_login(key.name, payload.email, str(payload.client_ip), storage)
    response.headers["Cache-Control"] = "no-store"
    if deliver:
        background.add_task(
            _deliver,
            challenge,
            storage,
            directory,
            verification,
            trace_headers().get("traceparent"),
        )
        if call := active_span():
            call.outcome("accepted")
    elif call := active_span():
        call.outcome("rate_limited")
    return EmailStartOut(challenge_id=challenge.id, issuer=_issuer())


@router.post("/email/confirm", response_model=EmailConfirmOut)
@_operation("login.confirm")
def confirm(
    payload: EmailConfirmIn,
    response: Response,
    key: AuthedKey = Depends(_login_key("auth:email")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
    verification: VerificationClient = Depends(get_verification),
) -> EmailConfirmOut:
    person_id, email = confirm_login(
        key.name,
        payload.challenge_id,
        payload.code.get_secret_value(),
        str(payload.client_ip),
        storage,
        directory,
        verification,
    )
    response.headers["Cache-Control"] = "no-store"
    return EmailConfirmOut(person_id=person_id, email=email, issuer=_issuer())


@router.get("/issuer", response_model=IssuerOut)
def issuer(
    response: Response,
    key: AuthedKey = Depends(_login_key("auth:status")),
    storage: StorageAdapter = Depends(get_storage),
) -> IssuerOut:
    _quota(storage, key.name, "status")
    response.headers["Cache-Control"] = "no-store"
    return IssuerOut(issuer=_issuer())


@router.get("/people/{person_id}/status", response_model=PersonStatusOut)
@_operation("login.status")
def status(
    person_id: UUID,
    response: Response,
    key: AuthedKey = Depends(_login_key("auth:status")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
) -> PersonStatusOut:
    _quota(storage, key.name, "status")
    response.headers["Cache-Control"] = "no-store"
    with _component("login.directory") as call:
        active = _eligible(directory.get_person(str(person_id))) == person_id
        if not active:
            call.outcome("ineligible")
    return PersonStatusOut(active=active, issuer=_issuer())


@router.get("/people/{person_id}/cms-access", response_model=CmsAccessOut)
def cms_access(
    person_id: UUID,
    key: AuthedKey = Depends(_login_key("cms:read")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
) -> CmsAccessOut:
    _quota(storage, key.name, "status")
    access = directory.get_cms_access(str(person_id))
    return CmsAccessOut(active=access.active, roles=access.roles, issuer=_issuer())


@router.get("/people/{person_id}/recruitment-access", response_model=RecruitmentAccessOut)
def recruitment_access(
    person_id: UUID,
    key: AuthedKey = Depends(_login_key("recruitment:read")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
) -> RecruitmentAccessOut:
    _quota(storage, key.name, "status")
    access = directory.get_recruitment_access(str(person_id))
    return RecruitmentAccessOut(
        active=access.active,
        department_ids=access.department_ids,
        issuer=_issuer(),
    )


@router.get("/people/{person_id}/compute-access", response_model=ComputeAccessOut)
def compute_access(
    person_id: UUID,
    key: AuthedKey = Depends(_login_key("compute:read")),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
) -> ComputeAccessOut:
    _quota(storage, key.name, "status")
    access = directory.get_compute_access(str(person_id))
    return ComputeAccessOut(**access.model_dump(), issuer=_issuer())
