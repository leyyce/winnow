# Sprint 6 — Webhook Outbox Delivery Worker & Project API-Key Authentication

**Date**: 2026-07-28
**Status**: ✅ Complete — 431 tests passed

---

## Goal

Close the two open ends of the Sprint 5 architecture: make the Transactional Outbox actually *deliver*, and put an authentication boundary in front of the API. Then audit every document under `docs/` against the resulting codebase.

---

## Summary

The outbox has been enqueuing events correctly since Sprint 5, but nothing ever drained it. Three defects made the delivery path not merely incomplete but non-functional:

1. **No poller existed.** Nothing in `app/` called `attempt_delivery`; it was reachable only from tests.
2. **`attempt_delivery` could never succeed.** It read the destination from `entry.payload.get("_webhook_url")`, a key `enqueue_ledger_event` never wrote. Every entry it touched was immediately marked `dead` with `"No webhook_url in payload metadata."`
3. **The success path violated the schema.** On a 2xx it wrote `status = "sent"`, which is not in the table's CHECK constraint (`pending|processing|delivered|failed|dead`) — an `IntegrityError` on PostgreSQL, had it ever been reached.

Sprint 6 replaces that path with a claim-based delivery protocol and an in-process asyncio worker, and adds per-project API-key authentication with tenant scoping. Documentation was audited end to end; three different outbox status vocabularies (`sent` / `delivered` / `in_progress`+`dead_letter`) were reconciled onto the one the code and schema actually use.

---

## Changes Made

### 1. `app/core/config.py`
- Added `API_KEY_HEADER` and `API_KEY_ENFORCE_PROJECT_SCOPE`; the pre-existing but unused `API_KEY` is now live.
- Added nine `WEBHOOK_*` settings governing delivery: worker enable flag, poll interval, batch size, HTTP timeout, fallback attempt budget, back-off schedule, jitter ratio, stale-reclaim threshold, and `last_error` truncation.
- `WEBHOOK_RETRY_SCHEDULE_SECONDS` is a **list** (`[30, 60, 120, 300, 900, 3600]`), not a base-and-multiplier, because the documented schedule is deliberately not geometric — a formula would silently contradict the contract.

### 2. `app/models/webhook_outbox.py`
- Added `target_url` (Text, **NOT NULL**) — a snapshot of the project's `webhook_url` taken at enqueue time (ADR-DB-011), so delivery never depends on live registry state and a config change cannot redirect an in-flight backlog.

### 3. Migration — `webhook_outbox.target_url`
- Added as revision `b2c3d4e5f6a7` at the time. **Consolidated into the initial revision in Sprint 6.2**, so that file no longer exists; the column is now created directly by `a1b2c3d4e5f6`.

### 4. `app/services/webhook_service.py` *(substantial rewrite)*
- Replaced every raw status literal with the `OutboxStatus` enum, fixing the invalid `"sent"` write.
- `enqueue_ledger_event` now snapshots `target_url` and `max_attempts` onto the row.
- `compute_next_retry(attempts)` — pure and unit-testable; reads the configured schedule, clamps past its end, applies ± jitter.
- `claim_batch` — selects due entries oldest-first with `FOR UPDATE SKIP LOCKED` on PostgreSQL only, moves them to `processing`, and increments `attempts` **at claim time** so a process killed mid-POST cannot drive an unbounded retry loop.
- `reclaim_stale_processing` — requeues entries stranded by a worker crash; the outbox's only crash-recovery path.
- `deliver_entry` — takes a **required** `httpx.AsyncClient` so the caller owns the connection pool. Sends the `X-Winnow-Event` / `X-Winnow-Delivery` headers the API contract has always specified but the code never sent. Catches `httpx.HTTPError` specifically rather than bare `Exception`, so our own bugs surface instead of being recorded as delivery failures, and distinguishes `HTTP {status}` from transport errors in `last_error`.
- Removed the module-level `_RETRY_DELAY_SECONDS = 60` magic number (Rule 3).

