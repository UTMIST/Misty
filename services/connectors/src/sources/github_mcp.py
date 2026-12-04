"""One read-only stdio process per retrieval. Never inherit other service credentials."""

import asyncio
import json
from contextlib import asynccontextmanager

from contracts.public_repository import RepositoryError

TOOLS = ("get_repository_tree", "get_file_contents", "search_code")
# JSON escaping and tree metadata can exceed the raw source limit.
MAX_FRAME = 3 * 1024 * 1024


@asynccontextmanager
async def session(token: str):
    child = await asyncio.create_subprocess_exec(
        "/usr/local/bin/github-mcp-server",
        "stdio",
        "--read-only",
        "--tools",
        ",".join(TOOLS),
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": token},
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
