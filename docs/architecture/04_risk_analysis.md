# 04 — Risk Analysis

> Architectural pitfalls, how we avoid them, and residual risks to monitor.

---

## Risk Matrix

| # | Risk | Severity | Likelihood | Mitigation |
|---|---|---|---|---|
| R1 | Distributed Monolith | 🔴 High | Medium | Strict contract boundaries, no shared DB |
| R2 | Tight Coupling to Laravel | 🔴 High | High | Envelope pattern, project-agnostic core |
| R3 | Stale User Context (Data on the Wire) | 🟡 Medium | Medium | Short-lived trust, timestamp checks |
| R4 | Payload Schema Drift | 🟡 Medium | Medium | Versioned contracts, integration tests |
| R5 | Single Point of Failure | 🟡 Medium | Low | Health checks, retries, circuit breaker |
| R6 | Over-Engineering for a Prototype | 🟡 Medium | Medium | YAGNI discipline, phased roadmap |
| R7 | Trust Score Manipulation | 🟡 Medium | Low | Server-side validation, audit log, Trust Advisor model |
| R8 | Performance Bottleneck in Scoring | 🟢 Low | Low | Async pipeline, future background jobs |
| R9 | Missing Finalization Signal | 🟡 Medium | Medium | Stale-submission monitoring, client reminders |
| R10 | Governance Over-Centralisation | 🟡 Medium | Low | Project-configurable policies, admin override capability |
| R11 | Dead-Letter Accumulation | 🟡 Medium | Medium | Structured ERROR logging, `last_error` column; drain endpoint deferred |
| R12 | API Key Lifecycle Gaps | 🟡 Medium | Medium | Per-project hashed keys + CLI rotation; no overlap window, no per-user authz |

---

## Detailed Analysis

### R1 — Distributed Monolith

**What it is:** A system that has the deployment complexity of microservices but the coupling of a monolith. Services share databases, require coordinated deployments, or cannot function independently.

**How we avoid it:**

```mermaid
graph LR
    subgraph "✅ Our Design"
        L["Laravel App"] -->|HTTP POST envelope| W["Winnow API"]
        W -->|own connection| WDB["Winnow PostgreSQL"]
        L -->|own connection| LDB["Laravel PostgreSQL"]
    end

    subgraph "❌ Anti-Pattern"
        L2["Laravel App"] --> SHARED["Shared DB"]
        W2["Winnow API"] --> SHARED
    end
```

| Principle | Implementation |
|---|---|
| **Database-per-Service** | Winnow has its own PostgreSQL instance. It never reads from or writes to the Laravel database. |
| **Contract-first communication** | The only coupling is the JSON envelope schema. Both sides can change internals freely as long as the contract holds. |
| **Independent deployability** | Winnow can be deployed, scaled, and versioned independently of the Laravel app. |
| **No shared libraries** | No Python package is imported by the Laravel side and vice versa. Communication is purely over HTTP. |

---

### R2 — Tight Coupling to the Tree Project

**The risk:** If tree-specific logic leaks into the framework's core, Winnow becomes a "tree scoring service" rather than a generic QA framework — defeating the thesis goal.

**How we avoid it:**

| Layer | Allowed to know about trees? |
|---|---|
| `app/scoring/projects/trees/` | ✅ Yes — this is the designated place. |
| `app/scoring/common/` | ❌ No — only generic scoring factors (e.g., trust level, Trust Advisor). |
| `app/scoring/base.py` | ❌ No — abstract `ScoringRule[P]` Generic interface only (Template Method pattern). |
| `app/services/scoring_service.py` | ❌ No — works with `ScoringRule` abstraction. |
| `app/schemas/envelope.py` | ❌ No — payload is `dict[str, Any]`. |
| `app/schemas/projects/trees.py` | ✅ Yes — isolated payload schema. |
| `app/api/v1/submissions.py` | ❌ No — delegates to service layer. |

**Litmus test:** Can you delete the entire `trees/` folder and Winnow still compiles and runs (just without tree support)? If yes, coupling is correct.

---

### R3 — Stale User Context ("Data on the Wire" Problem)

