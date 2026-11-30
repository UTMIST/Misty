"""Exercise both real SDK retry loops with offline transports."""

from contextlib import contextmanager
import json
from types import SimpleNamespace

from anthropic import AnthropicBedrockMantle
import boto3
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ReadTimeoutError
import httpx
from platform_auth import telemetry
import pytest

from src.providers.base import LLMMessage, LLMRequest, LLMTool, ProviderUnavailable
from src.providers.bedrock import BedrockClaudeProvider
from src.providers.bedrock_converse import BedrockConverseProvider

MODEL = "claude-sonnet-4-6"


def payload(provider, status=200, *, invalid=False, usage=True):
    if status == 429:
        return (
            {"__type": "ThrottlingException", "message": "private vendor error"}
            if provider == "bedrock-converse"
            else {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "private vendor error"},
            }
        )
    if provider == "bedrock-converse":
        body = {
            "output": {
                "message": {"role": "assistant", "content": [{"text": "private completion"}]}
            },
            "stopReason": "end_turn",
            "metrics": {"latencyMs": 1},
        }
        counts = {"inputTokens": 0, "outputTokens": 7, "totalTokens": 7}
    else:
        body = {
            "id": "msg_example",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": "private completion"}],
            "stop_reason": "end_turn",
        }
        counts = {"input_tokens": 0, "output_tokens": 7}
    if usage:
        body["usage"] = counts
    if invalid:
        body["stopReason" if provider == "bedrock-converse" else "stop_reason"] = "invalid_reason"
    return body


@contextmanager
def adapter(provider, sequence, monkeypatch):
    sent = []

    def reply():
        next_response = sequence[len(sent)]
        sent.append(next_response)
        return next_response

    if provider == "bedrock":

        def send(request):
            status, body = reply()
            if status == 0:
                raise httpx.ReadTimeout("private diagnostic", request=request)
            return httpx.Response(status, json=body, headers={"retry-after-ms": "1"})

        sdk = AnthropicBedrockMantle(
            api_key="test-local",
            aws_region="us-east-1",
            max_retries=1,
            http_client=httpx.Client(transport=httpx.MockTransport(send), trust_env=False),
        )
        cls = BedrockClaudeProvider
    else:
        monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
        sdk = boto3.client(
            "bedrock-runtime",
            region_name="us-east-1",
            aws_access_key_id="local",
            aws_secret_access_key="test",
            config=Config(retries={"total_max_attempts": 2, "mode": "standard"}),
        )

        def send(request):
            status, body = reply()
            if status == 0:
                raise ReadTimeoutError(endpoint_url="http://local")
            data = json.dumps(body).encode()
            return AWSResponse(
                request.url,
                status,
                {"content-type": "application/json"},
                SimpleNamespace(stream=lambda: iter([data])),
            )

        monkeypatch.setattr(sdk._endpoint.http_session, "send", send)
        cls = BedrockConverseProvider
    try:
        yield cls(aws_region="us-east-1", default_model=MODEL, timeout_s=2, client=sdk), sent
    finally:
        sdk.close()


@pytest.fixture
def events(monkeypatch):
    received = []
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setattr(telemetry, "_emitter", SimpleNamespace(offer=received.append))
    return received


def chat(tools=False):
    return LLMRequest(
        messages=[LLMMessage(role="user", content="private prompt")],
        tools=[LLMTool("lookup", {"type": "object"})] if tools else [],
    )


@pytest.mark.parametrize("provider", ["bedrock", "bedrock-converse"])
@pytest.mark.parametrize(
    ("tools", "first", "expected"), [(False, 429, "rate_limited"), (True, 0, "timed_out")]
)
def test_sdk_retries_are_separate_sibling_attempts(
    provider, tools, first, expected, events, monkeypatch
):
    error_body = payload(provider, first)
    if first == 429:
        error_body["usage"] = (
            {"inputTokens": 3, "outputTokens": 0}
            if provider == "bedrock-converse"
            else {"input_tokens": 3, "output_tokens": 0}
        )
    sequence = [(first, error_body), (200, payload(provider))]
    with (
        adapter(provider, sequence, monkeypatch) as (backend, sent),
        telemetry.span("http.request", service="llm") as parent,
    ):
        result = backend.chat(chat(tools))
        assert len(sent) == 2
        assert result.output_tokens == 7
    calls = [e for e in events if e["operation"] == "provider.chat"]
    assert [e["event_name"] for e in calls] == ["start", "end", "start", "end"]
    assert [e["result"] for e in calls[1::2]] == [expected, "success"]
    assert [e.get("measures", {}) for e in calls[1::2]] == [
        {"input_tokens": 3, "output_tokens": 0} if first == 429 else {},
        {"input_tokens": 0, "output_tokens": 7},
    ]
    assert len({e["span_id"] for e in calls}) == 2
    assert all(
        e["parent_span_id"] == parent.ids["span_id"]
        and e["model"] == MODEL
        and e["provider"] == provider
        for e in calls
    )
    assert "private" not in json.dumps(calls)


