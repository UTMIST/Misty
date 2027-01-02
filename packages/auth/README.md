# platform-auth

Shared API-key auth, audit and explicit telemetry for UTMIST platform services.
Each service wires in `build_auth(...)` with its own key store and configuration.
The package depends on FastAPI, Starlette and Argon2 for auth, plus the
OpenTelemetry SDK, OTLP HTTP exporters and psutil for telemetry. It never
imports service code.

The shared audit middleware can resolve the caller after authentication, so it
owns HTTP trace admission. The telemetry module owns private providers for each
service process. This keeps sampling, export, receipt accounting and shutdown
consistent across the Python services. Providers start lazily and do not
register third-party SDKs or capture application loggers. Services instrument
specific operations with `span` and pass context only to authenticated internal
clients. See [tracing and receipt loss](../../docs/OBSERVABILITY-DESIGN.md#distributed-traces-and-workflow-receipts).

The private receipt logger preserves complete identifiers and route templates
so Lighthouse can validate and correlate each receipt. The receipt contract
bounds these values, so `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT` and
`OTEL_LOGRECORD_ATTRIBUTE_VALUE_LENGTH_LIMIT` do not truncate them. SDK
attribute count limits still apply. Other loggers and spans keep their own limits.

The SDK samples resident memory (`process.memory.usage`) during metric
collection. If the process cannot read its memory usage, it skips that sample
and tries again on the next collection. Spans, logs and other metrics continue.

## Exports (`platform_auth/__init__.py`)

| Name | From | What it is |
|------|------|------------|
| `span`, `trace_headers`, `internal_request`, `flush`, `flush_on_exit` | `telemetry.py` | Opt-in bounded operational spans and W3C context for authenticated internal dependencies. External SDKs receive no headers. |
| `build_auth` | `factory.py` | Builds a service's `require_api_key` / `require_scope` / `get_actor` / `get_on_behalf_actor` FastAPI dependencies from its key store + config. |
| `AuthDeps` | `factory.py` | Dataclass bundling the four dependencies `build_auth` returns. |
| `AuditLogMiddleware` | `audit.py` | One structured JSON audit line per request to stdout, keyed off `request.state.auth_key`. |
| `generate_key` | `hashing.py` | Generates a new `<envelope><prefix>_<secret>` API key; returns `(plaintext, prefix, key_hash)`. |
| `verify_key` | `hashing.py` | Constant-time verify of a candidate plaintext against an argon2 hash. |
| `parse_prefix` | `hashing.py` | Extracts the prefix segment from a candidate key for a given envelope, or `None`. |
| `PREFIX_LENGTH` | `hashing.py` | Length in chars of the public prefix segment. |
| `ApiKeyRow` | `models.py` | Protocol for the subset of a stored key row the auth path reads. |
| `ApiKeyStore` | `models.py` | Protocol a service's key store must satisfy (`get_api_key_hash`, `get_api_key_by_prefix`, `touch_api_key_last_used`). A DB-backed `StorageAdapter` satisfies this structurally; so does `InMemoryKeyStore` below. |
| `AuthedKey` | `models.py` | Resolved caller identity: `name` (the audit actor), `scopes`, `is_bootstrap`. |
| `ADMIN_SCOPE` | `models.py` | The wildcard scope (`"admin"`) that satisfies any `require_scope` check. |
| `DEV_SPOOF_SCOPE` | `models.py` | The `"dev:spoof"` scope; its [production guard](#development-scope-guard) is opt-in and uses the service's `is_prod` predicate. |
| `ConsumerKeyRow` | `memory_store.py` | Frozen dataclass row shape backing `InMemoryKeyStore` — `id`, `name`, `scopes`, `active`, `revoked_at`. |
| `InMemoryKeyStore` | `memory_store.py` | DB-free `ApiKeyStore` implementation. Used by services with no `api_keys` table (`llm`, `meeting`, `connectors`, `verification`) — keys are seeded from config at boot rather than persisted. |
| `key_store_from_config` | `memory_store.py` | Parses a `CONSUMER_KEYS` JSON array (`[{"name","prefix","key_hash","scopes"}]`) into a populated `InMemoryKeyStore`. Raises `RuntimeError` on a malformed value so a bad env var fails a service's boot, not its first request. |

`internal_request` disables redirects on every authenticated send, including when
telemetry is off. Its injected HTTPX-compatible method must accept the
`follow_redirects` keyword. If a request task is cancelled before it has a
response, the audit log records status 499 and its HTTP span ends as
`cancelled`. The cancellation continues to the caller.

## Credential config convention

**Every credential field in a service's `Settings` is `pydantic.SecretStr`, never `str`.** This is not a style preference — a plain `str` credential prints in full from anything that stringifies the settings object: a failing test's assertion diff, a debug `print`, an exception repr, a log line. That is not hypothetical; a routine assertion in `services/connectors` once dumped a real Google service-account private key into a terminal and a session transcript, and the key had to be rotated. `SecretStr` renders as `**********` everywhere, so no future test or traceback can print it regardless of who writes it.

```python
from pydantic import SecretStr

class Settings(BaseSettings):
    api_key: SecretStr = SecretStr(DEFAULT_DEV_API_KEY)
```

Keep the `SecretStr` boundary at the *edge*. `platform_auth` takes plain `str` on purpose — unwrap at the call site so nothing behind the boundary has to care:

```python
deps = build_auth(..., get_env_key=lambda: get_settings().api_key.get_secret_value())
store = key_store_from_config(get_settings().consumer_keys.get_secret_value())
```

Forgetting to unwrap usually fails *loudly* — `AttributeError: 'SecretStr' object has no attribute 'encode'` or `'strip'`. There is one exception, and it is the dangerous one:

- **Equality never matches.** `SecretStr("x") == "x"` is `False`. So `settings.api_key == DEFAULT_DEV_API_KEY` in `verify_production_secrets` silently stops firing, and the service happily boots to production on the committed dev secret. Nothing raises, and a test that only asserts the *happy* path will not notice.

A related claim is worth writing down because it is easy to assume and is **false**: `SecretStr` does not define `__bool__`, but it *does* define `__len__`, which Python falls back on. So `bool(SecretStr(""))` is `False` and `if not settings.resend_api_key:` keeps working. Unwrap those anyway — `__len__` is an implementation detail, not a documented guarantee — but do not "fix" them believing they were broken.

Each service's `tests/test_config.py` therefore carries a regression test asserting the value stays out of `repr()`/`str()` *and* that the production guards still raise — the first pins the type, the second pins the unwrap that the equality trap would otherwise eat.

At the two call sites inside this package, `secret_guard.reject_secret_wrapper` turns a missed unwrap into a `TypeError` naming the parameter and the fix, instead of an `AttributeError` that reads like a bug in this library rather than in the service's wiring. It is duck-typed on `get_secret_value` so this package keeps its fastapi/starlette/argon2-only dependency set.

New service? Write the credentials as `SecretStr` from the start, and give the test suite an autouse fixture neutralizing `env_file` (`services/connectors/tests/conftest.py` is the model) so no test ever reads a developer's real `.env`.

## Key-store wiring

- **DB-backed** (`team-tracking`, `documentation-system`, `gateway`): the service's own `StorageAdapter` satisfies `ApiKeyStore` structurally. Gateway accepts only issued `gw_` keys and disables bootstrap authentication with `get_env_key=lambda: None`.
- **Config-backed** (`llm`, `meeting`, `connectors`, `verification`): `key_store_from_config(settings.consumer_keys.get_secret_value())` builds an `InMemoryKeyStore` at boot from `CONSUMER_KEYS`. There is no revoke call — revocation is dropping the entry from `CONSUMER_KEYS` and redeploying.

## Development scope guard

`_enforce_dev_scope_environment` rejects a key containing literal `dev:spoof`
only when `enable_dev_spoof=True` and the injected `is_prod()` returns true.
It is not a library-wide dev/local allowlist. Team-tracking enables the guard
with `TT_ENV == "production"`, so that check does not reject staging; other
current shims leave it disabled. Keep spoof credentials out of production and
check the service's policy when wiring the guard; see
[team-tracking environment tiers](../../services/team-tracking/README.md#environment-tiers-tt_env).

## Testing

```bash
cd packages/auth
uv run pytest
```
