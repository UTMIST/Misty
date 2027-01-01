"""An in-memory documentation-system client for tests.

Inject it with `app.dependency_overrides[get_documents] = lambda: fake`. All
data is synthetic. Each document lists the person ids allowed to see it, so a
test can check that a caller only gets what that person may see.

Responses have documentation-system's real shapes (a `SearchHit` with its
`chunk` citation, a full `Doc` with grants and owners), so a test can check the
gateway drops every field it must not pass on.
"""

import hashlib
from uuid import UUID

import anyio

from contracts.documents import DocumentsUnavailable
from src.documents.http_client import MAX_K, MAX_QUERY_CHARS

# documentation-system's own snapshot length for web and connector fetches.
SNAPSHOT_CHARS = 2000


class FakeDocumentsClient:
    def __init__(self, docs: list[dict] | None = None, *, down: bool = False) -> None:
        # Each doc: {"id": str, "title": str, "url": str, "text": str,
        #            "visible_to": [person ids]}, optionally "active": bool,
        #            "purged": bool, "snapshot": str (default text[:2000]) and
        #            "passages": [(start, end)] (default the whole text).
        self._docs = docs or []
        self.down = down
        # When set, every call waits for it first: tests use it to hold a call
        # in flight (timeouts, cancellation, concurrency).
        self.gate: anyio.Event | None = None
        self.started = 0
        self.cancelled = 0
        self.calls: list[tuple] = []
        self.closed = False

    def _visible(self, person_id: UUID) -> list[dict]:
        return [d for d in self._docs if str(person_id) in d.get("visible_to", [])]

    async def _enter(self) -> None:
        self.started += 1
        if self.gate is not None:
            try:
                await self.gate.wait()
            except anyio.get_cancelled_exc_class():
                self.cancelled += 1
                raise
        if self.down:
            raise DocumentsUnavailable("fake documentation-system down")

    async def search(self, person_id: UUID, query: str, k: int = 10) -> list[dict]:
        # Same input rules as the real client, so a test can't pass on input
        # documentation-system would reject.
        if not query.strip() or len(query) > MAX_QUERY_CHARS or "\x00" in query:
            raise ValueError("invalid query")
        if type(k) is not int or not 1 <= k <= MAX_K:
            raise ValueError("invalid k")
        self.calls.append(("search", str(person_id), query, k))
        await self._enter()
        terms = query.lower().split()
        hits = []
        for d in self._visible(person_id):
            if not d.get("active", True) or d.get("purged"):
                continue  # documentation-system's search skips inactive docs
            text = d.get("text", "")
            for ordinal, (start, end) in enumerate(d.get("passages", [(0, len(text))])):
                passage = text[start:end]
                if all(t in passage.lower() for t in terms):
                    hits.append(_hit(d, ordinal, start, end, passage, score=1 / (61 + len(hits))))
        return hits[:k]

    async def get_doc(self, person_id: UUID, doc_id: UUID) -> dict | None:
        self.calls.append(("get_doc", str(person_id), str(doc_id)))
        await self._enter()
        for d in self._visible(person_id):
            if d["id"] == str(doc_id):
                return _doc(d)
        return None

    async def aclose(self) -> None:
        self.closed = True


def _hit(d: dict, ordinal: int, start: int, end: int, passage: str, score: float) -> dict:
    return {
        "doc_id": d["id"],
        "title": d.get("title"),
        "url": d.get("url", f"https://example.test/{d['id']}"),
        "source_id": "gdocs",
        "text": passage,
        "chunk": {
            "ordinal": ordinal,
            "start_offset": start,
            "end_offset": end,
            "source_content_hash": hashlib.sha256(d.get("text", "").encode()).hexdigest(),
        },
        "score": score,
    }


def _doc(d: dict) -> dict:
    """A `Doc` as GET /docs/{id} returns it, including fields the gateway must drop."""
    text = d.get("text", "")
    url = d.get("url", f"https://example.test/{d['id']}")
    return {
        "id": d["id"],
        "url": url,
        "url_normalized": url.lower(),
        "title": d.get("title"),
        "source_id": "gdocs",
        "description": "synthetic private description",
        "owning_team_id": "33333333-3333-3333-3333-333333333333",
        "owning_team_label": "Synthetic Team",
        "owning_person_id": "44444444-4444-4444-4444-444444444444",
        "owning_person_label": "Synthetic Owner",
        "content_snapshot": d.get("snapshot", text[:SNAPSHOT_CHARS] or None),
        "fetched_at": "2026-11-30T12:00:00Z",
        "purged_at": "2026-12-01T00:00:00Z" if d.get("purged") else None,
        "source_access_synced_at": "2026-11-30T12:00:00Z",
        "source_access_attempted_at": "2026-11-30T12:00:00Z",
        "active": d.get("active", True),
        "tags": ["synthetic"],
        "grants": [
            {
                "grantee_type": "person",
                "grantee_id": d.get("visible_to", [None])[0],
                "grantee_label": "Synthetic Grantee",
                "created_at": "2026-11-30T12:00:00Z",
                "created_by": "synthetic",
                "origin": "google_drive",
                "source_permission_id": "synthetic-permission",
                "source_principal": "grantee@example.test",
                "source_role": "reader",
                "source_inherited": False,
                "source_inherited_from": [],
                "source_expires_at": None,
                "expires_at": None,
            }
        ],
        "created_at": "2026-11-30T12:00:00Z",
        "updated_at": "2026-11-30T12:00:00Z",
        "created_by": "synthetic",
        "updated_by": "synthetic",
    }
