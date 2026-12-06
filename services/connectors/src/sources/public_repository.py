"""Read-only GitHub installation access and bounded, revision-pinned MCP navigation."""

import hashlib
import json
import re
import time
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

import httpx
from google.auth import jwt

from contracts.public_repository import Evidence, Excerpt, RepositoryError, ProviderBudget
from src.sources.github_mcp import session

SHA = re.compile(r"[0-9a-f]{40}")
EXTENSIONS = set(
    ".py .js .jsx .mjs .cjs .ts .tsx .mts .cts .sh .bash .sql .md .rst .txt .json .yaml .yml .toml .ini".split()
)
SKIP = {
    "node_modules",
    "vendor",
    "dist",
    "build",
    "generated",
    "__pycache__",
    "coverage",
    "third_party",
    "third-party",
    ".git",
    ".venv",
    "venv",
    "site-packages",
    ".next",
}
EXCLUDED_NAME = re.compile(
    r"^\.env($|\.)|credential|secret|private[-_]?key|^id_(rsa|dsa|ecdsa|ed25519)"
    r"|service[-_]?account|tokens?($|[._-])|\.(pem|key|p12|pfx)($|\.)"
    r"|\.min\.|\.lock($|\.)|[-.]lock\.(json|yaml|yml)$|\.(generated|gen)\."
)
MAX_FILE = 256 * 1024


def eligible(entry):
    path = entry["path"]
    parts = path.lower().split("/")
    name = parts[-1]
    return (
        entry["type"] == "blob"
        and entry["mode"] in {"100644", "100755"}
        and type(entry.get("size")) is int
        and 0 < entry["size"] <= MAX_FILE
        and SHA.fullmatch(entry["sha"])
        and len(path.encode()) <= 1024
        and not any(ord(c) < 32 or ord(c) == 127 for c in path)
        and "\\" not in path
        and not any(p in SKIP or p in {"", ".", ".."} for p in parts)
        and not any(EXCLUDED_NAME.search(p) for p in parts)
        and (PurePosixPath(name).suffix in EXTENSIONS or name in {"readme", "dockerfile"})
    )


def excerpt(entry, blocks, terms, repo, commit):
    resources = [b["resource"] for b in blocks if b.get("type") == "resource"]
    if len(resources) != 1 or not isinstance(resources[0].get("text"), str):
        return None
    expected = f"repo://UTMIST/{repo.name}/sha/{commit}/contents/{entry['path']}"
    if unquote(resources[0].get("uri", "")) != expected:
        return None
    text = resources[0]["text"]
    raw = text.encode()
    if (
        len(raw) != entry["size"]
        or any(c < 32 and c not in (9, 10, 13) for c in raw)
        or re.search(
            r"(?im)^.{0,100}(?:@generated|generated (?:code|file)|do not edit)", text[:1000]
        )
    ):
        return None
    # Git's blob identity covers the complete bytes. A fallback match from the
    # MCP file tool cannot invent a citation to different content.
    identity = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()
    if identity != entry["sha"]:
        return None
    lines = text.removesuffix("\n").split("\n")
    match = max(range(len(lines)), key=lambda i: sum(t in lines[i].lower() for t in terms))
    first, last = match, match + 1
    size = len(lines[match].encode())
    if size > 1400:
        return None
    # Anchor the window at the hit and keep complete, contiguous lines.
    for i in range(match - 1, max(-1, match - 5), -1):
        candidate_size = size + len(lines[i].encode()) + 1
        if candidate_size > 1400:
            break
        first, size = i, candidate_size
    while last < len(lines) and last - first < 16:
        candidate_size = size + len(lines[last].encode()) + 1
        if candidate_size > 1400:
            break
        last, size = last + 1, candidate_size
    path = entry["path"]
    return Excerpt(
        path=path,
        blob=identity,
        first_line=first + 1,
        last_line=last,
        text="\n".join(lines[first:last]),
        url=f"https://github.com/UTMIST/{repo.name}/blob/{commit}/{quote(path)}#L{first + 1}-L{last}",
    )


