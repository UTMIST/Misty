# connectors — deployment

Service-specific deploy notes. The full platform runbook — creating Railway services, wiring variables, promoting staging → production — is [`docs/RAILWAY-DEPLOYMENT.md`](../../../docs/RAILWAY-DEPLOYMENT.md). This page covers only what's different about connectors.

## Shape

| | |
|---|---|
| **Database** | None. No Alembic, no `preDeployCommand`. |
| **Builder** | Dockerfile, build context = **repo root** (needs the uv workspace + `packages/auth`) |
| **Install** | `uv sync --frozen --no-dev --package connectors` |
| **Healthcheck** | `/health` |
| **Port** | Binds Railway's injected `${PORT}`; 8005 locally |
| **Exposure** | Private. Reached as `connectors.railway.internal:${PORT}`. |
| **State** | No local database or session state. The optional writer persists changes in Google; interrupted calls need reconciliation. |

There is no local schema to migrate. Before restarting a writer-enabled deploy,
account for in-flight creates, sharing changes, and deletions: Google may commit a
write even when the caller receives no success. Never blindly retry an ambiguous
create; documentation-system owns recovery through the
[meeting persistence runbook](../../documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence).

## Variables

| Var | Staging / production | Notes |
|---|---|---|
| `CONNECTORS_ENV` | `staging` / `production` | Anything but `local` turns on the boot check |
| `API_KEY` | a real random string | **Must** differ from `dev-api-key-change-me` or the app refuses to boot |
| `CONSUMER_KEYS` | JSON array | See below. Malformed → boot failure. |
| `GOOGLE_CREDENTIALS_JSON` | base64 of the service-account JSON | May be empty — see [Deploying before Google exists](#deploying-before-google-exists) |
| `MAX_CONTENT_CHARS` | leave at default | Keep **above** documentation-system's (1,000,000) |
| `GITHUB_TOKEN` | fine-grained read-only PAT, or empty | Optional. Empty fetches public repositories only; never blocks boot |
| `MAX_FILE_BYTES` | leave at default (`26214400`) | Pre-download limit for uploaded PDF, `.docx`, and `text/*` files; oversized files return 422 before media download |
| `REQUEST_TIMEOUT_S` | leave at default (30) | Per-request timeout to Google |

### What the boot check does and does not cover

`verify_production_secrets()` runs in `create_app()` outside `local` and refuses to start unless `API_KEY` is overridden. `CONSUMER_KEYS` is separately validated eagerly — `get_key_store()` is called in `create_app()`, so a malformed array kills the container at startup rather than on the first `/fetch`.

`GOOGLE_CREDENTIALS_JSON` and `GITHUB_TOKEN` are **deliberately excluded** from that check. See below.

## Consumer keys

connectors has no `api_keys` table. Keys live in the `CONSUMER_KEYS` env var, and the CLI only *prints* — it cannot write to any store. Run from the repository root:

```bash
uv --directory services/connectors --project . run python -m src.mint_key \
  --name documentation-system --scopes fetch
```

- **stdout** — the plaintext key, shown **once**. Set it as documentation-system's `CONNECTORS_API_KEY`.
- **stderr** — the JSON object. Append it to connectors' `CONSUMER_KEYS` array.

Then redeploy connectors. **Revoking is the same operation in reverse**: drop the entry from `CONSUMER_KEYS` and redeploy. There is no API-key revoke command, because API keys are config-seeded.

Verify the token starts with `connectors_`.
The directory-pinned module form is required for shared `src` imports;
`--project` alone is insufficient. See [Python service CLIs](../../../docs/DEVELOPMENT.md#python-service-clis).

## Deploy order

connectors is a **soft** dependency of documentation-system. Deploying it first is recommended but not required:

- documentation-system boots fine with `CONNECTORS_API_KEY` unset and `CONNECTORS_BASE_URL` unset.
- Google-source fetches then degrade to a warning on the ingested doc; the catalog itself works normally.

So the safe order is connectors → documentation-system, but getting it backwards costs you snapshot content on Google docs ingested in the gap, not a broken deploy.

## Deploying before Google exists

`GOOGLE_CREDENTIALS_JSON` empty is a supported production state. The service boots, `/health` is green, auth works, and `/fetch` returns **503** for Google sources.

This is intentional so connectors can be stood up and wired to its consumer before anyone has created the Google Cloud project. Turning Google on later is: create the project, enable the APIs, share the folders, set the variable, redeploy. No code change.

**Consequence for monitoring:** a green `/health` does not mean fetches work. If you want to know that Google access is live, exercise `/fetch` against a known-shared file — the healthcheck cannot tell you.

## Google service-account setup

The full runbook is in the [README](../README.md#google-service-account-setup-runbook). Summarized:

1. Create or reuse a Google Cloud project.
2. Enable **Drive, Docs, Slides, Sheets, and Forms** APIs on it.
3. Create a service account, then create and download a JSON key.
4. Share every Drive folder/file connectors must read with the service account's `…@….iam.gserviceaccount.com` address, with sufficient access to inspect the complete ACL (the verified setup uses **Editor**). Nothing is readable until explicitly shared — there is no folder allowlist in the service because Drive's sharing *is* the access control.
5. `base64 -i service-account.json | tr -d '\n'` → set as `GOOGLE_CREDENTIALS_JSON`.

If you add an extractor that needs a new Google API, both the API and its OAuth scope must be enabled/granted on that project — code alone won't do it. See [CONTRIBUTING.md](CONTRIBUTING.md#walkthrough-add-an-extractor-for-a-new-mime-type).

## Rollback

Use the platform's [revert-PR procedure](../../../docs/RAILWAY-DEPLOYMENT.md#redeploy-and-rollback).
There is no local schema to reverse. A code rollback does not undo Google writes
or resolve interrupted operations.
Preserve catalog reconciliation and pending cleanup, and never blindly retry an
ambiguous create; follow the
[meeting persistence runbook](../../documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence).

## Troubleshooting

- **All fetches 503.** `GOOGLE_CREDENTIALS_JSON` is empty or not valid base64 of a service-account JSON. `SourceNotConfigured` covers both; check the variable decodes to JSON with a `private_key` field.
- **Google fetch returns 403.** Google HTTP 403 is normalized without inspecting its reason; file sharing is one possible cause. Check credential identity, OAuth scopes, required API enablement, and access to read the file's complete ACL. A caller lacking `fetch` also receives 403 before Google is contacted.
- **Fetch returns 502.** An upstream or response-validation failure occurred. The audit log records the connector status, not Google's status or reason. Check required API enablement and source configuration; disabled APIs have no special classification here, so the result depends on Google's HTTP status. Never log credentials or document content to diagnose it; see the [read error mapping](API.md#errors).
- **Container dies at boot with a `CONSUMER_KEYS` error.** It must be a JSON **array** (`[{...}]`), not a bare object or a comma-separated string. This is by design — fail at boot, not per request.
- **Container dies at boot complaining about `API_KEY`.** `CONNECTORS_ENV` is non-`local` and `API_KEY` is still the dev default.
- **`no discovery API version mapped for '<name>'`.** An extractor declared a service with no `_API_VERSIONS` entry. Code bug, not config — see CONTRIBUTING step 3.

## Discovery consumer

Automatic sharing discovery needs a separate consumer key with scope `discover`;
`fetch` does not permit enumeration. Mint and install it using the consumer-key steps
above, setting the plaintext only on the dedicated discovery runner. No new Google
OAuth scope is introduced; Drive enumeration uses the existing `drive.readonly`.
The catalog API keeps its own `fetch` key. See the
[discovery runbook](../../documentation-system/docs/DISCOVERY.md#enable-inspect-and-disable)
for deployment order, identity, supported topology and acceptance requirements.

## Meeting writer setup

Use the infrastructure **Workspace user**, with its own OAuth refresh token
and `drive.file` grant. Set `GOOGLE_OAUTH_CLIENT_ID`,
`GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REFRESH_TOKEN`,
`GOOGLE_MEETING_ROOT_FOLDER_ID`, and JSON `GOOGLE_MEETING_ADMIN_EMAILS`.
Credentials are `SecretStr`; never paste them into logs or issue comments.
An entirely disabled writer leaves the read service available; writer requests
fail with `writer_not_configured`. Partial writer configuration fails boot
outside local, naming the missing fields.

Create the root with this OAuth app, or explicitly grant that folder to this
app through Drive Picker: user ownership alone does not grant a `drive.file`
app access to an arbitrary pre-existing folder. Keep the root and its ancestors
admin-only. Include the actual owning user and every inherited admin user/group
in the explicit allowlist. In a Shared Drive, use an admin-only drive and a
writer identity with Manager access for permanent deletion. A shared My Drive
folder is not a Shared Drive.

Mint a documentation-system consumer with `meeting-write,meeting-fetch` in
addition to its existing `fetch` capability; retain `discover` for the separate
read identity if already used. No writer scope is given to the Discord bot.
See the [platform rollout](../../../docs/RAILWAY-DEPLOYMENT.md#meeting-record-persistence).
Google's [upload/conversion guide](https://developers.google.com/workspace/drive/api/guides/manage-uploads)
and [permission inheritance guide](https://developers.google.com/workspace/drive/api/guides/manage-sharing)
explain the two boundaries enforced here.

## Verified GitHub accounts (#406)

See [the identity/OAuth contract and operations guide](GITHUB-LINKING.md).

## Managed GitHub team mappings (#405)

See [the HTTP contract, adoption policy and recovery guide](../../team-tracking/docs/GITHUB-TEAMS.md).

## Public repository reader

Connectors hosts the official GitHub MCP server v1.10.1 as a disposable stdio
child in its own container. The Dockerfile pins the multi-platform image digest.
The child receives a per-session loopback credential and exposes
`search_code`, `get_repository_tree`, and `get_file_contents` in read-only
mode. The loopback listener uses the GitHub App installation token when it
forwards authorized requests to GitHub, charging each request against the
answer budget before dispatch and rejecting redirects.
The Python client negotiates MCP 2025-06-18, checks the server version,
and discards child diagnostics. Review all three wire formats and rerun
`tests/test_public_repository.py` with `GITHUB_MCP_TEST_BINARY` pointing at the
matching official binary before changing the pin. That test runs all three
operations against a loopback fake using a synthetic installation token.
[Upstream implementation](https://github.com/github/github-mcp-server/tree/fcdd664099f957c4a7dc183d9381cef191e8c8a9/pkg/github)

Register a dedicated UTMIST GitHub App available only on this account. Give it
Contents read and Metadata read, disable webhooks, and install on selected
repositories. Configure the four `GITHUB_READ_*` values in the connector secret
store. The private key is the multiline PEM. Keep this App separate from OAuth,
the single-file fetch PAT, and the GitHub team-management credential. Each
token request explicitly restricts repository IDs and permissions. The
installation-repositories endpoint must return exactly the intended public repo
under the configured organization ID and UTMIST login.
[Installation access](https://docs.github.com/en/rest/apps/installations#list-repositories-accessible-to-the-app-installation)

To rotate, generate a second private key on the same App, replace the PEM,
redeploy connectors, run the authenticated check against an enrolled pilot
repository, then delete the old key in GitHub. On suspected compromise, suspend
the installation first. To disable the provider remove all four read settings
together and redeploy. See the [catalog rollout](../../documentation-system/docs/DEPLOYMENT.md#public-repository-qa).

## Gmail forwarding mailbox setup

Use a dedicated Google Workspace mailbox per environment (`misty@utmist.ca` in
production and `misty-staging@utmist.ca` in staging — never share one mailbox
or `+` subaddressing across environments), with its own OAuth refresh token
granted `https://www.googleapis.com/auth/gmail.readonly` and
`https://www.googleapis.com/auth/gmail.send`. Enable the **Gmail API** on the
Google Cloud project and set `GOOGLE_GMAIL_ADDRESS`,
`GOOGLE_GMAIL_OAUTH_CLIENT_ID`, `GOOGLE_GMAIL_OAUTH_CLIENT_SECRET`, and
`GOOGLE_GMAIL_OAUTH_REFRESH_TOKEN` (all three OAuth values are `SecretStr`).
Leaving all four empty is a supported running state (`/google/gmail/*` returns
`503 gmail_not_configured`); partial configuration fails `verify_production_secrets()`
at boot outside `local`. Every Gmail operation verifies
`users.getProfile(userId="me")` matches `GOOGLE_GMAIL_ADDRESS` before reading or
sending (`503 gmail_mailbox_mismatch` if the OAuth credentials belong to a
different mailbox).

Before live acceptance, verify in Google Workspace Admin (*Apps → Google
Workspace → Gmail → Authenticate email*) that custom-domain DKIM (`d=utmist.ca`)
and a `_dmarc.utmist.ca` TXT record are active so internal `@utmist.ca` forwards
do not fall back to unaligned `*.gappssmtp.com` signing keys. Grant
`email-read,email-send` to `documentation-system`'s connectors consumer key in
`CONSUMER_KEYS` when enabling forwarded-email polling; see also the platform
[Railway environment table](../../../docs/RAILWAY-DEPLOYMENT.md#3-environment-variables).