**The risk:** Because user metadata (trust level, role) is sent by the client with every request rather than fetched from a central source, the data could be outdated or tampered with.

**Scenarios:**

| Scenario | Impact | Mitigation |
|---|---|---|
| User's trust level was lowered 5 minutes ago, but the cached client value is still high. | Over-scored submission. | Accept as a known trade-off for database separation. The scoring breakdown is persisted, so audits can retroactively flag affected submissions. |
| Malicious client sends fabricated high trust level. | Score manipulation. | **Service-to-service authentication** (API key / mTLS). Only trusted backend systems may call Winnow. End users never call Winnow directly. |
| Client sends an old `account_created_at` timestamp. | Minor scoring impact. | Low risk; this field changes only once. |

**Additional safeguard (Trust Advisor model):** Rather than syncing trust snapshots, Winnow now uses the **Trust Advisor** pattern: it accepts the client-provided `trust_level` for scoring (Stage 4 input) and returns a `trust_adjustment` recommendation after ground-truth finalization (Stage 4 output). Laravel remains the single owner of trust. This eliminates staleness as an architectural concern — any minor lag in the trust value sent on the wire is an acceptable trade-off, since the Trust Advisor's recommendations are based on Winnow's own ground-truth finalization data.

---

### R4 — Payload Schema Drift

**The risk:** The Laravel app changes its data model (e.g., adds a field, renames `trunk_diameter` to `dbh`) but forgets to update the Winnow payload — or vice versa.

**How we avoid it:**

```mermaid
flowchart TD
    A["Laravel developer changes tree model"] --> B["Update Winnow TreePayload schema"]
    B --> C["Run integration tests (both sides)"]
    C -->|pass| D["Deploy both"]
    C -->|fail| E["Schema mismatch caught before production"]

    style E fill:#f96,stroke:#333
    style D fill:#6f9,stroke:#333
```

1. **Contract-first design:** The envelope schema in `03_api_contracts.md` is the shared source of truth. Changes require updating the document first.
2. **Integration test suite:** A shared Pytest fixture containing sample payloads. If the schema changes, tests fail immediately.
3. **API versioning:** The `/api/v1/` prefix allows introducing breaking changes in `/api/v2/` while keeping v1 stable.
4. **`client_version` field:** Winnow can detect outdated clients and respond with a descriptive error.

---

### R5 — Single Point of Failure

**The risk:** If Winnow goes down, the Laravel app cannot validate submissions.

**How we avoid it:**

| Strategy | Detail |
|---|---|
| **Graceful degradation** | The Laravel app should handle Winnow unavailability by queuing submissions and retrying later (e.g., via Laravel Jobs). Submissions are not lost. |
| **Health endpoint** | `GET /health` enables Docker / orchestrator to detect failures and restart the container. |
| **Retry with backoff** | The Laravel HTTP client should use exponential backoff (built into Guzzle / Laravel HTTP). |
| **Circuit breaker (future)** | If Winnow fails repeatedly, the Laravel app stops calling it temporarily and falls back to "manual review" status. |
| **Horizontal scaling** | Winnow is stateless (all state is in PostgreSQL). Running multiple replicas behind a load balancer is trivial. |

---

### R6 — Over-Engineering for a Prototype

**The risk:** Spending too much time on infrastructure (Kubernetes, event sourcing, CQRS) instead of delivering the thesis deliverable: a working proof-of-concept integration with the tree app.

**How we avoid it:**

```mermaid
flowchart LR
    subgraph "Phase 1 — Thesis Prototype"
        P1A["Code-based registry"]
        P1B["Synchronous scoring"]
        P1C["Single Docker Compose stack"]
        P1D["API key auth ✓"]
        P1E["5 scoring rules (4 tree-specific + 1 common trust rule)"]
    end

    subgraph "Phase 2 — Post-Thesis"
        P2A["DB-backed registry"]
        P2B["Async scoring (background jobs)"]
        P2C["Kubernetes / managed cloud"]
        P2D["OAuth2 / mTLS"]
        P2E["ML-based rules, image analysis"]
    end

    P1A -.->|"evolves to"| P2A
    P1B -.-> P2B
    P1C -.-> P2C
    P1D -.-> P2D
    P1E -.-> P2E
```

