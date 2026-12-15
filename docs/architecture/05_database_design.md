# 05 — Database Design

> **Sprint 5 (Lifecycle Ledger)**: Complete architectural rewrite. See [sprint_5_report.md](../sprints/sprint_5_0_report.md) for the change narrative.
> **Sprint 6 (Delivery Worker)**: Added `webhook_outbox.target_url` — see [ADR-DB-011](#adr-db-011-outbox-target-url-snapshot--claim-protocol) and [sprint_6_report.md](../sprints/sprint_6_report.md).
> **Sprint 6.1 / 6.2 (Projects)**: Added the `projects` table, then gave it a UUID identity with a foreign key from `submissions` — see [ADR-DB-012](#adr-db-012-code-vs-database-configuration-split), [sprint_6_1_report.md](../sprints/sprint_6_1_report.md), and [sprint_6_2_report.md](../sprints/sprint_6_2_report.md).

## Migrations

Alembic currently has a single revision:

| Revision | Down revision | Summary |
|---|---|---|
| `a1b2c3d4e5f6` | *(base)* | Complete schema — Sprints 5, 6, and 6.1/6.2 consolidated |

Run with `uv run alembic upgrade head` (config: `app/db/migrations/alembic.ini`, env var `ALEMBIC_CONFIG`).

**The chain was consolidated into a single revision in Sprint 6.2.** Nothing had been deployed, so the intermediate states never existed on any real database — and the chain was never a faithful development history in any case: `a1b2c3d4e5f6` already folded Sprint 5's in-place rewrite into itself. Rule 10's append-only discipline governs *submission data*, not source code; migration files are code and may be refactored. The next schema change starts a real chain from here.

---

## Design Philosophy

### 100% Immutability Principle

Every table in Winnow is **strictly append-only**. Once a row is written it is never `UPDATE`d. This applies to:

- `submissions` — root audit log, written once on POST
- `submission_user_snapshots` — user state at submission time, written once
- `scoring_snapshots` — technical analysis, written once per scoring event
- `status_ledger` — lifecycle events, only new rows are ever inserted
- `submission_votes` — voting log, only new rows are ever inserted

Two tables are exempt, both **operational state rather than domain data or audit trail**:

- `webhook_outbox` — transitions through delivery states (`pending → processing → delivered / failed → dead`), a controlled state machine.
- `projects` — rotating an API key, renaming a project, re-pointing a webhook, or suspending one are configuration changes. Preserving superseded credentials would be a liability, not a record.

Neither is part of the append-only lineage. `submissions.project_id` *is* a foreign key to `projects.id` (`ON DELETE RESTRICT`), but it references the **immutable UUID** — so a project's mutable fields, including its slug, can change freely without any write to the ledger. Deleting a project while its submissions exist is refused outright.

### Backward-Chaining Supersession

State transitions use a **backward pointer** pattern rather than updating old rows. Every new `status_ledger` row carries a `supersedes` FK pointing to the entry it replaces. Old entries are never touched. The active state for a submission is always the row with the highest `created_at` for that `submission_id`.

This enables:
- Full, reconstructable lifecycle history via the `supersedes` chain.
- Correct trust delta calculation via `WITH RECURSIVE` CTE traversal.
- Zero-risk admin overrides — old state is always preserved.

---

## Tables

### `projects` (Identity, Credentials & Operational Config)

Holds what a project needs to *exist and operate* — its identity, API key, callback URL, and active flag — while its *behaviour* (payload schema, scoring rules, governance tiers) stays in code (ADR-DB-012).

| Column | Type | Notes |
|---|---|---|
| `id` | UUID **PK** | Immutable internal identity. What `submissions.project_id` references |
| `slug` | Text NOT NULL **UNIQUE** | Stable public identifier, e.g. `tree-app`. Sent as `metadata.project_slug`, keys the code registry. **Mutable** — this is what a rename changes |
| `display_name` | Text NOT NULL | A label for humans. Never an identifier |
| `description` | Text | Operator-facing |
| `contact_email` | Text | Operator-facing |
| `api_key_hash` | Text NOT NULL **UNIQUE** | SHA-256 hex digest. The UNIQUE index *is* the collision guard |
| `api_key_prefix` | Text NOT NULL | First 12 chars, e.g. `wnw_xY3kQ2mP` — identifies a key without revealing it |
| `api_key_created_at` | TIMESTAMPTZ NOT NULL | Rotation audit |
| `is_active` | Boolean NOT NULL | `false` → `403 project-disabled`; history untouched |
| `webhook_url` | Text | NULL = no callbacks configured; the outbox enqueue is skipped entirely |
| `webhook_max_attempts` | Integer | NULL → `settings.WEBHOOK_MAX_ATTEMPTS` |
| `auto_provisioned` | Boolean NOT NULL | Startup-generated key; warned about until rotated |
| `created_at` / `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

**Constraints**: `ck_projects_slug_format` enforces the slug grammar (`^[a-z][a-z0-9]*(-[a-z0-9]+)*$`, 2–63 chars) at the database level. The Python-keyword guard is necessarily application-level — SQL cannot know what a Python keyword is. See `app/core/slug.py`.

**Three identifiers, deliberately distinct.** The UUID is internal and immutable; the slug is public and mutable; the display name is a label. Conflating any two of them breaks something: a mutable wire identifier breaks clients, an immutable slug makes rename impossible, and a display name is neither unique nor URL-safe.

Keys are **never stored in plaintext**. Authentication hashes the presented key and looks up the digest — one indexed lookup per request, on the session the endpoint already holds. Reading per request rather than caching at startup is what makes rotation and suspension take effect without a restart.

`submissions.project_id` is a foreign key to `projects.id` with **`ON DELETE RESTRICT`**: a project cannot be deleted while its submissions exist. Keeping the data means keeping the project it belongs to.

Managed with `uv run winnow project ...` (create, list, show, rotate-key, enable, disable, scaffold).

---

### `submissions` (Root Anchor)

The strictly write-once audit log. Contains only the identity anchor and immutable raw payload.

| Column | Type | Notes |
|---|---|---|
| `submission_id` | UUID PK | Client-supplied natural key (idempotency) |
| `project_id` | UUID FK → `projects.id` | Indexed; `ON DELETE RESTRICT` |
| `entity_type` | Text | Validated against `ProjectRegistryEntry.entities` keys in registry |
| `entity_id` | UUID | Identity triplet |
| `measurement_id` | UUID | Identity triplet |
| `user_id` | UUID | Indexed; FK to client system (no JOIN in Winnow) |
| `raw_payload` | JSONB | Immutable domain data snapshot |
| `created_at` | TIMESTAMPTZ | Via `TimestampMixin` |
| `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

**Indexes**: `ix_submissions_project_id`, `ix_submissions_user_id`, composite `ix_submissions_triplet (project_id, entity_id, measurement_id)`, composite `ix_submissions_project_user (project_id, user_id)`.

---

### `submission_user_snapshots` (User State Snapshot — 1:1)

Captures the submitting user's identity and computed stats at the exact moment of submission. Written once alongside `submissions`. Never updated.

| Column | Type | Notes |
|---|---|---|
| `submission_id` | UUID PK + FK → `submissions` | Enforces strict 1:1 |
| `user_id` | UUID | Indexed |
| `role` | Text | Role at submission time |
| `trust_level` | Integer | Trust at submission time |
| `username` | Text | Nullable |
| `total_submissions` | Integer | Calculated by Winnow at creation time (see below) |
| `user_account_created_at` | TIMESTAMPTZ | Sourced from client payload |
| `user_account_updated_at` | TIMESTAMPTZ | Sourced from client payload |
| `custom_data` | JSONB | Project-specific user metadata |
| `created_at` | TIMESTAMPTZ | Via `TimestampMixin` |
| `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

**`total_submissions` calculation**: Count of active chains for the user at the time of this submission — excludes chains voided with `supersede_reason IN ('edited', 'deleted')`. Calculated once, stored as a static integer.

---

### `scoring_snapshots` (Technical Analysis — 1:N)

Static scoring output written once per scoring event. The 1:N relationship (not 1:1) supports **Case G (Re-Scoring)** — a re-score event creates a new snapshot without modifying the original.

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | Server-generated |
| `submission_id` | UUID FK → `submissions` | Not unique — 1:N for re-scoring |
| `confidence_score` | Float | `CHECK (0 ≤ x ≤ 100)` |
| `breakdown` | JSONB | Per-rule contributions |
| `required_validations` | JSONB | Full governance snapshot (role_configs, thresholds) |
| `thresholds` | JSONB | Advisory routing thresholds |
| `created_at` | TIMESTAMPTZ | Via `TimestampMixin` |
| `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

**Indexes**: `ix_scoring_snapshots_submission_id`, `ix_scoring_snapshots_confidence_score`, composite `(submission_id, created_at DESC)` for latest-snapshot lookups.

---

### `status_ledger` (Lifecycle Log — Append-Only)

The authoritative, append-only record of every lifecycle state transition. Every state change is a new INSERT. Nothing is ever updated. This is the **Single Source of Truth** for submission status.

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | Server-generated |
| `submission_id` | UUID FK → `submissions` | Indexed |
| `scoring_snapshot_id` | UUID FK → `scoring_snapshots` | Links state to the analysis |
| `status` | Text | `CHECK IN ('pending_review', 'approved', 'rejected', 'voided')` |
| `trust_delta` | Integer | Incremental trust change (may be negative) |
| `supersedes` | UUID FK → `status_ledger.id` (self-ref, `use_alter=True`) | Backward pointer; NULL = first in chain |
| `supersede_reason` | Text | `CHECK` (see below); NULL = initial entry |
| `created_at` | TIMESTAMPTZ | Primary ordering key |
| `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

**Valid `supersede_reason` values**: `NULL` (initial), `edited`, `reclassified`, `deleted`, `voting_concluded`, `auto_approve`, `auto_reject`, `admin_overwrite`, `re-scored`.

**Active-state resolution**: The active entry for a submission is the row with the **highest `created_at`** for that `submission_id`. Its `id` will not appear in any other row's `supersedes` column.

**Indexes**: `ix_status_ledger_submission_id`, `ix_status_ledger_status`, composite `(submission_id, created_at DESC)` for O(log N) active-state resolution.

---

### `submission_votes` (Voting Log — Append-Only)

Fully append-only. No UNIQUE constraint on `(submission_id, user_id)`. When a reviewer changes their vote they insert a new row. The `VotingService` resolves the "active" vote as the latest row by `created_at` per `(submission_id, user_id)`.

> **Why `submission_votes` intentionally omits a `supersedes` FK chain:** Unlike `status_ledger` — which must bridge across *different* `submission_id`s on edits/reclassifications, compute reversible `WITH RECURSIVE` trust deltas, and record causal `supersede_reason`s — votes are always scoped to a single `(submission_id, user_id)` pair with pure latest-wins semantics and no cross-vote delta math. Adding a self-FK would introduce extra lookup/locking surface without domain value while `created_at` already preserves the complete append-only audit trail.

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | |
| `submission_id` | UUID FK → `submissions` | Indexed |
| `user_id` | UUID | |
| `vote` | Text | `CHECK (vote IN ('approve','reject') OR (is_override=true AND vote='voided'))` |
| `is_override` | Boolean | `True` = Admin Override (bypasses normal logic) |
| `user_trust_level` | Integer | Snapshotted at cast time |
| `user_role` | Text | Snapshotted at cast time |
| `note` | Text | Nullable |
| `created_at` | TIMESTAMPTZ | Via `TimestampMixin` |
| `updated_at` | TIMESTAMPTZ | Via `TimestampMixin` |

---

### `webhook_outbox` (Transactional Outbox)

Every `status_ledger` INSERT triggers a corresponding `webhook_outbox` INSERT in the same transaction (Transactional Outbox pattern — Rule 11). The background worker (`app/workers/outbox_worker.py`) delivers these to the **snapshotted** `target_url` — never to a value looked up from `projects` at delivery time (see ADR-DB-011).

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | Also sent as the `X-Winnow-Delivery` header |
| `submission_id` | UUID FK → `submissions` | |
| `event_type` | Text | e.g. `submission.created`, `submission.approved` |
| `payload` | JSONB | `StatusLedgerWebhookPayload` serialised (incl. `user_id`, `trust_delta`) |
| `target_url` | Text NOT NULL | Snapshot of `projects.webhook_url` at enqueue time (ADR-DB-011) |
| `status` | Text | `CHECK IN ('pending','processing','delivered','failed','dead')` |
| `attempts` | Integer | Delivery attempt count; incremented at **claim** time |
| `max_attempts` | Integer | Snapshotted from `projects.webhook_max_attempts`, falling back to `settings.WEBHOOK_MAX_ATTEMPTS`; transition to `dead` on exhaustion |
| `next_retry_at` | TIMESTAMPTZ | Back-off timestamp for retries |
| `last_error` | Text | Last delivery error, truncated to `WEBHOOK_LAST_ERROR_MAX_CHARS` |
| `created_at` | TIMESTAMPTZ | Claim ordering key (oldest first) |
| `updated_at` | TIMESTAMPTZ | Drives stale-`processing` reclaim |

**Indexes**: `ix_webhook_outbox_submission_id`, composite `ix_webhook_outbox_status_retry (status, next_retry_at)` covering the claim query.

Delivery mechanics — state machine, retry schedule, and the ADR for the in-process worker — are documented in [02_architecture_patterns.md §5b](02_architecture_patterns.md).

---

## Trust Delta Algorithm

Every `status_ledger` row stores `trust_delta` — the **incremental** change needed to reach the target trust level. This enables full reversal without a separate audit table.

**Formula**: `trust_delta = target_trust(new_status) − SUM(all prior trust_deltas in lineage)`

The lineage sum is computed via a `WITH RECURSIVE` CTE traversing the `supersedes` chain — O(chain depth), single DB round-trip.

**Example (two-chain edit)**:

| Entry | Chain | Status | Lineage SUM before | trust_delta |
|---|---|---|---|---|
| L1 | A | `pending_review` | 0 | **0** |
| L2 | A | `approved` | 0 | **+10** |
| L3 | B | `pending_review` (edit) | 10 | **−10** |
| L4 | B | `approved` | 0 | **+10** |

Net trust after full approval of Chain B = **+10** ✅

---

## Advanced Governance Model

The `required_validations` JSONB snapshot (stored on `scoring_snapshots`) contains the full governance configuration at scoring time:

```json
{
  "threshold_score": 2,
  "role_configs": {
    "expert":  {"weight": 2, "min_trust": 0},
    "citizen": {"weight": 1, "min_trust": 50}
  },
  "default_config": {"weight": 1, "min_trust": 50},
  "blocked_roles": ["guest", "banned"],
  "review_tier": "community_review"
}
```

**Eligibility evaluation order** (in `GovernancePolicy.get_vote_weight`):
1. If role in `blocked_roles` → raise `NotEligibleError` (absolute, no fallback).
2. Lookup `cfg = role_configs.get(role, default_config)`.
3. If `trust_level < cfg.min_trust` → raise `NotEligibleError`.
4. If `cfg.weight == 0` → raise `NotEligibleError`.
5. Return `cfg.weight`.

---

## Performance Notes

- All "latest state" lookups use the composite index `(submission_id, created_at DESC)` — O(log N).
- The `WITH RECURSIVE` CTE for trust delta traversal is O(chain depth) in a single round-trip.
- `total_submissions` is a static snapshot integer (calculated once at creation) — not a live query.
- `SELECT … FOR UPDATE` on the latest `status_ledger` row serialises concurrent vote finalization and ledger appends (ADR-DB-004).
- The outbox claim query (`status IN ('pending','failed')` + `next_retry_at` predicate, `ORDER BY created_at`, `LIMIT`) is fully covered by `ix_webhook_outbox_status_retry`, and adds `FOR UPDATE SKIP LOCKED` on PostgreSQL so replicated workers partition the backlog rather than contending on it.

---

## ADR-DB-004: Row-Level Locking for Ledger Appends

The `VotingService` and `ScoringService` both lock the latest `status_ledger` row using `SELECT … FOR UPDATE` before computing trust deltas or finalizing state. This prevents double-trust-award in concurrent scenarios. SQLite (test environment) ignores `FOR UPDATE` — table-level write serialisation provides equivalent safety.

---

## ADR-DB-011: Outbox Target URL Snapshot & Claim Protocol

> **Status:** Accepted (Sprint 6)
> *Numbering continues at 011 because ADR-DB-001…010 are still cited by earlier sprint reports and by live docstrings (`webhook_outbox.py` cites ADR-DB-006, `submission.py` cites ADR-DB-001/003), even though the Sprint 5 rewrite of this document retained only ADR-DB-004.*

**Context.** Until Sprint 6 the delivery destination lived only in the in-memory project registry. `attempt_delivery` tried to read it from a `_webhook_url` key inside the JSON payload that nothing ever wrote, so every delivery attempt immediately dead-lettered. Fixing it required deciding *where the destination lives*.

**Decision.** Snapshot the destination onto the row as `target_url` at enqueue time, and claim rows explicitly before delivering them.

**Alternative considered — resolve the URL at delivery time** via `registry.get_config(payload["project_id"]).webhook_url`. Rejected because:

1. It breaks the row's self-containment, which the model docstring already asserts and on which the rest of the schema is built (`scoring_snapshots.thresholds`, `submission_user_snapshots`, and every other decision in this system is frozen at decision time).
2. Re-pointing a project's `webhook_url` would silently redirect an in-flight backlog, with no audit trail of where events were actually sent.
3. `bootstrap()` deliberately swallows broken project modules, so a single bad project file would strand that project's entire delivery backlog behind a `ProjectNotFoundError`.

**Nullability.** The column is `NOT NULL`. An outbox entry with no destination is undeliverable by definition, so the invariant belongs in the schema rather than in a defensive runtime branch that could only ever dead-letter the row. A nullable column was considered, to accommodate rows written before this migration; it was rejected because the delivery pipeline had never run against a deployed database, so no such rows exist. `ALTER TABLE … ADD COLUMN NOT NULL` without a default therefore succeeds against the empty table. Had real rows existed, the honest upgrade would have been add-nullable → backfill → set-not-null, since a project's `webhook_url` may have changed since enqueue and inventing a value would defeat the guarantee the column exists to provide.

**Claim protocol.** `attempts` is incremented when a row is claimed, not after the HTTP response is known. A process killed mid-POST therefore leaves a `processing` row whose attempt is already counted; the stale-reclaimer transitions exhausted rows (`attempts >= max_attempts`) directly to `dead` and requeues remaining-budget rows as `failed`, so a poisoned endpoint can never exceed `max_attempts`. Claimed payloads are materialized into plain in-memory targets and the claim transaction commits before any network I/O, so no database transaction is ever held open across an HTTP call.

**Consequences.** Delivery is independent of registry state and of config changes. Delivery is at-least-once: a crash between a 2xx response and the commit re-delivers, and clients deduplicate on `event_id`.

*See also: [02_architecture_patterns.md §5b](02_architecture_patterns.md), [04_risk_analysis.md](04_risk_analysis.md)*

---

## ADR-DB-012: Code vs. Database Configuration Split

> **Status:** Accepted (Sprint 6.1)

**Context.** Sprint 6 put `api_key` on the in-memory `ProjectRegistryEntry`, sourced from a single global `API_KEY` setting. With two projects both builders returned the same key, the registry's collision guard rejected the second, and `bootstrap()` skipped it with a misleading warning — a silent failure that left the project unreachable while `/health` still reported success. It also broke the standing promise that adding a project is a one-file change, since a second project would have needed a new field in `Settings`.

**Decision.** Split a project's configuration by *kind*, not by convenience:

| Concern | Home | Why |
|---|---|---|
| Payload schema, `ScoringRule`s and weights, thresholds, `GovernanceTier`s | **Code** (`ProjectBuilder`) | Type-checked, diffable, reviewable in a pull request, and testable without a database. Changing how submissions are *scored* should be a code review. |
| Identity (UUID, slug), API key, webhook URL, attempt budget, active flag, descriptive metadata | **Database** (`projects`) | Must change without a redeploy — rotating a leaked key or suspending a misbehaving client is an operational act, not a release. |

**Credentials are resolved per request, not loaded at startup.** The registry stays purely behavioural and needs no database access; rotation and suspension take effect immediately; and the test suite's function-scoped database does not collide with the session-scoped registry.

**Keys are stored as plain SHA-256, not bcrypt or argon2.** Those algorithms are deliberately slow because human-chosen passwords have little entropy and must resist offline guessing. An API key here is 256 bits from a CSPRNG — there is nothing to guess, so a slow KDF buys no security while destroying the indexed O(1) lookup by forcing a per-row scan on every authenticated request. This is the same reasoning behind GitHub- and Stripe-style tokens.

### Why a UUID primary key with a separate slug?

> **Reversal, recorded.** An earlier revision of this ADR argued for a plain string primary key and dismissed the rename benefit as "illusory, since `submissions` stores the slug as a historical snapshot". That reasoning was sound *only under its own premise* — that submissions keep storing the slug. Once the foreign key stores the **UUID** instead, rename becomes genuinely achievable, and the argument collapses. The decision was revisited and reversed rather than quietly rewritten.

A project has three identifiers because it has three distinct jobs to do, and no single column can do all three:

| | Type | Mutable | On the wire | Referenced by |
|---|---|---|---|---|
| `id` | UUID | no | never | `submissions.project_id` |
| `slug` | text | **yes** | yes, as `project_slug` | the code registry, clients |
| `display_name` | text | yes | no | nothing — it is a label |

**Why the FK targets the UUID, not the slug.** Two requirements drove this:

1. **Projects must be non-deletable while their data exists.** `ON DELETE RESTRICT` on `submissions.project_id` enforces exactly that: keeping the submissions means keeping the project. Since Sprint 6.1 a submission could not even be created without a project row (authentication requires one), so the foreign key encodes an invariant that already held at runtime — it simply was not expressed in the schema.
2. **Projects must be renamable.** With a string key, renaming would require `UPDATE submissions SET project_id = …` across an append-only table — a direct Rule 10 violation. Pointing the FK at an immutable UUID makes a rename a single-row update to `projects.slug`, leaving every historical submission correctly attributed and the ledger untouched.

**Why `slug` is not merely decorative.** It is the value clients put in their configuration, the key the code registry resolves (`registry.get_config(slug)`), and the identifier in logs. It must be stable, readable, and URL-safe — which is why the display name cannot serve as the wire identifier, and why the UUID cannot either.

**The cost, accepted.** Interpreting a submission now requires a join: `submissions.project_id → projects.slug`. That is one indexed primary-key lookup, and the `RESTRICT` foreign key guarantees the target row still exists — so the audit log can always be resolved, which was the concern that originally argued against the UUID.

### Why `projects`, not `project_configs`?

> **Also reversed.** The earlier revision argued that `projects` "reads as a domain-entity table, which Rule 5 forbids". That applied Rule 5 one level too high.

Rule 5 exists to prevent **dual write and drift**. If Winnow kept a `users` table it would have to stay in sync with the client's, and the two would diverge. So the real test is not *"is this a noun?"* but:

> **Does another system also claim ownership of this record?**

- `trees`, `users` → the client system owns them. A copy in Winnow drifts. **Forbidden.**
- `projects` → **no other system has this concept.** The client has no notion of "a project registered with Winnow"; it stores a slug and a key, which is a *reference to* this row, not a copy of it. There is nothing to drift against.

Winnow is a framework that *interacts with projects*, so at the project level it necessarily sits on both sides of the relationship. That is the boundary itself, not a leak in it — and the table name should say what the table holds. Since `submissions` references a *project*, not a configuration bundle, `projects` is the honest name for the foreign-key target.

*Considered and rejected:* splitting into `projects` (identity) + `project_configs` (settings). Justified only by config versioning or a 1:N relationship, neither of which is wanted; a 1:1 split would cost a join on every authenticated request for no benefit, and the dividing line is genuinely unclear (is `is_active` identity or config?). Going from one table to two later is a far easier migration than the reverse.

**Consequences.**

- The full key exists only at the moment it is generated. `show` and `list` print `api_key_prefix`; recovery is impossible, and the remedy for a lost key is rotation.
- A project is only fully usable when *both* halves exist. `winnow project list` flags either half missing (`missing builder`, or an orphan-config warning), and startup auto-provisions a missing row so a fresh clone works immediately.
- Operational fields (metadata, `webhook_url` including clearing back to `NULL` via `--clear-webhook-url`, `webhook_max_attempts`) are administered via `winnow project update`. Renaming via `winnow project rename` updates only the database row — never source files — and warns if the old `ProjectBuilder.slug` is still registered in code so startup auto-provisioning does not silently recreate a duplicate row.
- Rotation has no overlap window — the old key dies instantly (risk **R12**).
- Behaviour changes still require a deploy. That is deliberate: a scoring weight is not an operational knob.