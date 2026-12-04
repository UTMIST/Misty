"""Content-free failures and validated responses from the connector email Doc writer."""

import re

import httpx
from pydantic import TypeAdapter

from contracts.email import EmailDocWriteError, TaggedEmailDoc
from contracts.fetcher import FetchResult, SourcePermission

_ALLOWED_CODES = {
    "unexpected_acl",
    "google_404",
    "writer_not_configured",
    "unsafe_destination",
    "invalid_destination",
    "delete_unconfirmed",
    "not_email_doc",
    "invalid_principal",
    "sharing_incomplete",
}


class HttpEmailDocWriter:
    def __init__(self, base_url: str, api_key: str, *, client: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.client = client

    def _call(self, method: str, path: str, body: dict | None = None):
        client = self.client or httpx.Client(timeout=45)
        try:
            response = client.request(
                method,
                f"{self.base_url}/google/email-docs{path}",
                headers={"X-API-Key": self.api_key},
                json=body,
            )
            if response.status_code >= 300:
                code = "connector_failure"
                uncertain = response.status_code >= 500 or response.status_code in {408, 429}
                try:
                    detail = response.json()["detail"]
                    if isinstance(detail, dict):
                        if detail.get("code") in _ALLOWED_CODES:
                            code = detail["code"]
                        if isinstance(detail.get("uncertain"), bool):
                            uncertain = detail["uncertain"]
                except (KeyError, ValueError, TypeError):
                    pass
                raise EmailDocWriteError(code, uncertain=uncertain)
            return response.json()
        except EmailDocWriteError:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            raise EmailDocWriteError("connector_unavailable", uncertain=True) from None
        finally:
            if self.client is None:
                client.close()

    def create(self, **body) -> str:
        data = self._call(
            "POST",
            "",
            {k: str(v) if k in {"submission_id", "attempt_id"} else v for k, v in body.items()},
        )
        file_id = data.get("document_id") if isinstance(data, dict) else None
        if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", file_id):
            raise EmailDocWriteError("invalid_create_response", uncertain=True)
        return file_id

    def search(self, submission_id) -> list[TaggedEmailDoc]:
        try:
            return TypeAdapter(list[TaggedEmailDoc]).validate_python(
                self._call("POST", "/search", {"submission_id": str(submission_id)})
            )
        except ValueError:
            raise EmailDocWriteError("invalid_search_response") from None

    def share(
        self,
        document_id: str,
        submitter_email: str | None,
        reader_groups: list[str],
    ) -> list[SourcePermission]:
        try:
            return TypeAdapter(list[SourcePermission]).validate_python(
                self._call(
                    "PUT",
                    f"/{document_id}/sharing",
                    {
                        "submitter_email": submitter_email,
                        "reader_groups": reader_groups,
                    },
                )
            )
        except ValueError:
            raise EmailDocWriteError("invalid_sharing_response") from None

    def fetch(self, document_id: str) -> FetchResult:
        try:
            result = FetchResult.model_validate(self._call("POST", f"/{document_id}/fetch"))
            if result.permissions is None:
                raise ValueError("missing ACL")
            return result.model_copy(
                update={"content_snapshot": (result.content or "")[:4000] or None}
            )
        except ValueError:
            raise EmailDocWriteError("invalid_fetch_response") from None

    def status(self, document_id: str) -> str:
        data = self._call("GET", f"/{document_id}/status")
        state = data.get("status") if isinstance(data, dict) else None
        if state not in {"exists", "trashed", "deleted", "inaccessible"}:
            raise EmailDocWriteError("invalid_status_response")
        return state

    def delete(self, document_id: str) -> None:
        self._call("DELETE", f"/{document_id}")
