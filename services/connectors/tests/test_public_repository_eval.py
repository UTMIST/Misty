"""Offline paired evaluation. Run pytest -qs on this file for the review transcript."""

import asyncio
from urllib.parse import unquote, urlsplit

from contracts.public_repository import Selection
from src.sources.public_repository import navigate
from tests.test_public_repository import FakeMcp, REPO, SHA

# One shared synthetic repository, with independent source, docs and tests.
FILES = {
    "README.md": "Start the development services with compose up. The API listens on 8080.",
    "api/auth.py": """def scope_check(key): return 'read' in key.scopes
def active_check(person): return person.active
def owner_check(doc, person): return person.id == doc.owner
def channel_guard(channel): return channel.teams
def grant_expiry(grant, now): return grant.expires_at > now""",
    "tests/test_auth.py": """assert not scope_check(key(scopes=['write']))
assert not active_check(retired_person)
assert not owner_check(doc, stranger)
assert channel_guard(unmapped) == []
assert not grant_expiry(grant, grant.expires_at)""",
    "bot/mentions.js": """const route = mention_route(message.channel.parentId);
const payload = fetch_docs({channel: route});
const retry = retry_policy({attempts:1});
const answer = render_source(response.citations);
await send_checked(answer, revalidate);""",
    "catalog/routes.py": """def mention_route(parent): return resolve_channel(parent)
def fetch_docs(context): return rank(visible(context))
def retry_policy(): return 'report unavailable'
def render_source(result): return result.citations
def send_checked(): return check_current_grants()""",
    "docs/setup.md": """For db_port, connect your client to localhost.
For seed_data, run the seed task after migration.
For test_mode, select the offline suite.
For api_bind, use the loopback URL.
For local_cache, mount the cache volume.""",
    "compose.yml": """db_port: 5439
seed_data: python -m demo.seed
test_mode: fake_providers
api_bind: 127.0.0.1:8090
local_cache: ./cache:/var/cache/demo""",
    "docs/limits.md": """batch_limit is documented as 10 items.
send_timeout is documented as 15 seconds.
retry_limit is documented as three attempts.
retention_days is documented as thirty days.
file_limit_bytes is documented as 1024 bytes.""",
    "catalog/config.py": """batch_limit = 8
send_timeout = 12
retry_limit = 1
retention_days = 7
file_limit_bytes = 2048""",
}

# The deterministic model supplies a lexical tool argument, then quotes matching
# lines as its answer. Expected facts are independently specified for grading.
CASES = [
    (
        "Which scope does scope_check accept and which near miss is tested?",
        "scope_check",
        "'read' in",
        "scopes=['write']",
    ),
    (
        "How does active_check handle a retired member?",
        "active_check",
        "return person.active",
        "not active_check(retired_person)",
    ),
    (
        "Who passes owner_check and which caller fails its test?",
        "owner_check",
        "person.id == doc.owner",
        "owner_check(doc, stranger)",
    ),
    (
        "Where do channel_guard teams come from and what happens without a mapping?",
        "channel_guard",
        "return channel.teams",
        "unmapped) == []",
    ),
    (
        "Does grant_expiry include its deadline and is the boundary covered?",
        "grant_expiry",
        "expires_at > now",
        "not grant_expiry(grant, grant.expires_at)",
    ),
    (
        "How does mention_route carry a Discord thread into catalog lookup?",
        "mention_route",
        "message.channel.parentId",
        "resolve_channel(parent)",
    ),
    (
        "What does fetch_docs send and when is visibility applied?",
        "fetch_docs",
        "channel: route",
        "rank(visible(context))",
    ),
    (
        "Which retry_policy does Discord request and what does the catalog report?",
        "retry_policy",
        "attempts:1",
        "report unavailable",
    ),
    (
        "How does render_source carry citations into the bot answer?",
        "render_source",
        "response.citations",
        "return result.citations",
    ),
    (
        "What does send_checked require at delivery and how is that checked?",
        "send_checked",
        "answer, revalidate",
        "check_current_grants()",
    ),
    ("Which host and db_port do local clients use?", "db_port", "localhost", "5439"),
    (
        "When do I run seed_data and what command runs it?",
        "seed_data",
        "after migration",
        "python -m demo.seed",
    ),
    (
        "How do I select test_mode and which providers does it use?",
        "test_mode",
        "offline suite",
        "fake_providers",
    ),
    (
        "Which api_bind address should I open and how is it configured?",
        "api_bind",
        "loopback URL",
        "127.0.0.1:8090",
    ),
    (
        "What do the local_cache setup step and volume mapping specify?",
        "local_cache",
        "mount the cache volume",
        "./cache:/var/cache/demo",
    ),
    (
        "Does the implemented batch_limit match the documented limit?",
        "batch_limit",
        "10 items",
        "= 8",
    ),
    (
        "Compare send_timeout in the guide and running configuration.",
        "send_timeout",
        "15 seconds",
        "= 12",
    ),
    (
        "How many attempts does retry_limit actually allow compared with the guide?",
        "retry_limit",
        "three attempts",
        "= 1",
    ),
    (
        "How long is retention_days in the guide and implementation?",
        "retention_days",
        "thirty days",
        "= 7",
    ),
    (
        "Does file_limit_bytes use the size documented in the manual?",
        "file_limit_bytes",
        "1024 bytes",
        "= 2048",
    ),
]


def test_cross_file_questions_against_readme():
    useful = baseline = 0
    for question, term, *facts in CASES:
        evidence = asyncio.run(
            navigate(FakeMcp(FILES), Selection(repository=REPO, terms=[term]), "main", SHA, True)
        )
        lines = []
        for e in evidence.excerpts:
            link = urlsplit(e.url)
            assert link.hostname == "github.com"
            assert unquote(link.path) == f"/UTMIST/demo/blob/{SHA}/{e.path}"
            assert link.fragment == f"L{e.first_line}-L{e.last_line}"
            assert e.text == "\n".join(FILES[e.path].splitlines()[e.first_line - 1 : e.last_line])
            lines.extend(line for line in e.text.splitlines() if term in line)
        answer = "\n".join(lines)
        useful += all(f in answer for f in facts)
        baseline += all(f in FILES["README.md"] for f in facts)
        assert any("partial" in w for w in evidence.warnings)
        print(question, answer, sep="\n")
    print(
        f"Supported extractive answers: MCP {useful}/{len(CASES)}, README {baseline}/{len(CASES)}"
    )
    assert useful >= 0.8 * len(CASES) and baseline < useful
