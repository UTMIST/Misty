"""The browser login page for MCP sign-in, using #331's email login under app `mcp`.

/authorize (src/mcp_server/oauth.py) stores the agent's request and sends the
browser here with a one-time handle. The first visit moves that handle into a
cookie, so the address bar no longer carries it and only this browser can
finish the sign-in. The member then enters their email and the emailed code;
on success the browser is sent back to the agent's loopback address with a
short-lived authorization code (never a token).

Members and non-members see the same "check your email" step, and mail is sent
after the response, exactly as on /v1/auth/email/start.
"""

from datetime import timedelta
from html import escape
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.background import BackgroundTask

from mcp.server.auth.provider import construct_redirect_uri

from contracts.directory import DirectoryClient
from contracts.login import EmailStartIn, VerificationClient
from contracts.mcp import McpAuthRequest, McpSession
from contracts.storage import StorageAdapter
from src import login_policy as policy
from src.api.deps import get_directory, get_storage, get_verification
from src.api.ratelimit import client_identity
from src.api.routers.email_login import _deliver, confirm_login, start_login
from src.config import get_settings
from src.mcp_server.oauth import CODE_TTL, LOGIN_APP_NAME, LOGIN_PATH, new_secret, token_hash

router = APIRouter(prefix=LOGIN_PATH, include_in_schema=False)

COOKIE = "__Host-misty_mcp_login"
# No scripts at all. form-action must also allow the loopback callback,
# because browsers apply it to the redirect that follows a form post.
CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self' http://localhost:* http://127.0.0.1:* http://[::1]:*"
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # Not no-referrer: under it, browsers send `Origin: null` on this page's own
    # form posts, and _same_origin would refuse every one. Cross-origin
    # requests, including the loopback callback, still get no referrer.
    "Referrer-Policy": "same-origin",
}
CHECK_EMAIL = "If that address belongs to an active Misty member, we've emailed them a code."