class GitHubPublicRepositories:
    def __init__(
        self, org_id, app_id, installation_id, signer, *, transport=None, open_mcp=session
    ):
        self.org_id = org_id
        self.app_id = app_id
        self.installation_id = installation_id
        self.signer = signer
        self.transport = transport
        self.open_mcp = open_mcp

    async def request(self, budget, client, method, path, token, *, reserve=0, **kwargs):
        budget.charge(reserve=reserve)
        async with client.stream(
            method,
            path,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            **kwargs,
        ) as response:
            if response.status_code == 404 and "/git/ref/heads/" in path:
                raise RepositoryError("branch_missing")
            if response.status_code in (401, 403, 404, 422):
                raise RepositoryError("access_denied")
            if not response.is_success:
                raise RepositoryError("provider_unavailable")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 128 * 1024:
                    raise RepositoryError("provider_unavailable")
            return json.loads(data)

    async def access(self, budget, client, repo):
        if not self.signer:
            raise RepositoryError("disabled")
        if repo.organization_id != self.org_id:
            raise RepositoryError("access_denied")
        now = int(time.time())
        assertion = jwt.encode(
            self.signer, {"iss": str(self.app_id), "iat": now - 60, "exp": now + 300}
        ).decode()
        grant = await self.request(
            budget,
            client,
            "POST",
            f"/app/installations/{self.installation_id}/access_tokens",
            assertion,
            json={
                "repository_ids": [repo.repository_id],
                "permissions": {"contents": "read", "metadata": "read"},
            },
        )
        token = grant["token"]
        metadata = await self.inspect(budget, client, repo, token)
        return token, metadata

    async def inspect(self, budget, client, repo, token, *, reserve=0):
        data = await self.request(
            budget, client, "GET", "/installation/repositories?per_page=2", token, reserve=reserve
        )
        rows = data["repositories"]
        if data["total_count"] != 1 or len(rows) != 1:
            raise RepositoryError("access_denied")
        row = rows[0]
        if (
            row["id"] != repo.repository_id
            or row["owner"]["id"] != self.org_id
            or row["full_name"].lower() != f"utmist/{repo.name.lower()}"
            or row["private"] is not False
            or row["visibility"] != "public"
        ):
            raise RepositoryError("access_denied")
        return row

    def client(self):
        return httpx.AsyncClient(
            base_url="https://api.github.com",
            timeout=6,
            follow_redirects=False,
            transport=self.transport,
        )

    async def check(self, repo, budget: ProviderBudget):
        async with self.client() as client:
            await self.access(budget, client, repo)

    async def read(self, selection, budget: ProviderBudget):
        repo = selection.repository
        async with self.client() as client:
            token, row = await self.access(budget, client, repo)
            branch = selection.branch or row["default_branch"]
            # Prevent URL dot-segment normalization. Git itself disallows these.
            if any(part in {"", ".", ".."} for part in branch.split("/")):
                raise RepositoryError("branch_missing")
            ref = await self.request(
                budget,
                client,
                "GET",
                f"/repos/UTMIST/{repo.name}/git/ref/heads/{quote(branch, safe='/')}",
                token,
            )
            commit = ref["object"]["sha"]
            if (
                ref["ref"] != f"refs/heads/{branch}"
                or ref["object"]["type"] != "commit"
                or not SHA.fullmatch(commit)
            ):
                raise RepositoryError("branch_missing")
            async with self.open_mcp(token, client=client, repo=repo.name, budget=budget) as call:

                async def checked(name, **args):
                    await self.inspect(budget, client, repo, token, reserve=1)
                    return await call(name, **args)

                try:
                    evidence = await navigate(
                        checked, selection, branch, commit, branch == row["default_branch"]
                    )
                except RepositoryError as error:
                    if error.args != ("frame_too_large",):
                        raise
                    # The unread remainder of the oversized frame makes this
                    # stdio session unusable. Never fall back to another revision.
                    evidence = Evidence(
                        repository=repo,
                        branch=branch,
                        commit=commit,
                        excerpts=[],
                        warnings=[
                            "Provider response exceeded the transport limit. Coverage is incomplete."
                        ],
                    )
                await self.inspect(budget, client, repo, token)
                return evidence