**Rule of thumb:** If a feature doesn't directly contribute to the Confidence Score calculation or the Laravel integration, defer it to Phase 2.

---

### R7 — Trust Score Manipulation

**The risk:** Since trust levels are sent by the client ("Data on the Wire"), a compromised or malicious client could inflate scores.

**Mitigations:**

1. **Server-to-server only — enforced since Sprint 6.** Every data endpoint requires a valid project `X-API-Key`; unauthenticated requests are rejected with `401` before any handler runs. Winnow's API is never exposed to end users, so only the Laravel backend can submit a `user_context` at all. Residual key-management weaknesses are tracked separately as R12.
2. **Project scoping.** A key authenticates exactly one project and may only touch that project's submissions, so a compromised client cannot manipulate trust in another project's data.
3. **Audit trail.** Every submission stores the full `user_context` snapshot. Anomalies (e.g., trust level jumps) can be detected in post-hoc analysis.
4. **Trust Advisor cross-check (future).** Because Winnow retains the full `submissions` / `status_ledger` history, a future extension can derive independent reliability metrics (approval rate, streaks) and flag submissions whose wire `trust_level` diverges significantly from Winnow's observed history.
5. **Rate limiting (future).** Limit submissions per user per time window.

---

### R8 — Performance Bottleneck in Scoring

**The risk:** As the number of rules or the complexity of individual rules (e.g., ML inference) grows, synchronous scoring may become too slow for a good user experience.

**Current stance:** For the prototype with ~5 lightweight rules, synchronous scoring will complete in milliseconds. This is a non-issue for Phase 1. Both submission scoring and vote-triggered threshold evaluation complete synchronously, while outbound webhook delivery runs asynchronously via the outbox worker.

**Future mitigations (Phase 2):**

| Strategy | When to apply |
|---|---|
| **Async endpoints** | If p95 latency exceeds ~500ms. Accept with `202`, score in background, notify via webhook. |
| **Caching** | If the same payload is submitted multiple times (idempotency already handles this). |
| **Rule parallelism** | Run independent rules concurrently with `asyncio.gather`. |
| **Dedicated worker** | Offload heavy rules (ML) to a Celery/ARQ worker with a Redis queue. |

---

### R9 — Missing Finalization Signal

**The risk:** The client (Laravel) fails to send sufficient votes to reach the governance threshold. Without reaching the threshold, the submission remains `pending_review` indefinitely, and no terminal `trust_delta` is awarded.

**Impact:** The submitter never receives a `trust_delta` for that submission, and future history-based reliability metrics (approval rate, streaks) would remain incomplete.

**Mitigations:**

| Strategy | Detail |
|---|---|
| **Stale-submission monitoring (future)** | A background query (or scheduled task) identifies submissions that have been `pending_review` for longer than a configurable threshold (e.g., 7 days). These can be surfaced via a dashboard endpoint or logged as warnings. |
| **Client reminder** | `GET /api/v1/tasks/available` (and a future paginated `GET /api/v1/results?status=pending_review` dashboard endpoint) allows the client to surface outstanding submissions and prompt reviewers. |
| **Auto-expiry (future)** | After a configurable period, submissions could be auto-finalized with a "timed_out" status that carries no trust adjustment. This prevents metric pollution. |
| **Graceful degradation** | Missing finalizations only stall that single submission; other submissions and trust deltas are unaffected. |

---

### R10 — Governance Over-Centralisation

**The risk:** By making Winnow the authoritative Governance Engine (owning submission lifecycle, review requirements, and task eligibility), there is a risk of over-centralising workflow logic. If Winnow goes down or its governance rules don't fit a new project's needs, the client project may be blocked.

**Mitigations:**