@pytest.mark.parametrize("provider", ["bedrock", "bedrock-converse"])
def test_parser_error_retains_billable_usage(provider, events, monkeypatch):
    with adapter(provider, [(200, payload(provider, invalid=True))], monkeypatch) as (
        backend,
        sent,
    ):
        with pytest.raises(ProviderUnavailable):
            backend.chat(chat(True))
    assert len(sent) == 1
    assert events[-1]["result"] == "failed"
    assert events[-1]["measures"] == {"input_tokens": 0, "output_tokens": 7}


@pytest.mark.parametrize("provider", ["bedrock", "bedrock-converse"])
def test_invalid_usage_does_not_manufacture_zero(provider, events, monkeypatch):
    body = payload(provider)
    body["usage"] = (
        {"inputTokens": True, "outputTokens": "7"}
        if provider == "bedrock-converse"
        else {"input_tokens": True, "output_tokens": "7"}
    )
    with adapter(provider, [(200, body)], monkeypatch) as (backend, sent):
        with pytest.raises(ProviderUnavailable):
            backend.chat(chat(True))
    assert len(sent) == 1 and "measures" not in events[-1]


@pytest.mark.parametrize("provider", ["bedrock", "bedrock-converse"])
def test_rejected_preflight_and_telemetry_disabled(provider, events, monkeypatch):
    with adapter(provider, [(200, payload(provider))], monkeypatch) as (backend, sent):
        invalid = chat(True)
        invalid.tools.append(invalid.tools[0])
        with pytest.raises(ProviderUnavailable):
            backend.chat(invalid)
        assert sent == [] and events == []
        monkeypatch.setenv("TELEMETRY_ENABLED", "false")
        assert backend.chat(chat()).output_tokens == 7
    assert len(sent) == 1 and events == []


def test_converse_plain_missing_units_preserves_wire_default(events, monkeypatch):
    with adapter(
        "bedrock-converse", [(200, payload("bedrock-converse", usage=False))], monkeypatch
    ) as (backend, sent):
        reply = backend.chat(chat())
    assert len(sent) == 1 and (reply.input_tokens, reply.output_tokens) == (0, 0)
    assert events[-1]["result"] == "success" and "measures" not in events[-1]


@pytest.mark.parametrize("provider", ["bedrock", "bedrock-converse"])
def test_sdk_preparation_fails_before_any_send(provider, events, monkeypatch):
    from botocore.exceptions import NoCredentialsError

    def fail(*args, **kwargs):
        raise NoCredentialsError()

    with adapter(provider, [], monkeypatch) as (backend, sent):
        if provider == "bedrock":
            monkeypatch.setattr(backend._client, "_prepare_request", fail)

        else:
            backend._client.meta.events.register("before-sign.bedrock-runtime.Converse", fail)

        with pytest.raises((ProviderUnavailable, NoCredentialsError)):
            backend.chat(chat())
    assert sent == [] and events == []


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("status", [403, 429])
def test_converse_http_status_without_modeled_code(events, monkeypatch, tools, status):
    from src.providers.base import ProviderRateLimited

    receipt = {"message": "quota", "usage": {"inputTokens": 2, "outputTokens": 0}}
    with adapter("bedrock-converse", [(status, receipt)] * 2, monkeypatch) as (backend, sent):
        with pytest.raises(ProviderRateLimited if status == 429 else ProviderUnavailable):
            backend.chat(chat(tools))
    ends = [row for row in events if row["event_name"] == "end"]
    assert len(ends) == len(sent) > 0
    assert all(row["result"] == ("rate_limited" if status == 429 else "failed") for row in ends)
    assert all(row["measures"] == {"input_tokens": 2, "output_tokens": 0} for row in ends)


def test_mantle_shared_http_concurrent_registration_emits_one_span_per_send(events):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, BrokenBarrierError

    # Force a thread switch between deciding to install and publishing the hook.
    interleave = Barrier(2)

    class InterleavedHooks(list):
        def append(self, callback):
            try:
                interleave.wait(timeout=0.25)
            except BrokenBarrierError:
                pass
            super().append(callback)

    sent = []

    def receive(request):
        sent.append(request.url.path)
        return httpx.Response(200, json=payload("bedrock"))

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        http.event_hooks["request"] = InterleavedHooks(http.event_hooks["request"])
        sdk = AnthropicBedrockMantle(api_key="fixture", aws_region="us-east-1", http_client=http)

        def build():
            return BedrockClaudeProvider(
                aws_region="us-east-1", default_model=MODEL, timeout_s=1, client=sdk
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            tasks = [workers.submit(build) for _ in range(2)]
            providers = [task.result() for task in tasks]
        for provider in providers:
            provider.chat(chat())
    assert len(sent) == 2
    assert [r["result"] for r in events if r["event_name"] == "end"] == ["success", "success"]
