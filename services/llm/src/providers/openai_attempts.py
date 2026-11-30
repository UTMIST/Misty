"""Observe each HTTPX send while preserving SDK retries, redirects and response validation."""

from contextlib import contextmanager
from threading import Lock

from httpx import ResponseNotRead
from platform_auth.telemetry import enabled

from . import sdk_attempts
from .usage import provider_attempt

_hook_lock = Lock()


def _install_hooks(http):
    def before_send(request):
        series = sdk_attempts.current(http, "openai")
        if series is None:
            return
        if series.attempt is not None:
            # HTTPX and the SDK have now handled the previous response. Inspect only
            # bytes they already buffered, including an intermediate retry receipt.
            response = series.response
            # A retry without response headers proves a failed send. HTTPX
            # request hooks cannot distinguish a protocol error from a timeout.
            result = "failed"
            if response is not None:
                if response.status_code == 429:
                    result = "rate_limited"
                try:
                    body = response.content
                except ResponseNotRead:
                    body = None
                if body is not None and len(body) <= 16 * 1024:
                    if series.operation == "provider.chat":
                        series.wire_usage(body, "input_tokens", "output_tokens")
                    else:
                        series.wire_usage(body, "prompt_tokens", None)
            series.finish(result)
        series.response = None
        series.start()

    def after_headers(response):
        if series := sdk_attempts.current(http, "openai"):
            series.response = response

    with _hook_lock:
        if getattr(http, "_misty_usage_hooks", False):
            return
        http.event_hooks["response"].append(after_headers)
        http.event_hooks["request"].append(before_send)
        http._misty_usage_hooks = True


@contextmanager
def track_openai(client, operation, model):
    from openai import OpenAI

    if not enabled() or not isinstance(client, OpenAI):
        with provider_attempt(operation, "openai", model) as attempt:
            yield attempt
        return
    http = client._client
    _install_hooks(http)
    with sdk_attempts.track(http, "openai", model, operation) as series:
        yield series
