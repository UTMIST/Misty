"""One read-only stdio process per retrieval. Never inherit other service credentials."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from hmac import compare_digest
from secrets import token_urlsafe
from urllib.parse import unquote, urlsplit

from contracts.public_repository import RepositoryError

TOOLS = ("get_repository_tree", "get_file_contents", "search_code")
# JSON escaping and tree metadata can exceed the raw source limit.
MAX_FRAME = 3 * 1024 * 1024
MAX_GITHUB_BODY = 8 * 1024 * 1024


@asynccontextmanager
async def session(token, *, client, repo, budget):
    """Route each child GitHub request through the answer's shared budget."""
    connections = set()
    denied = False
    repo_prefix = f"/repos/UTMIST/{repo}/"
    child_token = token_urlsafe(32)
    child_authorization = f"Bearer {child_token}".encode()

    async def forward(reader):
        nonlocal denied
        request, *headers = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")
        method, target, _ = request.decode("ascii").split()
        if method != "GET" or not target.startswith("/api/v3/"):
            # The GHES host probe is also routed here, and is answered locally.
            return 404, b""
        headers = {
            name.lower(): value.strip()
            for line in headers
            for name, _, value in [line.partition(b":")]
        }
        if not compare_digest(headers.get(b"authorization", b""), child_authorization):
            return 403, b""
        target = target.removeprefix("/api/v3")
        path = unquote(urlsplit(target).path)
        suffix = path.removeprefix(repo_prefix)
        if path != "/search/code" and (
            not path.startswith(repo_prefix)
            or not (
                re.fullmatch(r"git/(?:trees|blobs)/[0-9a-f]{40}", suffix)
                or suffix.startswith("contents/")
            )
            or any(part in {"", ".", ".."} for part in suffix.split("/"))
        ):
            return 404, b""
        try:
            budget.charge(reserve=1)  # Keep the connector's final visibility check available.
        except RepositoryError:
            denied = True
            return 429, b""
        async with client.stream(
            "GET",
            target,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": headers.get(b"accept", b"application/vnd.github+json"),
            },
        ) as response:
            # Never send a Location header to the child or perform a redirected read.
            if not response.is_success:
                return (response.status_code if response.status_code >= 400 else 502), b""
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_GITHUB_BODY:
                    return 502, b""
            return response.status_code, data

    async def handle(reader, writer):
        try:
            try:
                async with asyncio.timeout(10):
                    status, body = await forward(reader)
            except Exception:
                status, body = 502, b""
            writer.write(
                f"HTTP/1.1 {status} GitHub\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            writer.write(body)
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    def connected(reader, writer):
        task = asyncio.create_task(handle(reader, writer))
        connections.add(task)
        task.add_done_callback(connections.discard)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, limit=16 * 1024)
    host = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        async with server, stdio(child_token, host) as tool:

            async def call(name, **args):
                try:
                    result = await tool(name, **args)
                except RepositoryError:
                    if denied:
                        raise RepositoryError("budget_exhausted") from None
                    raise
                if denied:
                    raise RepositoryError("budget_exhausted")
                return result

            yield call
    finally:
        server.close()
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        await server.wait_closed()


@asynccontextmanager
async def stdio(token, host):
    child = await asyncio.create_subprocess_exec(
        "/usr/local/bin/github-mcp-server",
        "stdio",
        "--read-only",
        "--tools",
        ",".join(TOOLS),
        "--gh-host",
        host,
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": token, "HTTP_PROXY": host, "HTTPS_PROXY": host},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=MAX_FRAME,
    )
    seq = 0

    async def send(method, params, *, notify=False):
        nonlocal seq
        seq += 1
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            msg["id"] = seq
        child.stdin.write(json.dumps(msg).encode() + b"\n")
        await child.stdin.drain()
        if notify:
            return
        # Notifications may precede a response. Bound those independently.
        for _ in range(8):
            try:
                line = await child.stdout.readline()
            except ValueError:
                raise RepositoryError("frame_too_large") from None
            frame = json.loads(line)
            if frame.get("jsonrpc") != "2.0":
                break
            if "id" not in frame and "method" in frame:
                continue
            if frame.get("id") == seq and isinstance(frame.get("result"), dict):
                return frame["result"]
            break
        raise RepositoryError("provider_unavailable")

    async def call(name, **args):
        if name not in TOOLS:
            raise ValueError("unsupported MCP operation")
        result = await send("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            raise RepositoryError("tool_unavailable")
        return result["content"]

    try:
        reply = await send(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "misty-connectors", "version": "1"},
            },
        )
        if (
            reply.get("protocolVersion") != "2025-06-18"
            or reply.get("serverInfo", {}).get("version") != "1.10.1"
        ):
            raise RepositoryError("provider_unavailable")
        await send("notifications/initialized", {}, notify=True)
        yield call
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.communicate()
