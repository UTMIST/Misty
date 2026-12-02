"""Meter vendor calls at the adapter boundary before wire defaults are applied."""

from contextlib import contextmanager

from platform_auth import span

from .base import ProviderRateLimited, ProviderTimeout


class AttemptUsage:
    def __init__(self, call):
        self.call = call

    def outcome(self, result):
        self.call.outcome(result)

    def usage(self, input_tokens, output_tokens=None):
        self.call.measure("input_tokens", input_tokens)
        self.call.measure("output_tokens", output_tokens)


@contextmanager
def provider_attempt(operation, provider, model):
    with span(operation, service="llm", provider=provider, model=model) as call:
        try:
            yield AttemptUsage(call)
        except ProviderRateLimited:
            call.outcome("rate_limited")
            raise
        except ProviderTimeout:
            call.outcome("timed_out")
            raise