def _page(title: str, body: str, status: int = 200, headers: dict | None = None) -> HTMLResponse:
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Misty</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem;color:#15212a}}
h1{{font-size:1.3rem}} label{{display:block;margin:1rem 0 .3rem}}
input{{width:100%;padding:.5rem;font-size:1rem;box-sizing:border-box}}
button{{margin-top:1rem;padding:.5rem 1rem;font-size:1rem}}
.note{{color:#5a6b77}} .error{{color:#a1260d}}
</style></head><body><h1>{escape(title)}</h1>{body}</body></html>"""
    return HTMLResponse(html, status_code=status, headers={**SECURITY_HEADERS, **(headers or {})})


def _message(text: str, css: str = "note") -> str:
    return f'<p class="{css}">{escape(text)}</p>'


def _client_label(request: McpAuthRequest) -> str:
    return urlsplit(request.client_id).hostname or "your coding agent"


def _email_form(auth: McpAuthRequest, notice: str = "") -> str:
    return (
        _message(f"Sign in to use Misty from {_client_label(auth)}.")
        + notice
        + f'<form method="post" action="{LOGIN_PATH}/email">'
        '<label for="email">Your Misty email</label>'
        '<input id="email" name="email" type="email" autocomplete="email" required maxlength="254">'
        "<button type=submit>Email me a code</button></form>"
    )


def _code_form(notice: str = "") -> str:
    return (
        notice + f'<form method="post" action="{LOGIN_PATH}/code">'
        '<label for="code">Six-digit code</label>'
        '<input id="code" name="code" inputmode="numeric" autocomplete="one-time-code"'
        ' pattern="[0-9]{6}" maxlength="6" required>'
        "<button type=submit>Sign in</button></form>"
        f'<form method="post" action="{LOGIN_PATH}/restart">'
        "<button type=submit>Use a different email or send a new code</button></form>"
    )


def _expired() -> HTMLResponse:
    return _page(
        "Sign-in link expired",
        _message("Go back to your coding agent and start signing in again."),
        status=400,
        headers={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"},
    )


def _audit(request: Request, **fields) -> None:
    request.state.audit_extra = {"mcp_event": "sign_in_failed", **fields}


def _client_ip(request: Request) -> str | None:
    candidate = client_identity(request, trust_proxy=get_settings().trust_proxy_headers)
    try:
        return str(ip_address(candidate))
    except ValueError:
        return None


def _same_origin(request: Request) -> bool:
    # Reject cross-site form posts. SameSite=Lax already withholds the cookie;
    # this also covers browsers that treat same-site subdomains as trusted.
    origin = request.headers.get("origin")
    if origin is not None:
        return origin == get_settings().gateway_public_url
    return request.headers.get("sec-fetch-site") == "same-origin"


def _pending(request: Request, storage: StorageAdapter) -> tuple[str, McpAuthRequest] | None:
    handle = request.cookies.get(COOKIE)
    if not handle:
        return None
    auth = storage.get_mcp_auth_request(token_hash(handle), policy.now())
    return (handle, auth) if auth is not None else None


def _limited(request: Request, exc: HTTPException, back: str) -> HTMLResponse:
    if exc.status_code == 429:
        _audit(request, reason="rate_limited")
        return _page(
            "Too many attempts",
            _message("Wait a minute, then try again.") + back,
            status=429,
            headers={"Retry-After": "60"},
        )
    if exc.status_code == 503:
        return _page("Sign-in unavailable", _message("Please try again later."), status=503)
    raise exc


@router.get("")
def show(request: Request, storage: StorageAdapter = Depends(get_storage)) -> Response:
    handle = request.query_params.get("request")
    if handle is not None:
        # First visit from /authorize: move the handle out of the address bar.
        if (
            len(handle) > 128
            or storage.get_mcp_auth_request(token_hash(handle), policy.now()) is None
        ):
            return _expired()
        response = RedirectResponse(LOGIN_PATH, status_code=303, headers=SECURITY_HEADERS)
        response.set_cookie(
            COOKIE,
            handle,
            max_age=int(policy.TTL.total_seconds()),
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return response
    pending = _pending(request, storage)
    if pending is None:
        return _expired()
    _, auth = pending
    if auth.challenge_id is None:
        return _page("Sign in to Misty", _email_form(auth))
    return _page("Check your email", _code_form(_message(CHECK_EMAIL)))


@router.post("/email")
def submit_email(
    request: Request,
    email: str = Form(default=""),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
    verification: VerificationClient = Depends(get_verification),
) -> Response:
    if not _same_origin(request):
        return _page("Sign-in refused", _message("Open this page from your coding agent."), 403)
    pending = _pending(request, storage)
    if pending is None:
        return _expired()
    handle, auth = pending
    client_ip = _client_ip(request)
    if client_ip is None:
        return _page("Sign-in unavailable", _message("Please try again later."), status=503)
    try:
        email = EmailStartIn(email=email, client_ip=client_ip).email
    except ValidationError:
        return _page(
            "Sign in to Misty",
            _email_form(auth, _message("Enter a valid email address.", "error")),
            status=400,
        )
    try:
        challenge, deliver = start_login(LOGIN_APP_NAME, email, client_ip, storage)
    except HTTPException as exc:
        return _limited(request, exc, _email_form(auth))
    if not storage.attach_mcp_challenge(token_hash(handle), challenge.id, policy.now()):
        return _expired()
    # Same response whether or not the address is a member; mail goes after it.
    background = (
        BackgroundTask(_deliver, challenge, storage, directory, verification) if deliver else None
    )
    return RedirectResponse(
        LOGIN_PATH, status_code=303, headers=SECURITY_HEADERS, background=background
    )


@router.post("/restart")
def restart(request: Request, storage: StorageAdapter = Depends(get_storage)) -> Response:
    if not _same_origin(request):
        return _page("Sign-in refused", _message("Open this page from your coding agent."), 403)
    pending = _pending(request, storage)
    if pending is None:
        return _expired()
    _, auth = pending
    return _page("Sign in to Misty", _email_form(auth))


@router.post("/code")
def submit_code(
    request: Request,
    code: str = Form(default=""),
    storage: StorageAdapter = Depends(get_storage),
    directory: DirectoryClient = Depends(get_directory),
    verification: VerificationClient = Depends(get_verification),
) -> Response:
    if not _same_origin(request):
        return _page("Sign-in refused", _message("Open this page from your coding agent."), 403)
    pending = _pending(request, storage)
    if pending is None:
        return _expired()
    handle, auth = pending
    if auth.challenge_id is None:
        return _page("Sign in to Misty", _email_form(auth))
    client_ip = _client_ip(request)
    if client_ip is None:
        return _page("Sign-in unavailable", _message("Please try again later."), status=503)
    wrong = _code_form(_message("That code is wrong or has expired.", "error"))
    code = code.strip()
    if not (len(code) == 6 and code.isascii() and code.isdigit()):
        # Like /v1/auth's 422: a malformed code spends no guess.
        return _page("Check your email", wrong, status=400)
    try:
        person_id, _ = confirm_login(
            LOGIN_APP_NAME,
            auth.challenge_id,
            code,
            client_ip,
            storage,
            directory,
            verification,
        )
    except HTTPException as exc:
        if exc.status_code == 400:
            _audit(request, reason="invalid_code", client_id=auth.client_id)
            return _page("Check your email", wrong, status=400)
        return _limited(request, exc, _code_form())

    settings = get_settings()
    now = policy.now()
    authorization_code = new_secret("mcp_ac_")
    session = McpSession(
        id=uuid4(),
        person_id=person_id,
        client_id=auth.client_id,
        environment=f"misty:{settings.gateway_env}",
        resource=auth.resource,
        created_at=now,
        expires_at=now + timedelta(days=settings.mcp_session_ttl_days),
        redirect_uri=auth.redirect_uri,
        redirect_uri_provided_explicitly=auth.redirect_uri_provided_explicitly,
        code_challenge=auth.code_challenge,
        code_expires_at=now + CODE_TTL,
    )
    if not storage.complete_mcp_auth_request(
        token_hash(handle), session, token_hash(authorization_code), now
    ):
        return _expired()
    request.state.audit_extra = {
        "mcp_event": "sign_in",
        "client_id": auth.client_id,
        "session_id": str(session.id),
    }
    response = RedirectResponse(
        construct_redirect_uri(auth.redirect_uri, code=authorization_code, state=auth.state),
        status_code=303,
        headers=SECURITY_HEADERS,
    )
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response