### 5. `app/workers/outbox_worker.py` + `app/workers/__init__.py` *(new package)*
- `OutboxWorker.run_once()` — one reclaim → claim → deliver cycle, committing between phases so no transaction is ever held open across a network call. Returns an `OutboxCycleResult` counter object.
- `run_forever()` — polls until cancelled; a failing cycle is logged and retried on the next tick rather than killing the loop. `CancelledError` is a `BaseException`, so the `except Exception` guard does not swallow it and shutdown stays prompt.
- Session factory and HTTP client are injectable — this is what makes the loop testable without a network or a real database.
- Lives outside `services/` deliberately: it owns its own session and commits, which is precisely the contract service functions do not have.

### 6. `app/db/session.py`
- Added `session_scope()`, an `@asynccontextmanager` twin of `get_db` for work outside the request cycle. `get_db` is an async *generator* dependency and cannot be driven with `async with`.

### 7. `app/main.py`
- Lifespan now starts `OutboxWorker` as a named asyncio task after `bootstrap()` and cancels it on shutdown, suppressing `CancelledError`.
- Logs a warning when `API_KEY` is still the insecure default outside debug mode.
- Tests are unaffected structurally: `httpx.ASGITransport` does not run lifespan events, so no worker starts during the suite.

### 8. `app/core/exceptions.py`
- Added `AuthenticationError` base with `MissingApiKeyError` and `InvalidApiKeyError` (401s with distinct slugs), plus `ProjectScopeMismatchError` (403).

### 9. `app/api/errors.py`
- Three new handlers. `_problem_response` gained an optional `headers` argument so 401s can carry `WWW-Authenticate` per RFC 9110 §11.6.1.

### 10. `app/api/deps.py`
- `require_project` resolves `X-API-Key` to a project via `APIKeyHeader(auto_error=False)` — `auto_error=True` would raise a raw `HTTPException` with no RFC 7807 handler, returning a bare `{"detail": ...}` and breaking the error contract.
- `assert_project_scope` and `require_submission_scope` enforce tenant isolation. The latter checks the submission's **stored** `project_id`, and stays silent for nonexistent ids so the endpoint's own 404 wins over a 403 that would disclose which ids exist.

### 11. `app/registry/manager.py`
- `ProjectRegistryEntry` gained `api_key` (validated non-empty) and `webhook_max_attempts` (validated ≥ 1 when set).
- `Registry` maintains an api-key reverse index with `resolve_api_key()`, a uniqueness guard (two projects sharing a key would make authentication ambiguous), key eviction on overwrite, and `unregister()`.

### 12. `app/registry/projects/trees.py`
- `api_key=settings.API_KEY` — a credential is a deployment concern, not a domain parameter, so it comes from the environment rather than a literal committed to a thesis repository.
- Corrected `webhook_url` to `http://localhost:8001/api/webhooks/winnow`, which is where `webhook_receiver.py` actually listens; the previous value pointed at a port and path that did not exist.

### 13. `app/api/v1/*.py`
- `router.py` attaches `Depends(require_project)` to the submissions, voting, tasks, and results routers at include time, leaving both health paths open.
- Scope checks added per endpoint: `metadata.project_id` on submit, the `project_id` query param on tasks, and `require_submission_scope` on the four `{submission_id}` routes.

### 14. Tests *(+109 net)*
- `app/tests/workers/test_outbox_worker.py` *(new, 23)* — full delivery cycles against `httpx.MockTransport`: success, non-2xx, transport error, budget exhaustion, batching, idempotence, crash recovery, header/body contract, and cooperative cancellation. No mocking library was added; `MockTransport` ships with httpx.
- `app/tests/services/test_webhook_service.py` *(new, 38)* — snapshotting, the back-off schedule and its jitter band, claim selection/ordering/limit, and stale reclaim.
- `app/tests/api/test_auth.py` *(new, 36)* — 401/403 paths parametrized across all six secured routes, RFC 7807 shape, `WWW-Authenticate`, header case-insensitivity, auth-before-validation ordering, open health paths, and cross-tenant access on every endpoint.
- `conftest.py` — `async_client` now sends `X-API-Key` from `settings`; added `unauthenticated_client`, `session_factory`, `mock_webhook_transport`, and outbox row/submission builders.

