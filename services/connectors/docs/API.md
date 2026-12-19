# connectors — API reference

Base URL (local): `http://localhost:8005` · Swagger UI: `/docs` · Schema: `/openapi.json`

Business endpoints require `X-API-Key`. `/health` and the API documentation/schema routes (`/docs`, `/redoc`, `/openapi.json`) are unauthenticated within the service's network exposure.

| Method | Path | Scope | Description |
|---|---|---|---|
| POST | `/discover/google` | `discover` | List one metadata page of direct shares or folder children |
| POST | `/fetch` | `fetch` | Fetch a document's text content from a source |
| POST / PUT / GET / DELETE | `/google/docs` route group | `meeting-write` / `meeting-fetch` | Meeting-Doc operations; see [per-route scopes](#meeting-writer-googledocs) |
| POST | `/google/gmail` route group | `email-read` / `email-send` | Forwarded-email inbox inspection and threaded receipts; see [Gmail forwarding mailbox](#gmail-forwarding-mailbox-googlegmail) |
| GET | `/health` | — | Liveness probe |

## Authentication

Every business request carries the key in the `X-API-Key` header:

```
X-API-Key: connectors_<prefix>_<secret>
```

A key is either the bootstrap env key (`API_KEY`, carries the `admin` wildcard) or a per-consumer key seeded from `CONSUMER_KEYS`. The `admin` scope satisfies any scope check, so the bootstrap key works on `/fetch` too.

There is **no `X-Actor` header** and no `X-On-Behalf-Of`. This is a service-to-service API; the audit actor is always the authenticated key's own name (attested actor). connectors never learns which end user a fetch is for — see [ARCHITECTURE.md](ARCHITECTURE.md#what-it-deliberately-is-not).

| Failure | Status |
|---|---|
| Missing or unparseable `X-API-Key` | 401 |
| Valid key lacking the endpoint's required scope | 403 |

---

## `POST /fetch`

Resolve a document URL to plain text.

**Request** (`FetchRequest`, `contracts/fetch.py`):

> Unlike team-tracking, documentation-system, and verification, the `/fetch` input does **not** set `extra="forbid"` on its input model. An unknown field is silently ignored, not rejected with a 422. Don't rely on a typo'd field name surfacing as an error.

| Field | Type | Required | Notes |
|---|---|---|---|
| `url` | string | yes | Non-empty. The document URL. |
| `source_id` | string | yes | Non-empty. Which source to use. |

`source_id` is **supplied by the caller, not derived here.** documentation-system already resolves a URL's source kind during ingest, so re-deriving it would be duplicated logic that could disagree. Registered ids today: `gdocs`, `gsheets`, `gslides`, `gdrive` — all four map to the same Google source instance — and `github`.

`gdrive` is the catch-all for anything that isn't a native Google editor file: uploaded PDFs, `.docx`, and `text/*` uploads. In practice any of the four ids will fetch any Google file, since the extractor is chosen by the file's actual MIME type rather than by `source_id`; the id only selects *which source implementation* handles the URL.

`github` takes a repository URL (`github.com/{owner}/{repo}`, optionally `/tree/{ref}`) and returns its README, titled `owner/repo`, or a `/blob/{ref}/{path}` URL and returns that text file. The ref may contain `/` (`feature/docs`); it is matched against the repository's branches and tags (longest match wins), or taken as a commit SHA once GitHub confirms that commit exists; an unknown ref or an empty repository is 404. A renamed repository's redirect is followed. A repository without a README omits `content` and returns a warning. `permissions` is omitted for GitHub.

**Response** (`FetchResponse`) — `200`:

| Field | Type | Notes |
|---|---|---|
| `title` | string \| omitted | Source title; omitted when unavailable |
| `content` | string \| omitted | Extracted text, truncated at `MAX_CONTENT_CHARS` (default 1,200,000); omitted when unavailable |
| `warnings` | string[] | Non-fatal information loss. Empty on a clean fetch. |
| `permissions` | object[] \| omitted | Complete effective Google Drive ACL. Omitted only for sources without an ACL contract. |

`/fetch` omits fields whose internal value is `None`, including optional permission
fields; it does not serialize those values as JSON `null`. Successful Google
fetches always include `permissions`, which may be an empty list.

Each permission carries `permission_id`, `principal_type` (`user`, `group`, `domain`, or
`anyone`), `principal` (email/domain when applicable), `role`, `inherited`, `inherited_from` (folder or
shared-drive ids), `expiration_time`, and `allow_file_discovery`. The ACL is fetched before content extraction;
if it cannot be read completely the request fails and no content is exported/downloaded.

**Example:**

```bash
curl -sS http://localhost:8005/fetch \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"source_id": "gdocs", "url": "https://docs.google.com/document/d/<file-id>/edit"}'
```

```json
{
  "title": "2026 Sponsorship Plan",
  "content": "# 2026 Sponsorship Plan\n\n## Goals\n...",
  "warnings": [],
  "permissions": [
    {
      "permission_id": "example-permission-id",
      "principal_type": "group",
      "principal": "sponsorship@example.org",
      "role": "reader",
      "inherited": false,
      "inherited_from": []
    }
  ]
}
```

### What comes back per file type

The extractor is chosen by the file's MIME type, from `EXTRACTORS` in `src/sources/google.py`:

| MIME type | Extractor | Output shape |
|---|---|---|
| `application/vnd.google-apps.document` | Docs (native API) | Markdown: headings, list bullets, tables |
| `application/vnd.google-apps.presentation` | Slides (native API) | Markdown, one section per slide |
| `application/vnd.google-apps.spreadsheet` | Sheets (native API) | Markdown table per tab |
| `application/pdf` | PDF (`pypdf`, parsed locally) | One `## Page N` section per page |
| `.docx` (`…wordprocessingml.document`) | Docx (`python-docx`, parsed locally) | Markdown mirroring the Docs extractor |
| `application/vnd.google-apps.form` | Forms (native API) | Markdown: title, description, section headings, questions + options |
| `text/*` (uploaded) | Drive media download fallback | Raw text |
| anything else | — | `422` |

Legacy `.doc` (`application/msword`) is a different format from `.docx` and is **not** supported — `python-docx` cannot read it.

**Google Forms responses are never fetched.** Only the form's structure is read. Responses duplicate the linked responses spreadsheet and are applicant personal data.

### Recognized URL shapes

`parse_file_id` (`src/sources/google.py`) matches these; anything else yields `404`:

```
docs.google.com/document/d/<id>
docs.google.com/spreadsheets/d/<id>
docs.google.com/presentation/d/<id>
docs.google.com/forms/d/<id>          (but NOT /forms/d/e/<published-id>)
drive.google.com/file/d/<id>
drive.google.com/open?id=<id>
```

Editor URLs also accept the account selector before `d/`, for example
`docs.google.com/document/u/0/d/<id>/edit` and `docs.google.com/forms/u/12/d/<id>/edit`.
The `/forms/d/e/<id>/viewform` published link carries a *published id*, not a Drive file id, and the Forms API cannot resolve it. The pattern excludes that shape, including account-indexed variants, so it returns a clean `404` instead of a confusing error from Google.

### Warnings

`warnings` is populated when extraction succeeded but lost information:

| Condition | Warning |
|---|---|
| A spreadsheet tab exceeds `MAX_ROWS_PER_TAB` (2000) | Names the tab and its real row count; the tab is truncated to 2000 rows |
| Sheets' `batchGet` returns fewer ranges than tabs | `batchGet returned N valueRanges for M tabs; some tabs may be missing from the output` |
| A PDF yields no text on any page | Notes that no text layer was found (the signature of a scanned document — there is no OCR) |

Every tab of a spreadsheet is read — there is no first-tab-only limitation. Docs and Slides have no size cap.

The `MAX_FILE_BYTES` guard checks metadata before downloading uploaded PDFs,
`.docx` files, `text/*` files, and GitHub files, then caps the streamed body before
parsing. Missing or stale Drive `size` metadata cannot bypass that cap. GitHub
requires a size from its raw-file `HEAD` request. Native Google editor API
responses and exports are exempt. Partial or unexpectedly encoded Drive media
responses fail as upstream errors rather than returning incomplete text.

### Errors

| Condition | Status | Detail |
|---|---|---|
| `source_id` not registered | 422 | `unsupported source: <id>` |
| File's MIME type has no text form | 422 | `no text form for mime type: <mime>` |
| PDF is encrypted | 422 | `pdf is encrypted and cannot be read` |
| PDF could not be parsed | 422 | `pdf could not be parsed: <ExceptionType>` |
| Uploaded PDF, `.docx`, `text/*`, or GitHub file exceeds `MAX_FILE_BYTES` | 422 | File-size limit detail; rejected before download when known, otherwise during streaming before parsing |
| Malformed request body | 422 | Pydantic validation error |
| Source not configured (`GOOGLE_CREDENTIALS_JSON` empty or malformed) | 503 | `source not configured` |
| Service account denied access to the file | 403 | `source denied access to this file` |
| Valid key without the `fetch` scope | 403 | — |
| No file found for the URL | 404 | `file not found for this url` |
| Upstream Drive/Docs API failure | 502 | `source upstream error` |
| Missing/invalid `X-API-Key` | 401 | — |

For Google reads, upstream HTTP 403 maps to `SourceForbidden` without inspecting
Google's reason; file sharing is only one possible cause. Check credential
identity, OAuth scopes, API enablement, and permission to read the complete ACL.
Upstream 404 maps to `SourceNotFound`; other Google HTTP failures map to
`SourceUnavailable` (502). A 503 means local source configuration is unavailable,
such as missing or malformed credentials. Scope failures can also return 403
before Google is called.

---

## `GET /health`

Unauthenticated liveness probe. Railway's healthcheck path.

```bash
curl -sS http://localhost:8005/health
```

```json
{"status": "ok"}
```

Answers `200` even when `GOOGLE_CREDENTIALS_JSON` is unset — no credential is a supported running state, and `/fetch` returns 503 in that case. A green healthcheck therefore does **not** imply Google fetches work.

---

## Audit log

Every request emits one JSON line with the resolved actor, endpoint, status, and duration. `/fetch` additionally records `source_id`, and on success the number of `warnings` returned (`request.state.audit_extra`). The status is the connector's response status, not the upstream Google status or reason. The document's URL and content are never logged.

## `POST /discover/google`

Requires a dedicated `discover` scope (`fetch` alone cannot enumerate). Returns
metadata only, using the same configured service-account identity as `/fetch`.
The strict request rejects extra fields:

```json
{"folder_id": null, "page_token": null, "page_size": 100}
```

With no folder, list directly shared, non-trashed items in Drive's user corpus.
With a folder id, list its immediate non-trashed children. Folder/file ids contain
letters, digits, `_` and `-`, at most 200 characters. Page size is 1–100; page tokens
are opaque, nonempty strings up to 4096 characters. Each call makes one listing
request; callers traverse folders and continue using the returned token.

```json
{
  "items": [{"file_id": "example", "kind": "file", "source_id": "gdocs"}],
  "next_page_token": null,
  "incomplete": false
}
```

`kind` is `file`, `folder`, `unsupported`, `shortcut`, or `shared_drive`. Only supported
files have a source id (`gdocs`, `gsheets`, `gslides`, `gdrive`), selected from the
extractor registry. Names, text, principals and permissions are not returned.
Shared Drive items and shortcuts are reported for exclusion, not followed. An empty
page can still have a next token. `incomplete=true` is a partial result, never proof
that absent items were deleted or access revoked. Invalid/repeated cursors and
malformed Google results fail safely. Authentication/scope errors are 401/403;
source denied listing is 403, missing source folder 404, missing configuration 503,
and upstream/invalid listing 502. Bodies and audit extras contain no raw Google data.

See the [discovery runbook](../../documentation-system/docs/DISCOVERY.md) for
supported topology, cadence, resumption, exclusions and staging acceptance.
`/fetch` still reads a complete ACL before extraction; its ACL pagination is capped
at 20 pages of 100 entries and fails if completeness cannot be established.

## Meeting writer (`/google/docs`)

All inputs forbid extra fields. The caller cannot choose a folder or an actor;
configuration selects the root and the authenticated key attests the actor.

| Method/path | Scope | Request / result |
|---|---|---|
| `POST /google/docs` | `meeting-write` | `{meeting_id: UUID, attempt_id: UUID, voice_channel_id, title, html}` → `{document_id, url}` |
| `POST /google/docs/search` | `meeting-write` | `{meeting_id}` → tagged IDs, attempt IDs, creation times, trashed flags; all pages, including trash and moved files |
| `PUT /google/docs/{id}/sharing` | `meeting-write` | `{commenters: [group emails]}` → complete read-back ACL |
| `POST /google/docs/{id}/fetch` | `meeting-fetch` | Owner-read title, text and full ACL in the existing fetch response shape |
| `GET /google/docs/{id}/status` | `meeting-fetch` | `{status: exists \| trashed \| inaccessible}` |
| `DELETE /google/docs/{id}` | `meeting-write` | Attempt direct-share revocation, permanently delete; `{status: deleted}` |

Creation converts an in-memory HTML upload to a native Google Doc in one Drive
request. It does not subsequently write the body. Both the root and voice-channel
subfolder ACLs must contain only configured admin principals before upload.
The Doc initially inherits only those admins. Only the canonical ID chosen by
documentation-system may receive direct team group commenter shares. Read-back
refuses unexpected access and attempts direct-share revocation before reporting
`unexpected_acl`. Revocation is best effort and skips owners and inherited
permissions; the error does not prove access was removed. The catalog starts
removal, but external access may persist until Google deletion is confirmed.
Complete catalog removal and Google cleanup/reconciliation using the
[persistence runbook](../../documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence).

Writer failures return a content-free `detail: {code, uncertain}` object: 503
for an unconfigured writer, 502 for ambiguous upstream outcomes, 409 for a
definite failure (including denied Google writes or unsafe destinations).
Authentication still uses 401/403; invalid requests use 422. A caller must never
blindly retry a create after `uncertain: true`. Documentation-system owns the
lease, canonical identity and recurring reconciliation.

Drive 404 cannot prove deletion, even for the writer: status returns
`inaccessible`, preserving catalog content for admin investigation. A trashed
file is positively identified; cleanup permanently deletes it. An unconfirmed
404 during deletion returns `delete_unconfirmed`, keeping cleanup pending.

## Verified GitHub accounts (#406)

See [the identity/OAuth contract and operations guide](GITHUB-LINKING.md).

## Managed GitHub team mappings (#405)

See [the HTTP contract, adoption policy and recovery guide](../../team-tracking/docs/GITHUB-TEAMS.md).

GitHub team errors carry `code`, `uncertain`, and `retryable` in `detail`.
`retryable:true` with `uncertain:false` attests that provisioning failed before
creation or was definitively rejected; missing/invalid metadata never authorizes
a retry. Auxiliary organization/child-list 404s use `inspection_unavailable`,
not the numeric-team `not_found` code. See the directory
[recovery contract](../../team-tracking/docs/GITHUB-TEAMS.md#uncertain-operations-and-recovery).

## Gmail forwarding mailbox (`/google/gmail`)

All inputs forbid extra fields, and FastAPI validation error responses strip
submitted `input` values and redact caller-supplied extra field names so private
addresses, subjects, and message bodies are never echoed on `422`. Callers do
not select the mailbox address or sender: configuration binds one dedicated
Workspace mailbox (`GOOGLE_GMAIL_ADDRESS`), every operation verifies
`users.getProfile(userId="me")` matches `GOOGLE_GMAIL_ADDRESS` before reading or
sending (`503 gmail_mailbox_mismatch` on mismatch), and the authenticated key
attests the calling service.

| Method/path | Scope | Request / result |
|---|---|---|
| `POST /google/gmail/messages/list` | `email-read` | `{after_epoch_s?, page_token?, page_size=50}` → `{mailbox_address, messages: [{message_id, thread_id}], next_page_token}` |
| `POST /google/gmail/messages/{id}` | `email-read` | Inspect metadata and (when eligible) raw MIME → `GmailInspectResult` |
| `POST /google/gmail/reply` | `email-send` | `{thread_id, to_email, subject, body_text, in_reply_to?, receipt_id}` → `{sent_message_id, thread_id}` |
| `POST /google/gmail/receipt-check` | `email-read` | `{thread_id, receipt_id, sent_after_epoch_s?}` → `{sent, sent_message_id?}` |

### Inbound inspection and anti-spoofing

`messages/list` queries `INBOX` only (`includeSpamTrash=false`, excluding
`chats`, `drafts`, and `sent`). `messages/{id}` fetches metadata first and
evaluates four gates before downloading raw MIME bytes:

1. **Inbox-only check:** messages missing `INBOX` or carrying `SPAM`, `TRASH`,
   `SENT`, or `DRAFT` return `classification: "ignored_non_inbox"`.
2. **Loop and auto-reply guard:** messages from `GOOGLE_GMAIL_ADDRESS`, null
   bounces (`Return-Path: <>`), `Auto-Submitted` (`!= "no"`),
   `Precedence: bulk|list|junk|auto_reply`, `X-Autoreply`, `X-Autorespond`,
   `List-Id`, or `List-Unsubscribe` return `classification: "ignored_loop"`.
3. **Single `From:` + `mx.google.com` authentication:** requires exactly one
   defect-free RFC 5322 `From:` mailbox (re-verified on the raw MIME message)
   and inspects **only the topmost** `Authentication-Results` header, requiring
   `authserv-id == "mx.google.com"` and either `dmarc=pass` aligned with the
   `From:` organizational domain (`auth_mechanism: "dmarc_pass"`) or
   `dmarc=none` with an organizationally aligned `dkim=pass` and no SPF/DKIM
   failure (`auth_mechanism: "dkim_aligned_no_dmarc"`). Organizational-domain
   boundaries are resolved against the authoritative Mozilla Public Suffix List
   (ICANN + private sections) and fail closed when the boundary is unknown.
   `Resent-From` and `X-Forwarded-*` are never used as sender identity. Failures
   return `classification: "rejected_unauthenticated"` with
   `verified_sender_email: null`.
4. **Size precheck and streamed raw byte cap (`MAX_EMAIL_BYTES`, default 5 MiB):**
   oversized authenticated messages are rejected via metadata precheck or while
   streaming raw `identity`-encoded bytes of the `format=raw` response before
   buffering (unexpected `Content-Encoding` on `format=raw` is rejected unread),
   returning `classification: "rejected_oversize"` (retaining
   `verified_sender_email`, `subject`, and `outer_message_id` for a single
   caller-controlled rejection notice) without parsing oversized MIME.

Eligible messages (`classification: "accepted_candidate"`) prune attachment and
embedded-message (`message/*`, including root-level and nested `.eml` /
`message/rfc822`) subtrees before extracting body text (selecting non-empty
`text/plain` first, falling back to local HTML-to-text conversion when plain
text is absent or whitespace-only with no external network fetches, falling back
to UTF-8 with an `unknown charset fallback` warning on unrecognized MIME
charsets, and clamping at `MAX_EMAIL_TEXT_CHARS`, default 500,000 chars), count
all omitted attachments (even when `omitted_attachments` detail entries cap at
200) without extracting them, and split the forwarder's top note from quoted
correspondence and `untrusted_claimed_headers`.

### Threaded receipts and error contract

`POST /google/gmail/reply` sends plain text from `GOOGLE_GMAIL_ADDRESS` with
`Auto-Submitted: auto-replied`, `X-Auto-Response-Suppress: All`, and
`X-Misty-Receipt-ID: <receipt_id>`, rejecting CRLF/NUL header injection and
self-replies (`422`). Upstream calls use a no-retry `httpx` transport
(`retries=0`, `num_retries=0`) so a lost send response surfaces immediately as
an ambiguous error instead of silently sending a second POST, returning
content-free `detail: {code, uncertain}` errors (`503` unconfigured or mailbox
identity mismatch, `404` missing message or thread, `422` invalid reply
header/recipient, `502` ambiguous upstream failure with `uncertain: true`, `409`
definite upstream refusal). After an uncertain send, callers must check
`POST /google/gmail/receipt-check` before retrying; receipt verification
requires `SENT` provenance (excluding `DRAFT` and non-`SENT` messages), inspects
`thread_id` first, and then falls back to scanning `SENT` metadata across
threads with `includeSpamTrash=true` (optionally bounded by
`sent_after_epoch_s`), failing closed with `receipt_check_inconclusive`
(`uncertain: true`) if a listed candidate disappears during inspection or if the
fallback scan hits its page limit without finding the receipt.
Audit logs record only message counts, classification codes, or boolean receipt
presence — never addresses, subjects, headers, or message bodies.

## Managed GitHub team membership

These service-to-service routes use the dedicated membership App installation.
All require `X-API-Key`. No repository or organization membership route is
exposed by this API.

| Method and path | Scope | Result |
|---|---|---|
| GET `/github/teams/{id}/memberships?organization_id=<id>` | `github-memberships:read` | Complete roster with numeric IDs, the live team `slug`, member logins and roles, pending invitations, and a provider revision |
| POST `/github/teams/membership-eligibility` | `github-memberships:read` | `{"eligible":true}` for an active organization member with role `member` whose login matches the supplied numeric account ID |
| POST `/github/teams/{id}/memberships` | `github-memberships:write` | One guarded add or remove, returning `state` of `active`, `pending` or `removed` |

Eligibility accepts `organization_id`, `github_id` and `login`. A membership
change accepts those fields plus `action` (`add` or `remove`) and
`expected_revision` from the roster. Connectors reads GitHub's current team,
members, maintainers and invitations before checking the revision and exact
target. A pending invitation's numeric ID identifies the invitation, and its
optional login and organization invitation role do not establish membership.
Eligibility and add preflight return `409 organization_owner` for organization
owners. Their team membership requires manual review. GitHub may return
pending from an add, so count that separately from active.

Collections follow at most five 50-row pages each. Roster pages allow
200 KiB for full member, maintainer and inviter profiles. Other responses retain the
64 KiB limit. At 250 members or 250
pending invitations, additions fail with `pagination_limit` because either
collection could grow. Removals remain available. Provider failures, pagination
limits and inconsistent data return errors with no partial roster or successful
write. A stale revision or target returns 409. A rate limit returns 429,
including a GitHub 403 with a secondary rate limit message and no
`Retry-After` header. Only the first 64 KiB are considered for a 403, and
oversized or malformed messages leave the permission error unchanged.
Responses and logs omit GitHub bodies, tokens and invitation email addresses.
See [GitHub's team membership endpoints](https://docs.github.com/en/rest/teams/members).
