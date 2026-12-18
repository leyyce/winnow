# Winnow — Client Integration Guide

> **Target audience:** Developers and AI coding agents integrating **Winnow** into a client application (specifically the Laravel `tree-app`, though the outer protocol applies to any registered project).
> **Companion files:** Pair this guide with [`openapi.json`](openapi.json) (exact HTTP paths, query params, and request/response schemas) and [`../architecture/03_api_contracts.md`](../architecture/03_api_contracts.md) (sequence diagrams and detailed error contracts). You do **not** need Winnow's Python source code to build a client integration.

---

## 1. Mental Model & Domain Boundaries

Winnow is a **stateless QA & Governance Engine**. It never owns domain entities (trees, species, photos, user accounts) — it owns only the **validation, scoring, voting, and governance lifecycle** for submissions.

| Concern | Owner | Notes |
|---|---|---|
| Trees, measurements, photos, species & species statistics ($\mu, \sigma$) | **Client (Laravel)** | Sent per submission via the *Data on the Wire* pattern. |
| Users, roles (`citizen`, `expert`, `admin`, …), authentication, current `trust_level` | **Client (Laravel)** | Passed in `user_context` / `VoteRequest` / query params on every call. |
| Stage 1 validation, Confidence Score, Governance tiers, voting tally, lifecycle ledger | **Winnow** | Authoritative Governance Engine. Client never duplicates scoring or tier rules. |
| Syncing finalized statuses & `trust_delta` back to the client | **Winnow → Client (Webhook)** | Asynchronous, at-least-once delivery via Transactional Outbox. |
| End-user authorization (who may edit/withdraw/override) | **Client (Laravel)** | Winnow authenticates the **project** (`X-API-Key`), not individual end users. |

### Minimal Local Persistence Required in the Client

To integrate cleanly, the client database only needs:

1. **On your measurement table** (e.g. `measurements`):
   - `winnow_submission_id` (`uuid`, nullable, indexed) — the active Winnow submission UUID (updated whenever a user edits an open measurement and creates a new submission).
   - `validation_status` (`string`, e.g. `pending_review`, `approved`, `rejected`, `voided`, or `unsubmitted` on fallback).
   - `confidence_score` (`float`, nullable) — cached for UI display.
   - `winnow_status_updated_at` (`timestamp with tz`, nullable) — stores the latest applied webhook `occurred_at` for out-of-order protection.
2. **On your users table** (e.g. `users`):
   - `trust_level` (`integer`, default `0`, non-negative) — updated atomically when webhooks arrive with a non-zero `trust_delta`.
3. **A webhook idempotency table** (e.g. `processed_winnow_events`):
   - `event_id` (`uuid`, **PRIMARY KEY** / unique)
   - `event_type` (`string`)
   - `submission_id` (`uuid`)
   - `processed_at` (`timestamp`)

---

## 2. Setup, Configuration & Authentication

### Client Environment Variables

```env
WINNOW_BASE_URL=http://localhost:8000          # or internal Docker/Caddy URL
WINNOW_API_KEY=wnw_<secret-from-winnow-cli>
WINNOW_PROJECT_SLUG=tree-app
WINNOW_TIMEOUT_SECONDS=5
```

### Provisioning the Project on the Winnow Side

A project needs both its code registration (`TreeProjectBuilder`, slug `tree-app`) and a database row in Winnow's `projects` table:

```bash
# Inspect existing project status (never prints full key)
docker compose -f compose.dev.yaml exec api winnow project list

# Point Winnow's outbound webhooks at Laravel and issue a fresh key
docker compose -f compose.dev.yaml exec api winnow project update tree-app \
  --webhook-url http://host.docker.internal:8001/api/webhooks/winnow
docker compose -f compose.dev.yaml exec api winnow project rotate-key tree-app
```

> **Networking tip:** When Winnow runs inside Docker and Laravel runs on the host machine, use `http://host.docker.internal:<port>/...` as `--webhook-url`. When both run in Docker, connect them via a shared Docker network and use the Laravel service name.

### Authentication & Scoping Rules

