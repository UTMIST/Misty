"""OAuth writer for Misty-archived email Docs. Never rewrites a document body."""

from contextlib import contextmanager
from io import BytesIO
import json
from uuid import UUID

from contracts.email_docs import (
    CreateEmailDoc,
    EmailDocFetchResponse,
    EmailDocPermission,
    EmailDocWriteError,
    GoogleEmailDoc,
    TaggedEmailDoc,
)
from contracts.fetch import SourcePermission
from src.sources.google import GOOGLE_DOC

FOLDER = "application/vnd.google-apps.folder"
SUBMISSION_TAG = "misty_email_submission_id"
ATTEMPT_TAG = "misty_attempt_id"
_ARCHIVE_PERMISSION_FIELDS = (
    "nextPageToken,permissions(id,type,emailAddress,domain,role,view,allowFileDiscovery,"
    "deleted,expirationTime,permissionDetails(inherited,inheritedFrom))"
)


_RETRYABLE_403_REASONS = frozenset(
    {"sharingRateLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
)


def _http_error_reasons(exc) -> set[str]:
    raw = getattr(exc, "content", None)
    if not raw:
        return set()
    try:
        payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    except (UnicodeDecodeError, ValueError, TypeError):
        return set()
    err = payload.get("error") if isinstance(payload, dict) else None
    errors = err.get("errors", []) if isinstance(err, dict) else []
    if not isinstance(errors, list):
        return set()
    return {
        str(item["reason"])
        for item in errors
        if isinstance(item, dict) and isinstance(item.get("reason"), str)
    }


def _execute(request):
    from googleapiclient.errors import HttpError

    try:
        return request.execute(num_retries=0)
    except HttpError as exc:
        status = exc.resp.status
        reasons = frozenset(_http_error_reasons(exc)) if status in {400, 403} else frozenset()
        uncertain = (
            status >= 500
            or status in {408, 429}
            or (status == 403 and bool(reasons & _RETRYABLE_403_REASONS))
        )
        raise EmailDocWriteError(f"google_{status}", uncertain=uncertain, reasons=reasons) from None
    except Exception:
        raise EmailDocWriteError("google_transport", uncertain=True) from None


def _valid_email(value: str) -> bool:
    return bool(value) and "@" in value and not any(c.isspace() for c in value)


class GoogleEmailDocWriter:
    def __init__(
        self,
        *,
        root_folder_id: str,
        admin_emails: list[str],
        client_id: str = "",
        client_secret: str = "",
        refresh_token: str = "",
        timeout: float = 30,
        drive=None,
    ):
        self.root = root_folder_id
        self.admins = {email.strip().lower() for email in admin_emails if email.strip()}
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._timeout = timeout
        self._drive = drive

    @contextmanager
    def _client(self):
        if not self.root or not self.admins:
            raise EmailDocWriteError("writer_not_configured")
        if self._drive is not None:
            yield self._drive
            return
        if not all((self._client_id, self._client_secret, self._refresh_token)):
            raise EmailDocWriteError("writer_not_configured")
        import google_auth_httplib2
        import httplib2
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        credentials = Credentials(
            None,
            refresh_token=self._refresh_token,
            client_id=self._client_id,
            client_secret=self._client_secret,
            token_uri="https://oauth2.googleapis.com/token",
            scopes=["https://www.googleapis.com/auth/drive.file"],
        )
        # Fresh transport per request: httplib2 is not thread safe.
        drive = build(
            "drive",
            "v3",
            cache_discovery=False,
            http=google_auth_httplib2.AuthorizedHttp(
                credentials, http=httplib2.Http(timeout=self._timeout)
            ),
        )
        try:
            yield drive
        finally:
            drive.close()

    def _permissions(self, drive, file_id: str) -> tuple[list[SourcePermission], list[str]]:
        """Read complete ACL including Drive's `published` view.

        Returns `(permissions, published_permission_ids)` so callers can detect
        and revoke unexpected web-published renditions that ordinary ACL reads omit.
        """
        permissions: list[SourcePermission] = []
        published_ids: list[str] = []
        page_token = None
        seen_tokens: set[str] = set()
        for _ in range(20):
            response = _execute(
                drive.permissions().list(
                    fileId=file_id,
                    supportsAllDrives=True,
                    includePermissionsForView="published",
                    fields=_ARCHIVE_PERMISSION_FIELDS,
                    pageToken=page_token,
                    pageSize=100,
                )
            )
            if not isinstance(response, dict) or not isinstance(response.get("permissions"), list):
                raise EmailDocWriteError("acl_unavailable")
            for raw in response["permissions"]:
                if not isinstance(raw, dict):
                    raise EmailDocWriteError("acl_unavailable")
                if raw.get("deleted"):
                    continue
                permission_id = raw.get("id")
                principal_type = raw.get("type")
                role = raw.get("role")
                if not permission_id or not role:
                    raise EmailDocWriteError("acl_unavailable")
                inherited_from = tuple(
                    detail["inheritedFrom"]
                    for detail in raw.get("permissionDetails", [])
                    if isinstance(detail, dict)
                    and detail.get("inherited")
                    and detail.get("inheritedFrom")
                )
                inherited = any(
                    isinstance(detail, dict) and detail.get("inherited")
                    for detail in raw.get("permissionDetails", [])
                )
                if raw.get("view") == "published":
                    if not inherited and role != "owner":
                        published_ids.append(permission_id)
                    else:
                        published_ids.append("")
                if principal_type not in {"user", "group", "domain", "anyone"}:
                    if raw.get("view") == "published":
                        continue
                    raise EmailDocWriteError("acl_unavailable")
                principal = (
                    raw.get("emailAddress")
                    if principal_type in {"user", "group"}
                    else raw.get("domain")
                    if principal_type == "domain"
                    else None
                )
                permissions.append(
                    SourcePermission(
                        permission_id=permission_id,
                        principal_type=principal_type,
                        principal=principal,
                        role=role,
                        inherited=inherited,
                        inherited_from=inherited_from,
                        allow_file_discovery=raw.get("allowFileDiscovery"),
                        expiration_time=raw.get("expirationTime"),
                    )
                )
            page_token = response.get("nextPageToken")
            if not page_token:
                return permissions, published_ids
            if not isinstance(page_token, str) or page_token in seen_tokens:
                raise EmailDocWriteError("acl_unavailable")
            seen_tokens.add(page_token)
        raise EmailDocWriteError("acl_unavailable")

    def _admin_only_acl(
        self, permissions: list[SourcePermission], published_ids: list[str]
    ) -> bool:
        return (
            not published_ids
            and bool(permissions)
            and all(
                p.principal_type in {"user", "group"}
                and p.principal
                and p.principal.lower() in self.admins
                for p in permissions
            )
        )

    def _has_unsafe_permission(
        self, permissions: list[SourcePermission], published_ids: list[str]
    ) -> bool:
        if published_ids or not permissions:
            return True
        for p in permissions:
            if p.principal_type not in {"user", "group"} or not p.principal:
                return True
            email = p.principal.lower()
            if email in self.admins:
                continue
            # Non-admin principals may only hold direct (non-inherited) reader shares.
            if p.inherited or p.role != "reader":
                return True
        return False

    def _is_infra_permission(self, p: SourcePermission) -> bool:
        return bool(
            p.principal
            and p.principal.lower() in self.admins
            and (p.role == "owner" or p.inherited or p.role != "reader")
        )

    def _annotate_permissions(
        self,
        permissions: list[SourcePermission],
        *,
        verified_by_id: dict[str, str] | None = None,
    ) -> list[EmailDocPermission]:
        verified = verified_by_id or {}
        out: list[EmailDocPermission] = []
        for p in permissions:
            out.append(
                EmailDocPermission(
                    **p.model_dump(),
                    allowlisted_admin=self._is_infra_permission(p),
                    verified_principal=verified.get(p.permission_id),
                )
            )
        return out

    def _exact_acl(
        self,
        permissions: list[SourcePermission],
        published_ids: list[str],
        *,
        submitter: str | None,
        submitter_perm_ids: set[str],
        groups: set[str],
        group_perm_ids: set[str],
        revoked_perm_ids: set[str] = frozenset(),
    ) -> bool:
        if published_ids or not permissions:
            return False
        for p in permissions:
            if p.permission_id in revoked_perm_ids:
                return False
            if p.principal_type not in {"user", "group"} or not p.principal:
                return False
            email = p.principal.lower()
            # Intended infrastructure permissions (owner, inherited folder access,
            # or elevated admin editor) stay permitted; direct reader grants to
            # allowlisted addresses must still match the requested audience.
            if self._is_infra_permission(p):
                continue
            if p.inherited or p.role != "reader":
                return False
            if (
                p.principal_type == "user"
                and submitter is not None
                and (email == submitter or p.permission_id in submitter_perm_ids)
            ):
                continue
            if p.principal_type == "group" and (
                email in groups or p.permission_id in group_perm_ids
            ):
                continue
            return False
        return True

    def _check_folder(self, drive, folder_id: str) -> None:
        meta = _execute(
            drive.files().get(
                fileId=folder_id, supportsAllDrives=True, fields="id,mimeType,trashed"
            )
        )
        if meta.get("trashed") or meta.get("mimeType") != FOLDER:
            raise EmailDocWriteError("invalid_destination")
        perms, published_ids = self._permissions(drive, folder_id)
        if not self._admin_only_acl(perms, published_ids):
            raise EmailDocWriteError("unsafe_destination")

    def _list(self, drive, query: str) -> list[dict]:
        token = None
        seen = set()
        files = []
        while True:
            result = _execute(
                drive.files().list(
                    q=query,
                    spaces="drive",
                    corpora="user",
                    pageSize=100,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    pageToken=token,
                    fields="nextPageToken,incompleteSearch,files(id,createdTime,trashed,appProperties)",
                )
            )
            if result.get("incompleteSearch") or not isinstance(result.get("files"), list):
                raise EmailDocWriteError("incomplete_search")
            files.extend(result["files"])
            token = result.get("nextPageToken")
            if not token:
                return files
            if token in seen:
                raise EmailDocWriteError("repeated_cursor")
            seen.add(token)

    def _tagged(self, drive, file_id: str) -> dict:
        meta = _execute(
            drive.files().get(
                fileId=file_id,
                supportsAllDrives=True,
                fields="id,name,mimeType,trashed,appProperties",
            )
        )
        if meta.get("mimeType") != GOOGLE_DOC or not meta.get("appProperties", {}).get(
            SUBMISSION_TAG
        ):
            raise EmailDocWriteError("not_email_doc")
        return meta

    def _revoke_all_direct(
        self,
        drive,
        file_id: str,
        permissions: list[SourcePermission],
        published_ids: list[str] = (),
    ) -> None:
        revoked: set[str] = set()
        for p in permissions:
            if p.role != "owner" and not p.inherited and p.permission_id not in revoked:
                revoked.add(p.permission_id)
                _execute(
                    drive.permissions().delete(
                        fileId=file_id, permissionId=p.permission_id, supportsAllDrives=True
                    )
                )
        for pid in published_ids:
            if pid and pid not in revoked:
                revoked.add(pid)
                _execute(
                    drive.permissions().delete(
                        fileId=file_id, permissionId=pid, supportsAllDrives=True
                    )
                )

    def create(self, body: CreateEmailDoc) -> GoogleEmailDoc:
        from googleapiclient.http import MediaIoBaseUpload

        with self._client() as drive:
            self._check_folder(drive, self.root)  # before any content leaves this process
            result = _execute(
                drive.files().create(
                    body={
                        "name": body.title,
                        "mimeType": GOOGLE_DOC,
                        "parents": [self.root],
                        "appProperties": {
                            SUBMISSION_TAG: str(body.submission_id),
                            ATTEMPT_TAG: str(body.attempt_id),
                        },
                    },
                    media_body=MediaIoBaseUpload(
                        BytesIO(body.html.encode("utf-8")), mimetype="text/html", resumable=False
                    ),
                    fields="id",
                    supportsAllDrives=True,
                )
            )
            file_id = result["id"]
            return GoogleEmailDoc(
                document_id=file_id, url=f"https://docs.google.com/document/d/{file_id}/edit"
            )

    def search(self, submission_id: UUID) -> list[TaggedEmailDoc]:
        with self._client() as drive:
            files = self._list(
                drive,
                f"appProperties has {{ key='{SUBMISSION_TAG}' and value='{submission_id}' }}",
            )
            try:
                return [
                    TaggedEmailDoc(
                        document_id=f["id"],
                        attempt_id=f["appProperties"][ATTEMPT_TAG],
                        created_at=f["createdTime"],
                        trashed=f["trashed"],
                    )
                    for f in files
                ]
            except (KeyError, ValueError, TypeError):
                raise EmailDocWriteError("malformed_search") from None

    def share(
        self,
        document_id: str,
        submitter_email: str | None,
        reader_groups: list[str],
    ) -> list[EmailDocPermission]:
        submitter = submitter_email.strip().lower() if submitter_email is not None else None
        if submitter is not None and not _valid_email(submitter):
            raise EmailDocWriteError("invalid_principal")
        cleaned_groups = [email.strip().lower() for email in reader_groups]
        if any(not _valid_email(email) for email in cleaned_groups):
            raise EmailDocWriteError("invalid_principal")
        groups = set(cleaned_groups)

        with self._client() as drive:
            self._tagged(drive, document_id)
            permissions, published_ids = self._permissions(drive, document_id)
            if self._has_unsafe_permission(permissions, published_ids):
                try:
                    self._revoke_all_direct(drive, document_id, permissions, published_ids)
                except EmailDocWriteError:
                    pass  # inherited access may be irrevocable: caller must delete
                raise EmailDocWriteError("unexpected_acl")

            # 1. Check effective permissions and grant missing submitter access first
            # (even when submitter is in self.admins without an existing grant),
            # preserving Drive's returned permissionId before revoking stale grants
            # so canonicalized aliases never suffer a momentary access gap.
            grant_error: EmailDocWriteError | None = None
            submitter_create_failed = False
            submitter_perm_ids: set[str] = set()
            if submitter is not None:
                submitter_perm_ids = {
                    p.permission_id
                    for p in permissions
                    if p.principal_type == "user"
                    and (p.principal or "").lower() == submitter
                    and ((p.role == "reader" and not p.inherited) or submitter in self.admins)
                }
                if not submitter_perm_ids:
                    try:
                        created = _execute(
                            drive.permissions().create(
                                fileId=document_id,
                                supportsAllDrives=True,
                                body={
                                    "type": "user",
                                    "role": "reader",
                                    "emailAddress": submitter,
                                },
                                sendNotificationEmail=False,
                                fields="id",
                            )
                        )
                        perm_id = created.get("id") if isinstance(created, dict) else None
                        if not perm_id or not isinstance(perm_id, str):
                            raise EmailDocWriteError("sharing_incomplete")
                        submitter_perm_ids.add(perm_id)
                    except EmailDocWriteError as exc:
                        submitter_create_failed = True
                        grant_error = grant_error or exc

            # 2. Check effective permissions and grant missing team Google Group reader shares
            # (even when a requested group is in self.admins without an existing grant).
            # Capture creation errors so requested revocations still execute below.
            group_create_inconclusive = False
            group_perm_ids_by_email: dict[str, set[str]] = {}
            for email in sorted(groups):
                existing_group_ids = {
                    p.permission_id
                    for p in permissions
                    if p.principal_type == "group"
                    and (p.principal or "").lower() == email
                    and ((p.role == "reader" and not p.inherited) or email in self.admins)
                }
                if not existing_group_ids:
                    try:
                        created = _execute(
                            drive.permissions().create(
                                fileId=document_id,
                                supportsAllDrives=True,
                                body={
                                    "type": "group",
                                    "role": "reader",
                                    "emailAddress": email,
                                },
                                sendNotificationEmail=False,
                                fields="id",
                            )
                        )
                        perm_id = created.get("id") if isinstance(created, dict) else None
                        if not perm_id or not isinstance(perm_id, str):
                            raise EmailDocWriteError("sharing_incomplete")
                        existing_group_ids.add(perm_id)
                    except EmailDocWriteError as exc:
                        if (
                            exc.uncertain
                            or exc.code == "google_403"
                            or (exc.code == "google_400" and "invalidSharingRequest" in exc.reasons)
                        ):
                            group_create_inconclusive = True
                        grant_error = grant_error or exc
                group_perm_ids_by_email[email] = existing_group_ids

            all_group_perm_ids = (
                set().union(*group_perm_ids_by_email.values()) if group_perm_ids_by_email else set()
            )
            keep_perm_ids = submitter_perm_ids | all_group_perm_ids

            # 3. Revoke any prior direct reader shares no longer in target set.
            # Attempt every independent deletion even if one fails, and preserve
            # existing grants whose alias lookup was inconclusive (uncertain/403).
            revoked_perm_ids: set[str] = set()
            revoke_error: EmailDocWriteError | None = None
            for p in permissions:
                if p.role == "owner" or p.inherited:
                    continue
                if self._is_infra_permission(p):
                    continue
                if p.principal_type == "user" and submitter is not None and submitter_create_failed:
                    continue
                if p.principal_type == "group" and groups and group_create_inconclusive:
                    continue
                if p.permission_id not in keep_perm_ids:
                    try:
                        _execute(
                            drive.permissions().delete(
                                fileId=document_id,
                                permissionId=p.permission_id,
                                supportsAllDrives=True,
                            )
                        )
                        revoked_perm_ids.add(p.permission_id)
                    except EmailDocWriteError as exc:
                        revoke_error = revoke_error or exc

            if grant_error is not None:
                raise grant_error
            if revoke_error is not None:
                raise revoke_error

            # 4. Authoritative read-back check before returning ACL evidence.
            # Recognizes Drive-canonicalized primary addresses via preserved permission IDs
            # while continuing to reject any unrelated, revoked, or published grant.
            final_permissions, final_published_ids = self._permissions(drive, document_id)
            if not self._exact_acl(
                final_permissions,
                final_published_ids,
                submitter=submitter,
                submitter_perm_ids=submitter_perm_ids,
                groups=groups,
                group_perm_ids=all_group_perm_ids,
                revoked_perm_ids=revoked_perm_ids,
            ):
                try:
                    self._revoke_all_direct(
                        drive, document_id, final_permissions, final_published_ids
                    )
                except EmailDocWriteError:
                    pass
                raise EmailDocWriteError("unexpected_acl")

            if submitter is not None:
                has_effective_submitter = any(
                    p.principal_type == "user"
                    and p.principal
                    and (p.principal.lower() == submitter or p.permission_id in submitter_perm_ids)
                    and (
                        (p.role == "reader" and not p.inherited)
                        or p.principal.lower() in self.admins
                    )
                    for p in final_permissions
                )
                if not has_effective_submitter:
                    raise EmailDocWriteError("sharing_incomplete")

            for email, expected_ids in group_perm_ids_by_email.items():
                has_effective_group = any(
                    p.principal_type == "group"
                    and p.principal
                    and (p.principal.lower() == email or p.permission_id in expected_ids)
                    and (
                        (p.role == "reader" and not p.inherited)
                        or p.principal.lower() in self.admins
                    )
                    for p in final_permissions
                )
                if not has_effective_group:
                    raise EmailDocWriteError("sharing_incomplete")

            verified_by_id: dict[str, str] = {}
            if submitter is not None:
                for pid in submitter_perm_ids:
                    verified_by_id[pid] = submitter
            for email, expected_ids in group_perm_ids_by_email.items():
                for pid in expected_ids:
                    verified_by_id[pid] = email
            return self._annotate_permissions(final_permissions, verified_by_id=verified_by_id)

    def fetch(self, document_id: str) -> EmailDocFetchResponse:
        with self._client() as drive:
            meta = self._tagged(drive, document_id)
            if meta.get("trashed"):
                raise EmailDocWriteError("google_404")
            permissions, published_ids = self._permissions(drive, document_id)
            if self._has_unsafe_permission(permissions, published_ids):
                raise EmailDocWriteError("unexpected_acl")
            content = _execute(drive.files().export(fileId=document_id, mimeType="text/plain"))
            return EmailDocFetchResponse(
                title=meta.get("name"),
                content=content.decode("utf-8"),
                permissions=self._annotate_permissions(permissions),
            )

    def status(self, document_id: str) -> str:
        with self._client() as drive:
            try:
                meta = self._tagged(drive, document_id)
            except EmailDocWriteError as exc:
                if exc.code == "google_404":
                    return "inaccessible"
                raise
            return "trashed" if meta.get("trashed") else "exists"

    def delete(self, document_id: str) -> None:
        with self._client() as drive:
            try:
                self._tagged(drive, document_id)
                try:
                    perms, published_ids = self._permissions(drive, document_id)
                    self._revoke_all_direct(drive, document_id, perms, published_ids)
                except EmailDocWriteError:
                    pass  # permanent deletion must still run if revocation failed
                _execute(drive.files().delete(fileId=document_id, supportsAllDrives=True))
            except EmailDocWriteError as exc:
                if exc.code == "google_404":
                    raise EmailDocWriteError("delete_unconfirmed") from None
                raise
