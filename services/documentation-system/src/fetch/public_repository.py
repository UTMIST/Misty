"""Typed, fixed connectors operations; provider response bodies never become errors."""

import httpx

from contracts.public_repository import Evidence, RepositoryError


class HttpPublicRepositories:
    def __init__(self, base_url, api_key):
        self.url = base_url
        self.key = api_key

    async def _post(self, path, body):
        async with httpx.AsyncClient(
            base_url=self.url, timeout=58, follow_redirects=False
        ) as client:
            try:
                async with client.stream(
                    "POST",
                    f"/github/public/{path}",
                    json=body.model_dump(),
                    headers={"X-API-Key": self.key},
                ) as response:
                    codes = {
                        403: "access_denied",
                        404: "branch_missing",
                        429: "budget_exhausted",
                        503: "disabled",
                    }
                    if response.status_code in codes:
                        raise RepositoryError(codes[response.status_code])
                    response.raise_for_status()
                    if path == "check":
                        if response.status_code != 204:
                            raise ValueError
                        return
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 64 * 1024:
                            raise ValueError
                    return Evidence.model_validate_json(content)
            except (ValueError, httpx.HTTPError):
                raise RepositoryError("provider_unavailable") from None

    async def check(self, repo):
        await self._post("check", repo)

    async def read(self, selection):
        return await self._post("read", selection)