- Send `X-API-Key: wnw_<...>` on **every** `/api/v1/*` request except `/health` and `/api/v1/health`.
- Keys are scoped to **one project**. Every request must match that project (`metadata.project_slug`, `project_slug` query param, or the target submission's owning project).
- **Important status-code guarantees:**
  - Missing/unknown key → `401` (`missing-api-key` / `invalid-api-key`).
  - Disabled project → `403` (`project-disabled`).
  - Foreign project slug or foreign submission → `403` (`project-scope-mismatch`).
  - Non-existent `submission_id` → **`404` beats `403`** (prevents UUID enumeration).
- Health check (unauthenticated): `GET /health` or `GET /api/v1/health` → `200 {"status": "ok", "registry_loaded": true}`.

---

## 3. End-to-End Integration Workflows

### 3.1 Submitting & Editing Measurements (`POST /api/v1/submissions`)

Winnow uses the **Envelope Pattern**: `metadata` and `user_context` are strictly typed in [`openapi.json`](openapi.json), while `payload` is validated against the project's Stage 1 Pydantic schema (`TreePayload` for `tree-app` / `entity_type: "tree"`).

#### Envelope Requirements & Gotchas

- **Timezone-aware timestamps are mandatory (`AwareDatetime`):** `metadata.submitted_at`, `user_context.account_created_at`, and `user_context.account_updated_at` (optional) **must** include an explicit offset or `Z` (e.g. `2026-12-15T18:30:00Z`). Naive timestamps without timezone fail with `422`.
- **Client-generated `submission_id`:** Generate a fresh UUIDv4 per submission attempt and persist it before/with the call. Retrying the exact same `submission_id` is **idempotent** (returns the stored result instead of duplicating).
- **Identity Triplet `(project_slug, entity_id, measurement_id)`:**
  - `entity_id`: UUID of the tree in Laravel.
  - `measurement_id`: UUID of the measurement record in Laravel.
  - **Editing an open (`pending_review`) measurement:** Send a **new `submission_id`** with the **same `(entity_id, measurement_id)`** and updated `payload`. Winnow automatically marks the prior submission `voided` (`supersede_reason: "edited"`, emits `submission.superseded`) and scores the new one cleanly.
  - **Editing an already finalized (`approved`, `rejected`, `voided`) measurement:** Reusing the same `(entity_id, measurement_id)` returns **`409 submission-conflict`**. Either prevent user edits once finalized in Laravel, create a brand-new `measurement_id` for a follow-up measurement, or let an admin call `PATCH /override`.

#### `tree-app` Stage 1 Payload Contract (`entity_type: "tree"`)

> **Why this is documented here:** Because `SubmissionEnvelope.payload` is generic `dict[str, Any]`, these fields do **not** appear inside `openapi.json`.

| Field | Type | Stage 1 Constraint | Notes |
|---|---|---|---|
| `species_id` | `UUID` | Required | Species UUID in Laravel |
| `measurement.height` | `float` | `> 0.0` (metres) | Strict positive; `<= 0` → `422` |
| `measurement.inclination` | `int` | `0 <= x <= 90` (degrees) | Integer degrees from vertical |
| `measurement.trunk_diameter` | `int` | `> 0` (cm, DBH) | Strict positive integer |
| `measurement.note` | `string \| null` | Optional | Non-empty note reduces the `Cₙ` comment factor slightly |
| `photos` | `array` | **`min_length = 2`**, **unique `path`s** | Each item: `{ "path": non-empty string, "note": string \| null }`. Duplicate `path` values fail with `422`. |
| `step_length_measured` | `bool` | Required | `true` = physically measured distance; `false` = estimated |
| `species_stats.mean_height` | `float` | `> 0.0` | Historical species mean height (m) |
| `species_stats.std_height` | `float` | `>= 0.0` | `0.0` is valid when insufficient history exists (no penalty) |
| `species_stats.mean_inclination` | `float` | `0.0 <= x <= 90.0` | Historical species mean inclination (°) |
| `species_stats.std_inclination` | `float` | `>= 0.0` | `0.0` = no penalty |
| `species_stats.mean_trunk_diameter` | `float` | `> 0.0` | Historical species mean DBH (cm) |
| `species_stats.std_trunk_diameter` | `float` | `>= 0.0` | `0.0` = no penalty |

> **Note:** Do **not** include `tree_id` inside `payload` — tree identity travels in `metadata.entity_id`.

#### Example Request (`POST /api/v1/submissions`)

```json
{
  "metadata": {
    "project_slug": "tree-app",
    "submission_id": "a1111111-1111-4111-8111-111111111111",
    "entity_type": "tree",
    "entity_id": "b2222222-2222-4222-8222-222222222222",
    "measurement_id": "c3333333-3333-4333-8333-333333333333",
    "submitted_at": "2026-12-15T18:30:00Z",
    "client_version": "1.0.0"
  },
  "user_context": {
    "user_id": "d4444444-4444-4444-8444-444444444444",
    "username": "alice",
    "role": "citizen",
    "trust_level": 45,
    "account_created_at": "2025-06-01T10:00:00Z",
    "account_updated_at": "2026-12-10T12:00:00Z",
    "custom_data": null
  },
  "payload": {
    "species_id": "e5555555-5555-4555-8555-555555555555",
    "measurement": {
      "height": 18.5,
      "inclination": 4,
      "trunk_diameter": 42,
      "note": "Measured from paved sidewalk"
    },
    "photos": [
      { "path": "trees/b222/side.jpg", "note": "Side view" },
      { "path": "trees/b222/angle45.jpg", "note": null }
    ],
    "step_length_measured": true,
    "species_stats": {
      "mean_height": 20.0,
      "std_height": 5.5,
      "mean_inclination": 5.0,
      "std_inclination": 3.0,
      "mean_trunk_diameter": 45.0,
      "std_trunk_diameter": 12.0
    }
  }
}
```

#### Interpreting the `201 Created` Response (`ScoringResultResponse`)

- Use the synchronous `201` response for **immediate UI feedback** (show `confidence_score`, `breakdown`, initial `status`, `required_validations`).
- Treat the **outbound webhook stream** as the authoritative synchronization channel for status transitions and `trust_delta`.
- Note wire field names: `active_votes` is serialized as **`votes`** in JSON (`ScoringResultResponse`).
- **Auto-finalization:** Depending on the project's `thresholds` (`auto_approve_min=80`, `manual_review_min=20` for `tree-app`), a submission may immediately return `status: "approved"` or `"rejected"` on creation (with a matching `submission.auto_approved` / `submission.auto_rejected` webhook enqueued in the same transaction). Otherwise it enters `pending_review`.

---

### 3.2 Review Queue (`GET /api/v1/tasks/available`) — Pure Task Client

Laravel acts as a **Task Client**: do **not** hardcode review tiers, score bands, role weights, or minimum trust levels in PHP. Query Winnow and render exactly what Winnow returns.

```http
GET /api/v1/tasks/available?project_slug=tree-app&user_trust=50&user_role=citizen&user_id=d4444444-...&entity_type=tree&page=1&per_page=20
X-API-Key: wnw_<...>
```

| Query Param | Required | Purpose |
|---|---|---|
| `project_slug` | Yes | Must match API key scope (`tree-app`) |
| `user_trust` | Yes | Current reviewer's `trust_level` (`>= 0`) |
| `user_role` | No (default `"citizen"`) | Current reviewer's role (`citizen`, `expert`, …) |
| `user_id` | **Strongly recommended** | Current reviewer's UUID — excludes their own pending submissions from the queue (self-review prevention) |
| `entity_type` | No | Filter to one entity type (e.g. `tree`) |
| `entity_id` | No | Filter to one domain entity UUID (e.g. a specific tree) |
| `measurement_id` | No | Filter to one or more measurement UUIDs (repeatable: `?measurement_id=u1&measurement_id=u2`) |
| `review_tier` | No | Filter to tasks containing this exact tier name in `review_tiers` (e.g. `peer_review`, `community_review`, `expert_review`) |
| `page` / `per_page` | No (`1` / `20`, max `100`) | 1-based pagination |

`TaskListResponse` also includes **`available_tiers`** (`list[str]`, deduplicated and stably sorted across all eligible open tasks *before* applying `review_tier`) so a pure Task Client can render dynamic tier filter pills without hardcoding tier names.

Each `TaskItem` returns:
- `submission_id`, `project_slug`, `entity_type`, **`entity_id`**, **`measurement_id`** — use `entity_id` / `measurement_id` to batch-load (`WHERE id IN (...)`) the domain tree/measurement/photos from Laravel's own database without storing a separate lookup table.
- `confidence_score`, `review_tiers`, `votes` *(wire alias of `active_votes`)*, `submitted_at` — render the reviewer UI and show whether the reviewer already voted.

> **Wire-name note:** `TaskItem` uses `review_tiers` and `submitted_at`, whereas `ScoringResultResponse` (`POST /submissions`, `GET /results/{id}`) uses `required_validations` and `created_at`. Both serialize `active_votes` as **`votes`** in JSON.

> **Current `tree-app` roles (for reference only — always let Winnow decide):** `citizen`, `expert` (blocked: `guest`, `banned`).

---

### 3.3 Voting, Withdrawals & Admin Overrides

#### Cast a Reviewer Vote (`POST /api/v1/submissions/{submission_id}/votes`)

```json
{
  "user_id": "f6666666-6666-4666-8666-666666666666",
  "vote": "approve",
  "user_trust_level": 60,
  "user_role": "citizen",
  "note": "Photos match stated height and DBH"
}
```

- Allowed `vote` values for normal reviewers (`VoteRequest`): `"approve"` or `"reject"`. Sending `"voided"` to `POST /votes` returns **`422 /errors/validation-error`** (`"voided"` is reserved for `PATCH /override`).
- **Self-vote guard:** If `request.user_id == submission.user_id`, Winnow rejects with **`403 /errors/not-eligible`**.
- **Ineligible role/trust:** Rejected with **`403 /errors/not-eligible`**.
- **Changing a vote (Latest-Wins):** Calling `POST /votes` again with the same `user_id` while `pending_review` is **allowed** — Winnow appends a new vote row and counts only the reviewer's latest vote (no `409 duplicate-vote`).
- **Already finalized:** Rejected with **`409 /errors/already-finalized`**.
- **Response (`201 Created`, `VoteResponse`):** Returns `current_votes` (accumulated **weighted** `approve`/`reject` totals — e.g. an expert vote with weight `2` adds `2`), `threshold_met` (`bool`), and `final_status` (`"approved"` / `"rejected"` / `null`). When `threshold_met == true`, Winnow has already enqueued the corresponding webhook (`submission.approved` or `submission.rejected`).

#### Submitter Withdrawal (`PATCH /api/v1/submissions/{submission_id}/withdraw`)

- No request body.
- Transitions a `pending_review` submission to `voided` (`supersede_reason: "deleted"`, enqueues `submission.withdrawn`).
- Returns `409 already-finalized` if the submission is already terminal.
- **Security requirement in Laravel:** Because `/withdraw` carries no user context, **Laravel MUST verify that the authenticated user is the owner of that measurement** before calling this endpoint.

#### Admin Override (`PATCH /api/v1/submissions/{submission_id}/override`)

- Same fields as `VoteRequest` (`OverrideVoteRequest`), except `vote` may be `"approve"`, `"reject"`, or `"voided"`.
- Bypasses governance eligibility and self-vote checks; immediately forces the submission into the chosen terminal state (`supersede_reason: "admin_overwrite"`, enqueues `submission.admin_overridden`).
- **Works on already-finalized submissions too:** Overriding an `approved` submission to `rejected` (or `voided`) automatically computes a **negative `trust_delta`** via lineage reversal (e.g. if approval gave `+5` and rejection target is `-10`, the override webhook delivers `trust_delta: -15`).
- **Security requirement in Laravel:** **Laravel MUST enforce admin/moderator authorization** before calling `/override`.

---

### 3.4 On-Demand Status Query (`GET /api/v1/results/{submission_id}`)

Returns the current `ScoringResultResponse` (latest status, breakdown, `votes`, `trust_delta`, `ledger_entry_id`). Useful for detail views, admin tooling, or manual reconciliation if a webhook was dead-lettered.

---

## 4. Consuming Outbound Webhooks

Every `status_ledger` transition writes an entry to Winnow's `webhook_outbox` in the same DB transaction. Winnow's background `OutboxWorker` delivers it asynchronously via HTTP `POST` to the project's configured `webhook_url`.

### Request Headers & Payload (`StatusLedgerWebhookPayload`)

```http
POST /api/webhooks/winnow HTTP/1.1
Content-Type: application/json
X-Winnow-Event: submission.approved
X-Winnow-Delivery: 7a8b9c0d-1111-4222-8333-444455556666
```

```json
{
  "event_id": "9f1c2d3e-4444-4555-8666-777788889999",
  "event_type": "submission.approved",
  "occurred_at": "2026-12-15T18:42:11.123456Z",
  "project_slug": "tree-app",
  "submission_id": "a1111111-1111-4111-8111-111111111111",
  "entity_type": "tree",
  "entity_id": "b2222222-2222-4222-8222-222222222222",
  "measurement_id": "c3333333-3333-4333-8333-333333333333",
  "user_id": "d4444444-4444-4444-8444-444444444444",
  "new_status": "approved",
  "supersedes": "8e0b1c2d-3333-4444-8555-666677778888",
  "supersede_reason": "voting_concluded",
  "trust_delta": 5,
  "confidence_score": 68.4
}
```

> **JSON key ordering:** Because `webhook_outbox.payload` is stored in PostgreSQL `JSONB`, outbound JSON keys arrive in Postgres' internal key order rather than the schema declaration order above. Always access fields by key name (`json_decode`), never by position.

### Complete `event_type` Vocabulary

| `event_type` | `new_status` | Typical `trust_delta` | Trigger |
|---|---|---|---|
| `submission.created` | `pending_review` | `0` | Initial score landed in manual-review band |
| `submission.auto_approved` | `approved` | `> 0` (e.g. `+5`) | Score met `auto_approve_min` |
| `submission.auto_rejected` | `rejected` | `< 0` (e.g. `-10`) | Score fell below `manual_review_min` |
| `submission.approved` | `approved` | `> 0` | Community/expert voting reached approve threshold |
| `submission.rejected` | `rejected` | `< 0` | Community/expert voting reached reject threshold |
| `submission.superseded` | `voided` | `0` (or reversal) | Replaced by a newer edit (`supersede_reason: "edited"`) |
| `submission.reclassified` | `voided` | `0` (or reversal) | Replaced by a submission with a different `entity_type` |
| `submission.withdrawn` | `voided` | `0` | Submitter called `PATCH /withdraw` |
| `submission.admin_overridden` | `approved` / `rejected` / `voided` | Delta vs. lineage sum | Admin called `PATCH /override` (may be negative!) |
| `submission.rescored` | varies | Delta vs. lineage sum | Re-scoring created a new snapshot |

### 5 Mandatory Rules for Your Laravel Webhook Endpoint

1. **Deduplicate on `event_id` (At-Least-Once Delivery):**
   Wrap webhook handling in a single DB transaction. Insert `event_id` into `processed_winnow_events` first (with `PRIMARY KEY (event_id)`). If the insert hits a unique constraint violation, immediately return `200 OK` without re-applying `trust_delta` or changing status!
2. **Apply `trust_delta` atomically to `user_id`:**
   Because `trust_delta` is an incremental delta (additive across events, positive or negative), apply it **once per unique `event_id`** using an atomic SQL update clamped at `0` (and optionally capped at your project's max trust, e.g. `100`):
   ```sql
   UPDATE users
   SET trust_level = GREATEST(0, LEAST(100, trust_level + :trust_delta))
   WHERE id = :user_id;
   ```
   > Notice that `user_id` is included directly in the webhook payload — you do **not** need to join through `measurement_id` to find the recipient.
3. **Protect local `validation_status` against out-of-order delivery:**
   Due to retry jitter, an older event can arrive after a newer one. Only overwrite `measurements.validation_status` (and `confidence_score` / `winnow_submission_id`) if `winnow_status_updated_at IS NULL OR occurred_at >= winnow_status_updated_at` (and for `submission.superseded`, don't overwrite a newer `submission_id` that already replaced it).
4. **Respond with `2xx` within `< 10s`:**
   Winnow treats any `2xx` as delivered and retries any non-`2xx` or timeout (`WEBHOOK_DELIVERY_TIMEOUT_SECONDS = 10s`) according to `WEBHOOK_RETRY_SCHEDULE_SECONDS = [30, 60, 120, 300, 900, 3600]` (±10% jitter) up to `webhook_max_attempts` (default `5`), after which the outbox row becomes `dead`. Keep your webhook handler fast and synchronous (a single DB transaction takes milliseconds).
5. **Endpoint Security & CSRF:**
   - Register the webhook route under Laravel's stateless `routes/api.php` (no CSRF middleware).
   - Winnow does **not** currently sign outbound webhooks with HMAC (see [`../architecture/04_risk_analysis.md`](../architecture/04_risk_analysis.md) R12). Restrict access at the network/reverse-proxy layer (internal Docker network / firewall allowlist) so only Winnow can reach the callback URL.

---

## 5. Error Handling (RFC 9457 Problem Details)

Every error response (`400`–`500`) uses **[RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) Problem Details** (superseding RFC 7807) with media type `application/problem+json`. Both Swagger UI (`/docs`) and [`openapi.json`](openapi.json) advertise `ProblemDetail` (`application/problem+json`) directly for `401`, `403`, and `422` responses.

```json
{
  "type": "https://winnow.example.com/errors/validation-error",
  "title": "Payload Validation Failed",
  "status": 422,
  "detail": "Stage 1 validation failed: 1 error(s) in payload.",
  "instance": "/api/v1/submissions",
  "errors": [
    {
      "field": "measurement.height",
      "message": "Input should be greater than 0",
      "type": "greater_than"
    }
  ]
}
```

### Error Slug Quick Reference

| HTTP | `type` suffix (`/errors/...`) | Meaning & Client Action |
|---|---|---|
| `400` | `bad-request` | Malformed JSON body — client serialization bug. |
| `401` | `missing-api-key`, `invalid-api-key` | Missing/invalid `X-API-Key` — check `WINNOW_API_KEY` env var / key rotation. |
| `403` | `project-disabled` | Project suspended in Winnow — surface maintenance notice / fallback. |
| `403` | `project-scope-mismatch` | API key does not match `project_slug` or target `submission_id`. |
| `403` | `not-eligible` | Reviewer is blocked, lacks role/trust for this tier, or attempted a **self-vote** — show friendly UI message. |
| `404` | `submission-not-found` | Unknown `submission_id` (or wrong ID) — refresh local state. |
| `409` | `already-finalized` | Tried to vote on or withdraw a terminal submission — refresh status from `GET /results/{id}`. |
| `409` | `submission-conflict` | Tried to re-submit an `(entity_id, measurement_id)` that is already finalized — block edit or create a new measurement. |
| `422` | `validation-error` | Envelope or Stage 1 payload failed validation — inspect `errors[].field` and map back to form validation errors. |
| `422` | `invalid-entity-type`, `unknown-project` | Misconfigured `entity_type` or `project_slug`. |
| `500` | `internal` | Unexpected Winnow server error — log & apply graceful degradation. |

---

## 6. Recommended Laravel Integration Blueprint

Keep Winnow isolated behind a thin adapter layer so domain controllers stay clean:

1. **Config (`config/winnow.php`)**: Read `WINNOW_BASE_URL`, `WINNOW_API_KEY`, `WINNOW_PROJECT_SLUG`, `WINNOW_TIMEOUT_SECONDS`.
2. **HTTP Client Service (`app/Services/WinnowClient.php`)**:
   - Wraps Laravel's `Http::baseUrl(...)->withHeaders(['X-API-Key' => ...])->acceptJson()->timeout(...)`.
   - Exposes typed methods: `submitMeasurement(...)`, `getAvailableTasks(...)`, `castVote(...)`, `withdrawSubmission(...)`, `overrideSubmission(...)`, `getResult(...)`, `isHealthy()`.
   - Translates RFC 9457 `ProblemDetail` errors into domain-specific PHP exceptions (`WinnowValidationException`, `WinnowNotEligibleException`, `WinnowConflictException`, `WinnowUnavailableException`).
3. **Species Stats Helper**: Computes `(mean, std)` for `height`, `inclination`, and `trunk_diameter` per species from approved historical measurements (returning `std = 0.0` and sensible fallback means when fewer than 2 historical measurements exist, since `mean_*` must be `> 0` and `std_* >= 0`).
4. **Graceful Degradation (Resilience)**:
   - Save the measurement in Laravel **first** (Laravel is the System of Record!).
   - If Winnow is temporarily unreachable or times out (`ConnectionException` / `5xx`), keep the local measurement saved with `validation_status = 'unsubmitted'` (or queue a retryable Laravel Job using the **same** pre-generated `winnow_submission_id` so retries stay idempotent!).
   - If Winnow is unavailable for the review queue, show a graceful "Review service temporarily unavailable" state rather than crashing the page.
5. **Webhook Controller (`app/Http/Controllers/Api/WinnowWebhookController.php`)**:
   - Validates incoming payload structure (`event_id`, `event_type`, `occurred_at`, `submission_id`, `measurement_id`, `user_id`, `new_status`, `trust_delta`).
   - Runs the idempotent transaction described in Section 4 (`processed_winnow_events` insert → conditional status update → atomic `trust_level` update) and returns `200 {"received": true}`.

---

## 7. Pre-Launch Integration Checklist

- [ ] `WINNOW_BASE_URL`, `WINNOW_API_KEY`, `WINNOW_PROJECT_SLUG=tree-app` configured and `GET /health` returns `200`.
- [ ] `winnow project update tree-app --webhook-url <laravel-callback-url>` configured.
- [ ] `POST /api/v1/submissions` sends timezone-aware ISO-8601 timestamps, ≥2 photos with unique paths, positive `species_stats.mean_*`, and a persisted client-generated `submission_id`.
- [ ] Editing an open measurement reuses `(entity_id, measurement_id)` with a **new** `submission_id`; editing a finalized measurement is blocked or starts a new `measurement_id`.
- [ ] Review queue calls `GET /api/v1/tasks/available` **with `user_id`** (self-exclusion) and hydrates items via `entity_id`/`measurement_id`.
- [ ] Laravel enforces owner authorization before calling `PATCH /withdraw` and admin authorization before calling `PATCH /override`.
- [ ] Webhook endpoint deduplicates on `event_id`, orders status updates by `occurred_at`, and updates `users.trust_level` atomically with `GREATEST(0, ...)` (handling negative `trust_delta` reversals!).
- [ ] RFC 9457 `422` `errors[].field` entries are mapped cleanly to user-facing error feedback.
- [ ] Network failure / timeout on Winnow does not lose user measurements saved in Laravel.

---

## 8. Companion Reference Documents

| File | Purpose |
|---|---|
| [`openapi.json`](openapi.json) | Machine-generated OpenAPI 3.1.0 contract for all inbound HTTP routes & schemas |
| [`../architecture/03_api_contracts.md`](../architecture/03_api_contracts.md) | Sequence diagrams, auth semantics (§0), full RFC 9457 error catalog (§4), webhook specs (§10) |
| [`../architecture/05_database_design.md`](../architecture/05_database_design.md) | Lifecycle ledger, backward-chaining supersession, trust-delta CTE |
| [`../architecture/06_design_vs_implementation.md`](../architecture/06_design_vs_implementation.md) | Thesis-level mapping of design decisions and scope boundaries |
| [`../../demo_client.py`](../../demo_client.py) | Standalone Python reference client exercising every Winnow endpoint end-to-end |
