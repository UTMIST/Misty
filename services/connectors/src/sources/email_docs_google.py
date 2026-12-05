"""OAuth writer for Misty-archived email Docs. Never rewrites a document body."""

from contextlib import contextmanager
from io import BytesIO
from uuid import UUID

from contracts.email_docs import (
    CreateEmailDoc,
    EmailDocWriteError,
    GoogleEmailDoc,
    TaggedEmailDoc,
)
from contracts.fetch import FetchResponse, SourcePermission
from src.sources.base import SourceError
from src.sources.google import GOOGLE_DOC, _read_permissions

FOLDER = "application/vnd.google-apps.folder"
SUBMISSION_TAG = "misty_email_submission_id"
ATTEMPT_TAG = "misty_attempt_id"


def _execute(request):
    from googleapiclient.errors import HttpError

    try:
        return request.execute(num_retries=0)
    except HttpError as exc:
        status = exc.resp.status
        raise EmailDocWriteError(
            f"google_{status}", uncertain=status >= 500 or status in {408, 429}
        ) from None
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

    def _permissions(self, drive, file_id: str) -> list[SourcePermission]:
        try:
            return [SourcePermission(**vars(p)) for p in _read_permissions(drive, file_id)]
        except SourceError:
            raise EmailDocWriteError("acl_unavailable") from None

    def _admin_only_acl(self, permissions: list[SourcePermission]) -> bool:
        return bool(permissions) and all(
            p.principal_type in {"user", "group"}
            and p.principal
            and p.principal.lower() in self.admins
            for p in permissions
        )

    def _has_unsafe_permission(self, permissions: list[SourcePermission]) -> bool:
        if not permissions:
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

    def _exact_acl(
        self,
        permissions: list[SourcePermission],
        *,
        submitter: str | None,
        groups: set[str],
    ) -> bool:
        if not permissions:
            return False
        for p in permissions:
            if p.principal_type not in {"user", "group"} or not p.principal:
                return False
            email = p.principal.lower()
            if email in self.admins:
                continue
            if p.inherited or p.role != "reader":
                return False
            if p.principal_type == "user" and submitter and email == submitter:
                continue
            if p.principal_type == "group" and email in groups:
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
        if not self._admin_only_acl(self._permissions(drive, folder_id)):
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

    def _revoke_all_direct(self, drive, file_id: str, permissions: list[SourcePermission]) -> None:
        for p in permissions:
            if p.role != "owner" and not p.inherited:
                _execute(
                    drive.permissions().delete(
                        fileId=file_id, permissionId=p.permission_id, supportsAllDrives=True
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
    ) -> list[SourcePermission]:
        submitter = submitter_email.strip().lower() if submitter_email is not None else None
        if submitter is not None and not _valid_email(submitter):
            raise EmailDocWriteError("invalid_principal")
        cleaned_groups = [email.strip().lower() for email in reader_groups]
        if any(not _valid_email(email) for email in cleaned_groups):
            raise EmailDocWriteError("invalid_principal")
        groups = set(cleaned_groups)

        with self._client() as drive:
            self._tagged(drive, document_id)
            permissions = self._permissions(drive, document_id)
            if self._has_unsafe_permission(permissions):
                try:
                    self._revoke_all_direct(drive, document_id, permissions)
                except EmailDocWriteError:
                    pass  # inherited access may be irrevocable: caller must delete
                raise EmailDocWriteError("unexpected_acl")

            # 1. Revoke any prior direct non-admin reader shares no longer in target set.
            for p in permissions:
                if p.role == "owner" or p.inherited:
                    continue
                email = (p.principal or "").lower()
                if email in self.admins:
                    continue
                keep_submitter = (
                    p.principal_type == "user" and submitter is not None and email == submitter
                )
                keep_group = p.principal_type == "group" and email in groups
                if not (keep_submitter or keep_group):
                    _execute(
                        drive.permissions().delete(
                            fileId=document_id,
                            permissionId=p.permission_id,
                            supportsAllDrives=True,
                        )
                    )

            # 2. Grant missing submitter private reader access.
            if submitter is not None and submitter not in self.admins:
                has_submitter = any(
                    p.principal_type == "user"
                    and (p.principal or "").lower() == submitter
                    and p.role == "reader"
                    and not p.inherited
                    for p in permissions
                )
                if not has_submitter:
                    _execute(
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

            # 3. Grant missing team Google Group reader shares.
            for email in sorted(groups):
                if email in self.admins:
                    continue
                has_group = any(
                    p.principal_type == "group"
                    and (p.principal or "").lower() == email
                    and p.role == "reader"
                    and not p.inherited
                    for p in permissions
                )
                if not has_group:
                    _execute(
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

            # 4. Authoritative read-back check before returning ACL evidence.
            final_permissions = self._permissions(drive, document_id)
            if not self._exact_acl(final_permissions, submitter=submitter, groups=groups):
                try:
                    self._revoke_all_direct(drive, document_id, final_permissions)
                except EmailDocWriteError:
                    pass
                raise EmailDocWriteError("unexpected_acl")

            if submitter is not None and submitter not in self.admins:
                actual_users = {
                    p.principal.lower()
                    for p in final_permissions
                    if p.principal_type == "user"
                    and p.principal
                    and p.role == "reader"
                    and not p.inherited
                }
                if submitter not in actual_users:
                    raise EmailDocWriteError("sharing_incomplete")

            required_groups = groups - self.admins
            actual_groups = {
                p.principal.lower()
                for p in final_permissions
                if p.principal_type == "group"
                and p.principal
                and p.role == "reader"
                and not p.inherited
            }
            if not required_groups.issubset(actual_groups):
                raise EmailDocWriteError("sharing_incomplete")

            return final_permissions

    def fetch(self, document_id: str) -> FetchResponse:
        with self._client() as drive:
            meta = self._tagged(drive, document_id)
            if meta.get("trashed"):
                raise EmailDocWriteError("google_404")
            permissions = self._permissions(drive, document_id)
            content = _execute(drive.files().export(fileId=document_id, mimeType="text/plain"))
            return FetchResponse(
                title=meta.get("name"), content=content.decode("utf-8"), permissions=permissions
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
                    self._revoke_all_direct(
                        drive, document_id, self._permissions(drive, document_id)
                    )
                except EmailDocWriteError:
                    pass  # permanent deletion must still run if revocation failed
                _execute(drive.files().delete(fileId=document_id, supportsAllDrives=True))
            except EmailDocWriteError as exc:
                if exc.code == "google_404":
                    raise EmailDocWriteError("delete_unconfirmed") from None
                raise