| Strategy | Detail |
|---|---|
| **Project-configurable governance** | Each project registers its own `GovernancePolicy` per `EntityConfig` in the registry. New projects can define entirely different review tiers, trust thresholds, and role requirements. Winnow does not impose a one-size-fits-all workflow. |
| **Graceful degradation** | If Winnow is unavailable, the client can fall back to a "manual review all" mode (see R5). The `GET /tasks/available` endpoint is informational — the client can still render a basic review queue without it. |
| **Admin Override Capability** | Winnow enforces voting thresholds automatically. However, to prevent projects from getting stuck on edge cases, client admins can call `PATCH /api/v1/submissions/{id}/override` (recording an `is_override=True` power-vote) to force an immediate `approved`, `rejected`, or `voided` outcome regardless of the standard threshold. |
| **Clear ownership boundary** | Winnow owns the *validation process state* (scores, status, review requirements). Laravel owns the *domain data* (trees, users) and the *UI*. Neither crosses into the other's domain. |

---

### R11 — Dead-Letter Accumulation

**The risk:** The outbox worker moves an entry to `dead` once its attempt budget is exhausted (default 5 attempts across roughly 20 minutes of back-off). Dead entries are terminal: nothing retries them, and there is no drain, replay, or alerting pipeline. If the client's webhook endpoint is down for longer than the budget — a deploy window, an expired TLS certificate, a firewall change — every event enqueued during that window silently dead-letters. Winnow's ledger stays correct while the client's `trust_level` values quietly drift out of sync.

**Impact:** Silent divergence between Winnow's governance state and the client's domain state. Because the failure is asynchronous and logged rather than surfaced in any HTTP response, nobody notices until the data disagrees.

**Mitigations:**

| Strategy | Detail |
|---|---|
| **Structured error logging** | Every dead-lettering is logged at ERROR with `entry_id`, `attempts`, `max_attempts`, and the truncated `last_error`, as a JSON record suitable for a log aggregator alert. |
| **Durable evidence** | Dead entries are never deleted. `SELECT * FROM webhook_outbox WHERE status = 'dead'` is a complete, queryable backlog with the full payload intact — replay is always *possible*, just not yet automated. |
| **Generous, configurable budget** | `WEBHOOK_MAX_ATTEMPTS` (global) and `webhook_max_attempts` (per project) let a project with a fragile endpoint buy hours of tolerance without a code change. |
| **Crash recovery is separate** | Entries stranded by a *Winnow* crash are reclaimed and retried (§5b) — the budget is spent only on genuine client-side failures. |
| **Drain endpoint (deferred)** | An operator endpoint to list and re-queue dead entries (`dead → pending`) is the obvious next step, together with an alert on a non-zero dead count. Deliberately out of scope for Sprint 6. |

---

### R12 — API Key Lifecycle Gaps

**The risk:** Sprint 6.1 gives every project its own hashed key in the `projects` table, managed through the `winnow` CLI, which removes the shared-credential problem entirely. What remains are lifecycle gaps. Rotation is **instantaneous with no overlap window** — the moment `rotate-key` commits, the previous key returns 401, so an uncoordinated rotation is an outage for that client. There is no per-*user* authorization: any holder of a project key can call `PATCH /submissions/{id}/override` and force any of that project's submissions to a terminal state. Auto-provisioned keys, generated at first startup for convenience, are insecure until someone rotates them. And there is no key expiry, so a key issued once lives until explicitly replaced.

**Impact:** A leaked key grants full control over one project's governance state until it is rotated. The blast radius is bounded to that project by the scope checks (§0 of `03_api_contracts.md`) and by the `is_active` kill switch, but within that project the key is effectively an admin credential.

**Mitigations:**

