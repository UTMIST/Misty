"""Reconcile real SDK transport calls and terminal usage on offline responses."""

import json
from types import SimpleNamespace

import httpx
import pytest
from platform_auth import telemetry

from src.providers.base import (
    EmbeddingRequest,
    LLMMessage,
    LLMRequest,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
    ProviderUnsupportedModel,
)
from tests import test_openai_chat as chat
from tests import test_openai_embed as embed


@pytest.fixture
def events(monkeypatch):
    rows = []
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setattr(telemetry._emitter, "offer", rows.append)
    return rows


def test_chat_retry_under_one_request_preserves_counts_from_an_invalid_response(events):
    invalid = chat._response(output=[{"type": "private-unknown"}])
    request = LLMRequest(messages=[LLMMessage("user", "private-input")])
    with telemetry.span("http.request", service="llm") as parent:
        with chat._boundary([invalid, chat._response()]) as (provider, calls):
            with pytest.raises(ProviderUnavailable):
                provider.chat(request)
            result = provider.chat(request)
    attempts = [r for r in events if r["operation"] == "provider.chat" and r["event_name"] == "end"]
    assert len(calls) == len(attempts) == 2
    assert [r["result"] for r in attempts] == ["failed", "success"]
    assert len({r["span_id"] for r in attempts}) == 2
    assert all(r["parent_span_id"] == parent.ids["span_id"] for r in attempts)
    assert all(r["provider"] == "openai" and r["model"] == chat._MODEL for r in attempts)
    assert all(r["measures"] == {"input_tokens": 11, "output_tokens": 7} for r in attempts)
    assert (result.input_tokens, result.output_tokens) == (11, 7)
    assert "private-" not in json.dumps(events).lower()


@pytest.mark.parametrize(
    "wire_usage, expected",
    [
        ({"input_tokens": 0, "output_tokens": "private-unknown"}, {"input_tokens": 0}),
        ({"input_tokens": True, "output_tokens": 7}, {"output_tokens": 7}),
    ],
)
def test_invalid_chat_usage_keeps_only_the_known_dimension(events, wire_usage, expected):
    with chat._boundary([chat._response(usage=wire_usage)]) as (provider, calls):
        with pytest.raises(ProviderUnavailable):
            provider.chat(LLMRequest(messages=[LLMMessage("user", "private-message")]))
    assert len(calls) == 1
    assert events[-1]["measures"] == expected
    assert events[-1]["result"] == "failed"
    assert "private-" not in json.dumps(events)


@pytest.mark.parametrize(
    "options,error,result",
    [
        ({"status": 429}, ProviderRateLimited, "rate_limited"),
        ({"transport_error": httpx.ReadTimeout}, ProviderTimeout, "timed_out"),
    ],
)
def test_chat_upstream_failures_count_one_attempt_without_imputing_tokens(
    events, options, error, result
):
    with chat._boundary([{"error": {"message": "private-failure"}}], **options) as (
        provider,
        calls,
    ):
        with pytest.raises(error):
            provider.chat(LLMRequest(messages=[LLMMessage("user", "private-message")]))
    assert len(calls) == 1 and [r["event_name"] for r in events] == ["start", "end"]
    assert events[-1]["result"] == result and "measures" not in events[-1]


@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 0, "total_tokens": 0}, {"input_tokens": 0}),
        ({"prompt_tokens": True, "total_tokens": 8}, {}),
        ({}, {}),
    ],
)
def test_embedding_raw_usage_is_distinct_from_legacy_wire_default(events, usage, expected):
    upstream = embed._response(usage=SimpleNamespace(**usage))
    with embed._boundary(upstream, backend="sdk") as (provider, send):
        result = provider.embed(EmbeddingRequest(inputs=["private-batch"]))
    send.assert_called_once()
    headers = send.call_args.args[0].headers
    assert "traceparent" not in headers and "x-misty-traffic" not in headers
    assert result.input_tokens == 0
    assert events[-1]["result"] == "success" and events[-1].get("measures", {}) == expected
    assert events[-1]["model"] == "openai-embed-3-small"
    assert "private-batch" not in json.dumps(events)