async def navigate(call, selection, branch, commit, default):
    repo = selection.repository
    terms = [t.lower() for t in selection.terms]
    base = {"owner": "UTMIST", "repo": repo.name}
    warnings = set()
    hints = set()
    if default:
        # Quote a single validated lexical term; GitHub operators cannot widen scope.
        try:
            result = await call(
                "search_code",
                query=f'repo:UTMIST/{repo.name} "{terms[0]}"',
                perPage=20,
                page=1,
                fields=["path", "repository"],
            )
            hits = json.loads(result[0]["text"])
            hints = {
                h["path"]
                for h in hits["items"]
                if h["repository"].lower() == f"utmist/{repo.name.lower()}"
            }
            if hits["incomplete_results"] or hits["total_count"] > len(hits["items"]):
                warnings.add("Search results were incomplete.")
        except RepositoryError as err:
            if err.args != ("tool_unavailable",):
                raise
            warnings.add("Code search unavailable. Used the pinned tree.")
    result = await call("get_repository_tree", **base, tree_sha=commit, recursive=True)
    tree = json.loads(result[0]["text"])
    if (
        tree["tree_sha"] != commit
        or tree["owner"].lower() != "utmist"
        or tree["repo"].lower() != repo.name.lower()
    ):
        raise RepositoryError("provider_unavailable")
    if tree["truncated"] or len(tree["tree"]) > 5000:
        warnings.add("Tree coverage is partial. Some paths were not examined.")
    inspected = tree["tree"][:5000]
    max_files = 4
    if tree["truncated"] and len(inspected) < 5000:
        subtrees = [e for e in inspected if e["type"] == "tree" and SHA.fullmatch(e["sha"])]
        if subtrees:
            target = max(subtrees, key=lambda e: sum(t in e["path"].lower() for t in terms))
            # Trade a file call for one pinned subtree call within the navigation limit.
            max_files -= 1
            try:
                reply = await call(
                    "get_repository_tree", **base, tree_sha=target["sha"], recursive=True
                )
                subtree = json.loads(reply[0]["text"])
                if subtree["sha"] != target["sha"] or subtree["tree_sha"] != target["sha"]:
                    raise RepositoryError("provider_unavailable")
                inspected += [
                    dict(e, path=target["path"] + "/" + e["path"])
                    for e in subtree["tree"][: 5000 - len(inspected)]
                ]
            except RepositoryError as err:
                if err.args != ("tool_unavailable",):
                    raise
    entries = {e["path"]: e for e in inspected if eligible(e)}
    if len(entries) != len({e["path"] for e in inspected if e["type"] != "tree"}):
        warnings.add("Excluded unsupported, sensitive, generated or oversized paths.")

    symbol_parts = {part for term in terms for part in term.split("_") if len(part) >= 3} - set(
        terms
    )

    def rank(e):
        path = PurePosixPath(e["path"].lower())
        exact = sum(term in str(path) for term in terms)
        partial = sum(part in str(path) for part in symbol_parts)
        prose = path.suffix in {".md", ".rst", ".txt"} or path.name == "readme"
        return (e["path"] not in hints, -exact, -partial, not default and prose, e["path"])

    excerpts = []
    selected = sorted(entries.values(), key=rank)[:max_files]
    if len(selected) < len(entries):
        warnings.add("File coverage is partial. Only ranked candidate files were read.")
    for entry in selected:
        try:
            blocks = await call("get_file_contents", **base, path=entry["path"], sha=commit)
            item = excerpt(entry, blocks, terms, repo, commit)
        except RepositoryError as err:
            if err.args != ("tool_unavailable",):
                raise
            item = None
        if item is None:
            warnings.add("A selected file could not supply a verified UTF-8 excerpt.")
        elif any(term in item.path.lower() or term in item.text.lower() for term in terms):
            excerpts.append(item)
            if item.first_line > 1 or len(item.text.encode()) + 1 < entry["size"]:
                warnings.add("Long files are represented by selected lines only.")
    if not excerpts:
        warnings.add("No matching lines or paths were found within the read limit.")
    return Evidence(
        repository=repo, branch=branch, commit=commit, excerpts=excerpts, warnings=sorted(warnings)
    )
