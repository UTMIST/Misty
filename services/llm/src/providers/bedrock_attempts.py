"""Keep a Bedrock SDK send open through final response validation, across retries."""

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar

from platform_auth.telemetry import enabled

from .raw_responses import decode_json_object
from .usage import provider_attempt

_active = ContextVar("bedrock_attempts", default=None)


class Attempts:
    def __init__(self, owner, provider, model):
        self.owner, self.provider, self.model = owner, provider, model
        self.stack = ExitStack()
        self.attempt = None

    def start(self):
        self.finish("failed")
        self.attempt = self.stack.enter_context(
            provider_attempt("provider.chat", self.provider, self.model)
        )

    def finish(self, result=None):
        if self.attempt is not None:
            if result:
                self.attempt.outcome(result)
            self.stack.close()
            self.attempt = None

    def wire_usage(self, body, input_key, output_key):
        # Only inspect the SDK's existing, bounded byte buffer. A malformed
        # envelope supplies no trustworthy units and cannot affect the request.
        if self.attempt is not None:
            try:
                data = decode_json_object(body)
            except (ValueError, TypeError, RecursionError, OverflowError):
                return
            values = data.get("usage")
            if isinstance(values, dict):
                self.attempt.usage(values.get(input_key), values.get(output_key))


def current(owner):
    series = _active.get()
    return series if series is not None and series.owner is owner else None


@contextmanager
def track(owner, provider, model):
    series = Attempts(owner, provider, model) if enabled() else None
    token = _active.set(series)
    try:
        # On the final send, the ordinary provider_attempt context sees SDK
        # translation and adapter response-validation errors as well as success.
        with series.stack if series is not None else nullcontext():
            yield
    finally:
        _active.reset(token)