def test_embedding_response_failure_keeps_usage_and_local_rejections_make_no_attempt(events):
    with embed._boundary(embed._response(data=[]), backend="sdk") as (provider, send):
        with pytest.raises(ProviderUnsupportedModel):
            provider.embed(EmbeddingRequest(inputs=["private-input"], model="private-model"))
        with pytest.raises(ProviderNotConfigured):
            embed._provider(api_key="").embed(EmbeddingRequest(inputs=["private-input"]))
        assert events == []
        with pytest.raises(ProviderUnavailable):
            provider.embed(EmbeddingRequest(inputs=["private-input"]))
    send.assert_called_once()
    assert events[-1]["result"] == "failed" and events[-1]["measures"] == {"input_tokens": 9}
    assert "private-" not in json.dumps(events)


@pytest.mark.parametrize(
    "adapter,status,usage,expected",
    [
        (
            "chat",
            429,
            {"input_tokens": 0, "output_tokens": 7},
            {"input_tokens": 0, "output_tokens": 7},
        ),
        ("embed", 500, {"prompt_tokens": 5, "output_tokens": 9}, {"input_tokens": 5}),
        ("chat", 500, {"input_tokens": "private-input", "output_tokens": 3}, {"output_tokens": 3}),
        ("embed", 429, None, {}),
    ],
)
def test_status_receipt_keeps_reported_usage_and_normalized_error(
    events, adapter, status, usage, expected
):
    from openai import OpenAI

    response = {"error": {"message": "private-failure", "usage": {"input_tokens": 9}}}
    if usage is not None:
        response["usage"] = usage
    sent = []

    def receive(request):
        sent.append(request.url.path)
        return httpx.Response(status, json=response)

    with httpx.Client(transport=httpx.MockTransport(receive), trust_env=False) as http:
        with OpenAI(
            api_key="private-key",
            base_url="https://openai.invalid/v1",
            max_retries=0,
            http_client=http,
        ) as sdk:
            with pytest.raises(ProviderRateLimited if status == 429 else ProviderUnavailable):
                if adapter == "chat":
                    provider = chat.OpenAIChatProvider(
                        client=sdk, api_key="", default_model=chat._MODEL, timeout_s=3
                    )
                    provider.chat(LLMRequest(messages=[LLMMessage("user", "private-input")]))
                else:
                    embed._provider(client=sdk).embed(EmbeddingRequest(["private-input"]))
    assert len(sent) == 1 and [r["event_name"] for r in events] == ["start", "end"]
    assert events[-1]["result"] == ("rate_limited" if status == 429 else "failed")
    assert events[-1].get("measures", {}) == expected
    assert "private-" not in json.dumps(events)


@pytest.mark.parametrize(
    "body",
    [
        b'{"usage":{"prompt_tokens":1,"prompt_tokens":8}}',
        b'{"usage":{"prompt_tokens":1},"usage":{"prompt_tokens":8}}',
        b'{"usage":{"prompt_tokens":1},"pad":"' + b"x" * (16 * 1024) + b'"}',
        None,
    ],
)
def test_openai_errors_with_ambiguous_large_or_unread_body_remain_unknown(events, body):
    from openai import RateLimitError
    from unittest.mock import Mock

    def unread():
        pytest.fail("telemetry attempted to consume the error stream")
        yield b""

    request = httpx.Request("POST", "https://openai.invalid/v1/embeddings")
    response = (
        httpx.Response(429, request=request, stream=unread())
        if body is None
        else httpx.Response(429, request=request, content=body)
    )
    error = RateLimitError(
        "private-error", response=response, body={"usage": {"prompt_tokens": 99}}
    )
    create = Mock(side_effect=error)
    client = Mock(embeddings=Mock(with_raw_response=Mock(create=create)))
    with pytest.raises(ProviderRateLimited):
        embed._provider(client=client).embed(EmbeddingRequest(["private-input"]))
    assert create.call_count == 1 and events[-1]["result"] == "rate_limited"
    assert "measures" not in events[-1] and "private-" not in json.dumps(events)


