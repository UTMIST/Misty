from decimal import Decimal, InvalidOperation

import httpx

from platform_auth.telemetry import trace_headers

from contracts.login import (
    VerificationCheckRejected,
    VerificationRateLimited,
    VerificationTimeout,
    VerificationUnavailable,
)


def _consistent_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields and fields[key] != value:
            raise ValueError("conflicting receipt members")
        fields[key] = value
    return fields


def _number(text):
    # No documented receipt field is numeric. Keep any extension's exact
    # decimal value, tagged so that JSON true cannot compare equal to one.
    # JSON arrays decode as lists and therefore cannot imitate this tuple.
    return (Decimal(text),)


def _invalid_constant(_):
    raise ValueError("invalid JSON constant")


def _receipt(response):
    try:
        data = response.json(
            object_pairs_hook=_consistent_fields,
            parse_int=_number,
            parse_float=_number,
            parse_constant=_invalid_constant,
        )
    except (ValueError, InvalidOperation, RecursionError):
        raise VerificationUnavailable("invalid verification response") from None
    if not isinstance(data, dict):
        raise VerificationUnavailable("invalid verification response")
    return data


class HttpVerificationClient:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None):
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=httpx.Timeout(10.0))
        self._client.headers["X-API-Key"] = api_key

    def close(self) -> None:
        self._client.close()

    def _post(self, path: str, payload: dict) -> httpx.Response:
        try:
            response = self._client.post(
                f"{self._base_url}/verification/{path}",
                json=payload,
                headers=trace_headers(),
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise VerificationTimeout("verification unreachable") from None
        except httpx.HTTPError:
            raise VerificationUnavailable("verification unreachable") from None

        if response.status_code in (408, 504):
            raise VerificationTimeout("verification request timed out")
        return response

    def request_code(self, subject: str, email: str) -> None:
        response = self._post("request-code", {"subject": subject, "email": email})
        if response.status_code == 429:
            delay = response.headers.get("Retry-After", "")
            known_cooldown = _receipt(response) == {"detail": "rate_limited"}
            if known_cooldown and len(delay) <= 2 and delay.isascii() and delay.isdecimal():
                seconds = int(delay)
                if 1 <= seconds <= 60:
                    raise VerificationRateLimited(seconds)
        if response.status_code != 202:
            raise VerificationUnavailable("code delivery unavailable")

        if _receipt(response).get("status") != "sent":
            raise VerificationUnavailable("invalid delivery acknowledgement")

    def confirm_code(self, subject: str, code: str) -> str | None:
        response = self._post("confirm-code", {"subject": subject, "code": code})
        if response.status_code == 410:
            raise VerificationCheckRejected("expired")
        if response.status_code == 429:
            raise VerificationCheckRejected("rate_limited")
        if response.status_code in {400, 404}:
            return None
        if response.status_code != 200:
            raise VerificationUnavailable("verification unavailable")
        data = _receipt(response)
        if (
            data.get("verified") is not True
            or data.get("subject") != subject
            or not isinstance(data.get("email"), str)
        ):
            raise VerificationUnavailable("invalid verification response")
        return data["email"]