| Strategy | Detail |
|---|---|
| **Never exposed to end users** | Winnow is server-to-server only. The key lives in the client backend's configuration and never reaches a browser or mobile client. See R7. |
| **Private network** | Winnow is not published to the public internet in the prototype topology; Caddy terminates TLS in front of it. |
| **Hashed at rest** | Only a SHA-256 digest is stored. A database dump, a backup, or a stray log line cannot yield a usable credential — even to an operator. |
| **Never in version control** | Keys are generated by the CLI into the database. No key literal exists in any source file or `.env` template. |
| **Per-project isolation** | A `UNIQUE` constraint on the digest means one key resolves to exactly one project, and scope checks stop a compromised key from reaching another project's submissions. |
| **Immediate revocation** | `winnow project rotate-key` and `winnow project disable` both take effect on the next request — credentials are read per request, not cached at startup. `disable` suspends access without touching submission history. |
| **Loud auto-provisioned keys** | A startup-generated key is flagged `auto_provisioned` in the database and warned about on every boot outside debug mode, so a convenience default cannot silently become a production credential. `rotate-key` clears the flag. |
| **Phase 2 path** | Overlapping key generations (accept both old and new during a rollout window) and key expiry dates; OAuth2 client credentials or mTLS. Per-user authorization for `/override` and `/withdraw` requires the client to forward an actor identity Winnow can verify. |

---

## Architectural Decision Log

