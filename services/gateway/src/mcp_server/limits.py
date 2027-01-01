"""Per-member limits on MCP tool calls.

Counted against the person id from the member's session, never against
anything the agent sends, so the set of identities is bounded by real members.
In-memory and process-local, like the /v1 quotas: the gateway runs one replica.

Starting points from docs/MISTY-MCP.md, to adjust after measuring. Search has
its own lower budget because every search makes a paid embedding call.
"""

from contextlib import contextmanager
import math
from threading import Lock
from typing import Iterator
from uuid import UUID

from src.api.ratelimit import FixedWindowCounter

CALLS_PER_MINUTE = 30
SEARCHES_PER_MINUTE = 10
CONCURRENT_CALLS = 4
WINDOW_S = 60.0
# What a refused concurrent call is told to wait: one of its own calls
# finishing frees a slot, and a tool call is bounded by TOOL_DEADLINE_S.
CONCURRENCY_RETRY_S = 1


class RateLimited(Exception):
    def __init__(self, retry_after_s: int) -> None:
        super().__init__("rate limited")
        self.retry_after_s = retry_after_s


class MemberLimits:
    def __init__(
        self,
        *,
        calls_per_minute: int = CALLS_PER_MINUTE,
        searches_per_minute: int = SEARCHES_PER_MINUTE,
        concurrent: int = CONCURRENT_CALLS,
        window_s: float = WINDOW_S,
    ) -> None:
        self.calls = FixedWindowCounter(limit=calls_per_minute, window_s=window_s)
        self.searches = FixedWindowCounter(limit=searches_per_minute, window_s=window_s)
        self._concurrent = concurrent
        self._active: dict[UUID, int] = {}
        self._lock = Lock()

    def charge(self, person_id: UUID, *, search: bool) -> None:
        """Count one call (and one search). Raises RateLimited over a limit.

        A refused call counts against nothing: every budget is checked before
        any is spent, so an agent retrying a refused search doesn't use up the
        calls it needs for get_document and whoami.
        """
        identity = str(person_id)
        counters = [self.calls, self.searches] if search else [self.calls]
        with self._lock:  # check-then-hit as one step across both counters
            over = [c for c in counters if not c.allows(identity)]
            if over:
                wait = max(c.remaining_s(identity) for c in over)
                raise RateLimited(max(1, math.ceil(wait)))
            for counter in counters:
                counter.hit(identity)

    @contextmanager
    def slot(self, person_id: UUID) -> Iterator[None]:
        """Hold one of the member's concurrent-call slots for the block."""
        with self._lock:
            active = self._active.get(person_id, 0)
            if active >= self._concurrent:
                raise RateLimited(CONCURRENCY_RETRY_S)
            self._active[person_id] = active + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._active[person_id] - 1
                if remaining:
                    self._active[person_id] = remaining
                else:
                    # Dropped at zero, so the dict holds only members mid-call.
                    del self._active[person_id]

    def active(self, person_id: UUID) -> int:
        with self._lock:
            return self._active.get(person_id, 0)

    def clear(self) -> None:
        self.calls.clear()
        self.searches.clear()
        with self._lock:
            self._active.clear()