@pytest.mark.parametrize("first_status", [307, 429, None])
@pytest.mark.parametrize("adapter", ["chat", "embed"])
def test_openai_attempt_count_matches_redirects_and_sdk_retries(events, first_status, adapter):
    from openai import DefaultHttpxClient, OpenAI

    sends = []

    def receive(request):
        sends.append(request.url.path)
        if len(sends) == 1:
            if first_status is None:
                raise httpx.RemoteProtocolError("fixture protocol failure", request=request)
            return httpx.Response(
                first_status,
                headers={"location": "/v1/redirected", "retry-after-ms": "1"},
                json={
                    "error": {"message": "retry fixture"},
                    "usage": {"input_tokens": 2, "prompt_tokens": 2},
                },
            )
        if adapter == "embed":
            return httpx.Response(
                200,
                content=json.dumps(embed._response(), default=vars),
                headers={"Content-Type": "application/json"},
            )
        return httpx.Response(200, json=chat._response())

    with OpenAI(
        api_key="fixture",
        base_url="https://fixture.invalid/v1",
        max_retries=int(first_status != 307),
        http_client=DefaultHttpxClient(transport=httpx.MockTransport(receive)),
    ) as sdk:
        if adapter == "chat":
            provider = chat.OpenAIChatProvider(
                client=sdk, api_key="", default_model=chat._MODEL, timeout_s=3
            )
            provider.chat(LLMRequest(messages=[LLMMessage("user", "sample")]))
        else:
            embed._provider(client=sdk).embed(EmbeddingRequest(["sample"]))

    ends = [row for row in events if row["event_name"] == "end"]
    assert len(sends) == len({row["span_id"] for row in ends}) == 2
    assert [row["result"] for row in ends] == [
        "rate_limited" if first_status == 429 else "failed",
        "success",
    ]
    assert ends[0].get("measures", {}) == ({} if first_status is None else {"input_tokens": 2})


@pytest.mark.parametrize("overlap", [False, True])
def test_shared_http_client_counts_one_send_per_sdk(events, overlap):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from anthropic import AnthropicBedrockMantle
    from openai import OpenAI

    from src.providers.bedrock import BedrockClaudeProvider
    from tests import test_bedrock_usage as bedrock

    sends = []
    both_sending = Barrier(2)

    def receive(request):
        sends.append(request.url.path)
        if overlap:
            both_sending.wait(timeout=3)
        body = (
            chat._response()
            if request.url.path.endswith("/responses")
            else bedrock.payload("bedrock")
        )
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(receive)) as http:
        aws = AnthropicBedrockMantle(api_key="fixture", aws_region="us-east-1", http_client=http)
        sdk = OpenAI(api_key="fixture", base_url="https://fixture.invalid/v1", http_client=http)
        mantle = BedrockClaudeProvider(
            aws_region="us-east-1", default_model=bedrock.MODEL, timeout_s=1, client=aws
        )
        openai = chat.OpenAIChatProvider(
            client=sdk, api_key="", default_model=chat._MODEL, timeout_s=1
        )
        if overlap:
            with ThreadPoolExecutor(max_workers=2) as workers:
                calls = [
                    workers.submit(provider.chat, bedrock.chat()) for provider in (openai, mantle)
                ]
                for call in calls:
                    call.result()
        else:
            openai.chat(bedrock.chat())
            mantle.chat(bedrock.chat())

    assert len(sends) == 2
    ends = [r for r in events if r["event_name"] == "end"]
    assert sorted((r["provider"], r["result"]) for r in ends) == [
        ("bedrock", "success"),
        ("openai", "success"),
    ]
    assert len({r["span_id"] for r in ends}) == len(sends)