| Decision | Rationale | Alternative Considered |
|---|---|---|
| Separate Pydantic schemas from SQLAlchemy models | Prevents DB schema changes from breaking the API contract and vice versa. | Single model for both (rejected: creates tight coupling). |
| `payload` as `dict[str, Any]` in envelope | Enables dynamic, project-agnostic payloads without generics or union types at the API boundary. | Discriminated union per project (rejected: not scalable to N projects). |
| Synchronous request/response for scoring | Simplest approach; adequate for the prototype's ~5 lightweight rules. | Event-driven (rejected for Phase 1: added complexity without benefit). |
| Code-based validation registry | Fast to implement, easy to debug, sufficient for a single-project prototype. | DB-backed config (planned for Phase 2). |
| Per-project API key in `projects` (`X-API-Key`) | **Sprint 6, revised in 6.1.** The key authenticates the calling *project* and is stored hashed in the database; every endpoint additionally checks the request stays inside that project's scope. See §0 of `03_api_contracts.md` and R12. | A single global key with no project binding (rejected: no tenant isolation). Keys on the in-memory registry entry (rejected in 6.1: two projects could not coexist, and it put a credential in source). Convention-based env vars per project (rejected: no rotation without a restart, and no home for other operational config). |
| Split configuration by kind — behaviour in code, credentials in the DB | Changing how submissions are *scored* is a judgement change and belongs in review and git history; rotating a key or suspending a client is an *operational* act that must not wait for a release. Keeps the registry secret-free and database-free. See ADR-DB-012. | Fully code-based config (rejected: no rotation without redeploy, secrets in source). Fully DB-backed registry incl. weights and tiers (rejected: loses type-checking, review, and testability of scoring logic). |
| Store API keys as plain SHA-256, not bcrypt/argon2 | A 256-bit CSPRNG key has nothing to brute-force, so a deliberately slow KDF buys no security while forcing a per-row scan on every authenticated request instead of an indexed lookup. Matches GitHub/Stripe-style token practice. | bcrypt/argon2 (rejected: O(n) authentication for zero benefit). Plaintext storage (rejected: a DB dump would yield usable credentials). |
| Resolve credentials per request rather than caching at startup | Makes rotation and suspension take effect immediately with no restart or cache invalidation, and avoids a scope mismatch between the session-scoped registry and the request-scoped database. Cost is one indexed lookup on a session the endpoint already holds. | Load credentials into the registry at boot (rejected: stale after rotation, and would force an async bootstrap). |
| Show API keys once, never again | The database stores only a digest, so the plaintext genuinely cannot be recovered — the guarantee is structural rather than a policy the CLI chooses to honour. `api_key_prefix` keeps keys identifiable in listings. | Reversible storage so `show-key` could print it (rejected: any read access to the DB would then yield every project's credentials). |
| UUID identity + mutable slug for `projects` | A project needs three identifiers because it has three jobs: an immutable UUID for `submissions` to reference, a stable-but-renamable slug for the wire and the code registry, and a display label. Pointing the FK at the UUID is what lets a project be renamed without `UPDATE`-ing an append-only table (Rule 10). See ADR-DB-012. | A plain string PK (rejected in 6.2: rename would mean rewriting submission rows). Splitting identity from config into two tables (rejected: a 1:1 join on every authenticated request for no benefit). |
| Table named `projects`, and `submissions.project_id` FK with `ON DELETE RESTRICT` | Rule 5 forbids duplicating data another system owns; no other system has the concept of "a project registered with Winnow", so there is nothing to drift against. `RESTRICT` encodes the rule that keeping the data means keeping the project. | `project_configs` (rejected in 6.2: the FK target is a project, not a config bundle). `CASCADE` (rejected: deleting a project would destroy audit history). `SET NULL` (rejected: unattributable submissions). |
| Consolidate migrations into one initial revision | Rule 10 governs submission data, not source code — migration files are code and may be refactored. Nothing was deployed, so the intermediate states never existed on any real database, and the chain was never faithful history anyway (the initial revision already folded Sprint 5's rewrite into itself). | Keeping a three-revision chain (rejected in 6.2: no operational gain, and it implied a development history it did not actually record). |
| Auth failures raise domain exceptions, not `HTTPException` | Keeps `401`/`403` inside the same RFC 7807 pipeline as every other error, so clients parse one error shape. Requires `APIKeyHeader(auto_error=False)`, since `auto_error=True` raises a raw `HTTPException` that would bypass the problem+json contract. | FastAPI's built-in `auto_error` (rejected: emits a bare `{"detail": ...}` body, breaking the documented contract). |
| In-process asyncio outbox worker | The database is already the queue and already transactional; a broker cannot join the ledger's transaction, so the outbox table would be needed regardless — leaving the broker as pure duplication. Avoids a second durable store and a second process type for volume far below where a broker pays for itself. Full ADR: `02_architecture_patterns.md` §5b. | Celery + Redis/RabbitMQ (rejected: dual-write problem remains, large operational surface); APScheduler, `pg_cron`, cron + management command (all rejected — see §5b). |
| Snapshot `target_url` onto each outbox row | Makes a row self-contained, so delivery never depends on live registry state and a config change cannot silently redirect an in-flight backlog. Consistent with every other snapshot in the schema. See ADR-DB-011. | Resolve the URL from the registry at delivery time (rejected: a project whose builder fails to import would strand its entire backlog; no audit trail of where events were actually sent). |
| Configured retry schedule list, not a formula | The documented back-off (30s → 1m → 2m → **5m** → **15m** → 1h) is deliberately not geometric, so a `base * factor ** n` formula would silently contradict the contract. One config value satisfies Rule 3 and is directly table-testable. | Exponential formula with a multiplier (rejected: contradicts the published schedule). |
| UUID primary keys everywhere | Consistent with the Laravel tree-app (which uses UUIDs) and avoids sequential ID leaks. | Auto-increment integers (rejected: inconsistent with client system). |
| Laravel owns trust, Winnow advises | Single source of truth avoids dual-write consistency issues. Trust Advisor returns deltas as recommendations. | Winnow owns trust (rejected: sync complexity, dual-write problem). |
| Finalization-based trust adjustment | Trust deltas are computed from ground-truth decisions, not preliminary scores. Ensures high-quality recommendations. | Trust adjustment at scoring time (rejected: based on unverified scores). |
| Immutable submission snapshots | Winnow stores point-in-time submissions, not mutable entities. Data corrections trigger new submissions. | Mutable submissions (rejected: audit trail integrity, data drift). |
| Winnow as Governance Authority | Winnow owns the validation workflow state (status, review requirements, task eligibility). Centralising governance saves each client project from re-implementing complex "who can review what" logic. | Client-side governance (rejected: duplicated logic, inconsistent enforcement across projects). |
| Server-Side Threshold Evaluation | Winnow tracks individual votes and auto-finalizes submissions once accumulated `role_configs` weights meet the threshold. | Client-side vote tallying with a single `PATCH /final-status` (rejected: leads to race conditions and forces clients to duplicate governance logic). |
| Domain exception hierarchy (`core/exceptions.py`) | Services raise `ProjectNotFoundError` / `NotImplementedYetError` instead of `fastapi.HTTPException`. The API layer translates these to RFC 7807 responses. Keeps the service layer fully decoupled from the HTTP transport — services remain testable without a running FastAPI app. | Services raise `HTTPException` directly (rejected: layer contamination, deferred imports, breaks RFC 7807 uniformity). |
| `python-json-logger` for structured logging | Industry-standard library that correctly reads `LogRecord.created` for timestamps and preserves all `extra` fields (e.g. `submission_id`, `project_id`). Replaces a custom formatter that had two silent bugs (wrong timestamp source, discarded extra fields). | Custom `_JsonFormatter` (rejected: incorrect timestamps, lost structured context). |
| `setup_logging()` called before `bootstrap()` in lifespan | Ensures all bootstrap warnings (skipped project builders, weight validation errors) are emitted as valid JSON records from the very first log line. Calling logging setup after bootstrap meant early records used Python's default plain-text format. | Logging configured after bootstrap (rejected: unparseable records in JSON log aggregators). |
| Health endpoint at `/api/v1/health` (canonical) + `/health` (alias) | Moves the versioned health endpoint inside the v1 router for future response schema versioning, while preserving the bare `/health` path as a permanent alias for Docker `HEALTHCHECK`, load balancers, and Kubernetes probes. Zero breaking changes. | Health at root `/health` only (rejected: no versioning path); health at `/api/v1/health` only (rejected: breaks all existing infrastructure healthcheck configs). |
| Dev venv at `/opt/venv` with named Docker volume | Moving the container venv outside the `/app` source tree eliminates the anonymous volume footgun where `docker compose down -v` was required after every dependency change. A named `dev_venv` volume survives `docker compose down` and is refreshed by `docker compose up --build`. | Anonymous volume at `/app/.venv` (rejected: stale env after dep changes, nuclear `down -v` required, destroys unrelated Caddy volumes). |
| `AwareDatetime` for all timestamp fields in schemas | Pydantic V2's `AwareDatetime` rejects naive datetimes (no timezone offset) at validation time, preventing silent downstream errors in timezone-aware comparisons and ISO-8601 serialisation. | Plain `datetime` (rejected: silently accepts naive datetimes, produces incorrect timestamps in UTC comparisons). |

---

## Questions & Assumptions

1. **Network topology:** Assumed that Laravel and Winnow run on the same Docker network (or can reach each other over a private network). No public internet exposure of Winnow's API is needed for the prototype.

2. **Data retention:** How long should Winnow keep submission records? Assumed indefinitely for the prototype; a retention policy should be defined for production.

3. **Concurrent submissions:** Assumed low concurrency for the prototype (< 10 req/s). No special locking or queue mechanisms needed. Connection pooling via `asyncpg` is sufficient.

4. **Error recovery:** If scoring fails mid-pipeline (e.g., a rule throws an exception), the submission should be persisted with status `error` and an error message, rather than returning a 500 to the client. This allows retry/debug without data loss.

5. **Backward compatibility:** When new rules are added to an existing project, old submissions (scored without those rules) are not re-scored automatically. This is acceptable for the prototype.

6. **Finalization coverage:** For the prototype, it is assumed that most submissions will eventually receive sufficient reviewer votes. The Trust Advisor's quality depends on finalization coverage — projects with low voting rates will have less reliable trust recommendations. See R9.

7. **Governance enforcement:** Winnow enforces the configured role thresholds server-side via the `POST /api/v1/submissions/{id}/votes` endpoint. A submission is only auto-finalized when the accumulated weight of eligible votes meets the `threshold_score`. For flexibility, admin roles can cast votes with `is_override=True` to force an immediate outcome, ensuring edge cases aren't blocked.

8. **Task query trust integrity:** ✅ **Mitigated (Sprint 6).** The `GET /tasks/available` endpoint accepts `user_trust` and `user_role` as query parameters (sent by the client), so the same manipulation risk as R7 applies in principle. The endpoint now requires a valid project API key and rejects any `project_id` outside that key's scope, so only the trusted client backend can reach it and only for its own data. End users never call Winnow directly. Residual key-management weaknesses: R12.