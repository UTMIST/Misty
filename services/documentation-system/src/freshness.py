"""Best-effort source freshness sampling outside refresh guard transactions."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from threading import Lock, Thread

from platform_auth import telemetry

from contracts.embedder import RESOLVED_EMBED_MODELS
from contracts.storage import StorageAdapter
from src.config import get_settings
from src.source_access import GOOGLE_SOURCE_IDS

OpenStorage = Callable[[], AbstractContextManager[StorageAdapter]]


class FreshnessSampler:
    """One active catalog read and at most one pending release per API process."""

    def __init__(self, open_storage: OpenStorage):
        self._open_storage = open_storage
        self._lock = Lock()
        self._thread: Thread | None = None
        self._pending: tuple[str | None, str] | None = None
        self._closed = False

    def offer(self) -> None:
        if not telemetry.enabled():
            return
        headers = telemetry.trace_headers()
        # Keep only attested scalar context. The request and its dependencies
        # can be torn down as soon as the guard-release response is sent.
        evidence = (headers.get("traceparent"), headers.get("x-misty-traffic", "background"))
        with self._lock:
            if self._closed:
                return
            if self._thread is not None:
                self._pending = evidence
                return
            self._thread = Thread(
                target=self._run, args=(evidence,), daemon=True, name="catalog-freshness"
            )
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending = None
        # The active daemon owns its connection and closes it when the bounded
        # read finishes. Shutdown does not wait for a stalled database/network.

    def _run(self, evidence: tuple[str | None, str]) -> None:
        while True:
            try:
                with telemetry.span(
                    "catalog.freshness",
                    service="documentation-system",
                    link=evidence[0],
                    traffic=evidence[1],
                ) as call:
                    settings = get_settings()
                    now = datetime.now(timezone.utc)
                    with self._open_storage() as storage:
                        counts = storage.source_freshness(
                            sorted(GOOGLE_SOURCE_IDS),
                            RESOLVED_EMBED_MODELS[settings.search_embed_model],
                            now - timedelta(hours=settings.source_access_refresh_after_hours),
                            now,
                        )
                    with self._lock:
                        if self._closed or self._pending is not None:
                            call.outcome("incomplete")
                        else:
                            for name, value in counts.items():
                                call.measure(name, value)
            except Exception:
                # The span already records a failed measurement. Never expose
                # adapter errors or allow one failed sample to leak capacity.
                pass
            with self._lock:
                if self._pending is None:
                    self._thread = None
                    return
                evidence, self._pending = self._pending, None