---

## Files Modified

| File | Change |
|---|---|
| `app/core/config.py` | API-key + 9 `WEBHOOK_*` settings |
| `app/core/exceptions.py` | `AuthenticationError` family + `ProjectScopeMismatchError` |
| `app/models/webhook_outbox.py` | `target_url` NOT NULL |
| `app/db/migrations/versions/…_add_outbox_target_url.py` | **New** — revision `b2c3d4e5f6a7` *(later consolidated into the initial revision in Sprint 6.2)* |
| `app/db/session.py` | `session_scope()` for non-request work |
| `app/services/webhook_service.py` | Claim/deliver/reclaim state machine; enum vocabulary; bug fixes |
| `app/workers/outbox_worker.py` | **New** — `OutboxWorker` + `OutboxCycleResult` |
| `app/workers/__init__.py` | **New** — package boundary docstring |
| `app/main.py` | Worker start/cancel in lifespan; insecure-key warning |
| `app/api/deps.py` | `require_project`, `assert_project_scope`, `require_submission_scope` |
| `app/api/errors.py` | 3 handlers + `WWW-Authenticate` support |
| `app/api/v1/router.py` | Auth attached to the four data routers |
| `app/api/v1/{submissions,voting,tasks,results}.py` | Per-endpoint scope enforcement |
| `app/registry/manager.py` | `api_key`, `webhook_max_attempts`, reverse index, `unregister` |
| `app/registry/projects/trees.py` | Key from settings; corrected `webhook_url` |
| `app/services/{scoring,voting}_service.py` | Thread `webhook_max_attempts` to enqueue |
| `app/services/submission_service.py` | `get_owner_project_id` for the scope guard |
| `app/tests/api/test_auth.py` | **New** — 36 auth/scoping tests |
| `app/tests/services/test_webhook_service.py` | **New** — 38 state-machine tests |
| `app/tests/workers/test_outbox_worker.py` | **New** — 23 delivery-cycle tests |
| `app/tests/conftest.py` | Auth headers, anon client, worker + outbox fixtures |
| `app/tests/api/test_submissions.py` | Foreign-project now 403; 422 retained under disabled scoping |
| `app/tests/registry/test_registry.py` | Distinct key for the second project + 11 index tests |
| `.env.example` | API-key and webhook delivery variables |
| `CLAUDE.md` | Status vocabulary, `workers/` layer, auth + delivery sections |
| `docs/architecture/00_overview.md` | Sprint 6 status; Entscheidung 4 extended; onboarding step 4 |
| `docs/architecture/01_project_structure.md` | `workers/` layer; 4 stale entries corrected |
| `docs/architecture/02_architecture_patterns.md` | **New §5b** + ADR; sequence-diagram fixes |
| `docs/architecture/03_api_contracts.md` | **New §0 Authentication**; error table; §10 rewrite |
| `docs/architecture/04_risk_analysis.md` | R11, R12; 5 ADL rows; R7 and Q&A #8 de-aspirated |
| `docs/architecture/05_database_design.md` | `target_url`; **ADR-DB-011**; migrations table |

---

## Documentation Audit

Beyond the Sprint 6 additions, the audit corrected drift that predated this sprint:

- **Outbox status vocabulary** was inconsistent across four files — `03` said `in_progress`/`dead_letter`, `05` and `CLAUDE.md` said `sent`, the code said `delivered`. All now match the enum and the CHECK constraint.
- **`03` §4 error table** listed `404 /errors/not-found` (the code emits `submission-not-found`) and omitted four handlers that already existed (`not-eligible`, `duplicate-vote`, `submission-conflict`, `invalid-entity-type`). Now complete.
- **`03` §7** referenced `GET /results/{id}/finalization` and `app/schemas/finalization.py` — neither has ever existed. Removed.
- **`03` §10** claimed only terminal transitions emit webhooks; in fact every `status_ledger` INSERT does, including `submission.created`.
- **`02` §4b** showed `UPDATE status_ledger SET trust_delta`, contradicting the append-only rule, and used the event name `submission.finalized`, which is not in the vocabulary.
- **`01`** documented `governance/projects/` (deleted in Sprint 5.1), a `docs/design_docs/` directory that does not exist, a `get_current_project` dependency that does not exist, and an outdated test tree.
- **`webhook_service.py` and `schemas/webhooks.py`** both cited "02 §5 (Outbox Pattern)", but §5 is *Status Lifecycle* — there was no outbox section at all. §5b now exists and the references resolve.

---

## Tests Passed

```
431 passed in 4.61s
```

Up from 322 at the start of the sprint. Two changes to existing tests were intentional:

- **`test_multiple_projects_can_be_registered`** now assigns the second project a distinct `api_key`. Its previous form reused the tree entry verbatim, so the new uniqueness guard fired — the guard working, not a regression.
- **`test_post_submission_unknown_project_returns_422`** became `…foreign_project_returns_403`. With scoping active a caller can only name its own project, so a foreign `project_id` is a scope violation and whether it exists is deliberately not disclosed. A new test asserts the 422 path is still live with `API_KEY_ENFORCE_PROJECT_SCOPE=false`.

One flaky test was found and fixed during the sprint. `test_run_forever_delivers_then_cancels_cleanly` cancelled the worker while it was mid-database-operation on the *shared* test session, raising `PendingRollbackError` in the following assertion. Production is immune — each cycle gets a fresh session from `session_scope()` and discards it on exit — so the defect was in the harness.

The subtlety is worth recording: waiting for the captured HTTP request is **not** a sufficient signal, because the request is recorded during the POST while the worker still has to write the outcome and commit. The test now signals from the session scope's exit, which guarantees the cycle's database work is complete, and uses a long poll interval so the worker is parked in `asyncio.sleep` when cancellation lands. The injected factory additionally rolls back on `BaseException` as a safety net. Verified stable across eight consecutive full-suite runs.

---

## Known Limitations / Follow-ups

1. **Single shared API key.** ✅ **Resolved in [Sprint 6.1](sprint_6_1_report.md).** Every project drew from the same `settings.API_KEY`, so a second project could not be registered — and worse, it failed *silently*: the registry's collision guard raised, `bootstrap()` logged a misleading warning, and the project was skipped while `/health` still reported success. Sprint 6.1 moved credentials into a `project_configs` table with per-project hashed keys and a `winnow` CLI. The residual lifecycle gaps (no rotation overlap window, no per-user authorization) remain tracked as **R12**.
2. **No per-user authorization.** Any holder of the project key may call `PATCH /submissions/{id}/override` and force any submission to a terminal state. Winnow trusts the client backend to have authorized the acting human.
3. **No dead-letter drain or replay.** Dead entries persist with their full payload and are queryable by SQL, but there is no operator endpoint and no alert on a non-zero dead count. Tracked as **R11**.
4. **No outbound request signing.** Deliveries carry no HMAC, so a client cannot cryptographically verify the sender. Acceptable on a private network; needed before any public endpoint.
5. **Sequential delivery within a batch.** `AsyncSession` is not safe for concurrent use, so entries are delivered one at a time. Bounded concurrency would need a session per task.
6. **At-least-once delivery.** A crash between the client's 2xx and Winnow's commit re-delivers. Clients must deduplicate on `event_id`.
7. **`/docs` and `/openapi.json` are unauthenticated.** Fine for a prototype; worth closing before any public deployment.
8. **Ungraceful shutdown costs a reclaim window.** SIGKILL leaves in-flight entries `processing` until `WEBHOOK_STALE_PROCESSING_SECONDS` elapses. Graceful shutdown is clean.
