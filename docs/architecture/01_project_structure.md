# 01 — Project Structure

> **Winnow** — QA framework for user submitted data in citizen science projects

This document defines the target directory layout for the FastAPI microservice. The structure follows **Clean Architecture** principles: dependencies point inward, and every layer has a single, well-defined responsibility.

**Terminology convention:** In Winnow, *"Validation"* refers exclusively to **Stage 1** — structural and technical checks enforced by Pydantic schemas (types, ranges, required fields). *"Scoring"* refers to **Stage 2** (Confidence Score calculation). *"Governance"* implements **Stage 3** (*Rollenbasierte Validierung* in `docs/typ/design_trees.typ`) — elevated into an authoritative workflow engine that owns submission lifecycle state, determines review requirements, collects votes, and orchestrates task eligibility. *"Trust Evaluation & Advisory"* refers to **Stage 4** — using the client-provided trust level as a scoring input (Tₙ) and computing an incremental `trust_delta` recommendation upon finalization. (Stage 5 *Community-Reporting* is intentionally deferred — see [`06_design_vs_implementation.md`](06_design_vs_implementation.md).) The directory layout below reflects this separation.

### Domain Ownership Principle

| Concern | Owner | Rationale |
|---|---|---|
| **Domain Data** (trees, species, measurements, photos) | Laravel (client) | The client project owns its entities and business objects. |
| **Validation Process State** (submission status, review requirements, task eligibility) | **Winnow** | Winnow is the single source of truth for the QA workflow. The client renders whatever Winnow permits. |
| **User Identity & Trust Level** | Laravel (client) | The client owns users and their trust. Winnow receives trust on the wire and returns advisory deltas. |
| **Scoring Results & Audit Trail** | **Winnow** | Immutable submission snapshots, scores, and finalization history. |

---

## Directory Tree

```text
winnow/
│
├── app/                            # ← Application root (Python package)
│   ├── __init__.py
│   ├── main.py                     # FastAPI application factory & lifespan
│   ├── bootstrap.py                # Startup bootstrap — fault-tolerant auto-discovery of ProjectBuilders
│   │
│   ├── api/                        # Presentation layer — HTTP interface
│   │   ├── __init__.py
│   │   ├── deps.py                 # Shared FastAPI dependencies (get_db, get_registry,
│   │   │                           #   require_project, require_submission_scope)
│   │   ├── errors.py               # RFC 9457 Problem Details exception handlers
│   │   └── v1/                     # API version namespace
│   │       ├── __init__.py
│   │       ├── router.py           # Aggregated APIRouter for v1
│   │       ├── submissions.py      # POST  /submissions, PATCH /withdraw, PATCH /override
│   │       ├── tasks.py            # GET   /tasks/available           — query reviewable submissions (governance)
│   │       ├── voting.py           # POST  /submissions/{id}/votes    — Governance Engine threshold evaluation
│   │       ├── results.py          # GET   /results/{submission_id}   — query scoring outcome
│   │       └── health.py           # GET /api/v1/health (canonical) + GET /health (infra alias)
│   │
│   ├── schemas/                    # Pydantic V2 models — API contracts & Stage 1 validation
│   │   ├── __init__.py
│   │   ├── envelope.py             # SubmissionEnvelope, SubmissionMetadata, UserContext, generic payload wrapper
│   │   ├── results.py              # ScoringResultResponse, RuleBreakdown, RequiredValidations, ThresholdConfig
│   │   ├── errors.py               # ProblemDetail schema (RFC 9457)
│   │   ├── voting.py               # VoteRequest, VoteResponse, ActiveVoteItem
│   │   ├── tasks.py                # TaskItem, TaskListResponse (governance-filtered queue)
│   │   ├── webhooks.py             # StatusLedgerWebhookPayload — outbound event body
│   │   └── projects/               # Project-specific payload schemas (Stage 1 validation)
│   │       ├── __init__.py
│   │       └── trees.py            # TreeBasePayload + TreePayload — enforces completeness, types & ranges
│   │                               #   via Pydantic Field constraints (e.g. height > 0,
│   │                               #   le=150, required photos ≥ 2, lat/lon bounds, etc.)
│   │
│   ├── models/                     # SQLAlchemy 2.0 ORM models — database layer
│   │   ├── __init__.py
│   │   ├── base.py                 # Declarative base, common mixins (UUID pk, timestamps)
│   │   ├── submission.py           # Root anchor (stores envelope + raw payload as JSONB)
│   │   ├── submission_user_snapshot.py # Snapshot of user state (role, trust) at submission time
│   │   ├── scoring_snapshot.py     # Technical analysis output (1:N for re-scoring)
│   │   ├── status_ledger.py        # Append-only SSOT for submission status and trust deltas
│   │   ├── submission_vote.py      # Reviewer votes for threshold evaluation
│   │   ├── project.py              # Project — UUID id, slug, hashed API key, webhook URL, is_active
│   │   └── webhook_outbox.py       # Transactional Outbox for async notifications
│   │
│   ├── services/                   # Business / application logic (use cases)
│   │   ├── __init__.py
│   │   ├── scoring_service.py      # Orchestrates Stage 1 → Stage 2 → Stage 3/4 pipeline
│   │   ├── submission_service.py   # Thin coordinator. Receives envelope and delegates to scoring_service for atomic scoring and persistence.
│   │   ├── governance_service.py   # Task orchestration — determines review requirements & eligible reviewers
│   │   ├── voting_service.py       # Manages vote casting, eligibility (incl. self-vote guard), and threshold evaluation
│   │   ├── project_service.py      # Project credentials & operational config (keys, webhook URL)
│   │   └── webhook_service.py      # Outbox state machine: enqueue, claim, deliver, reclaim (no loop)
│   │
│   ├── workers/                    # Background loops running outside the request cycle
│   │   ├── __init__.py
│   │   └── outbox_worker.py        # OutboxWorker — polls webhook_outbox, owns sessions + HTTP client
│   │
│   ├── cli/                        # `winnow` operator CLI (typer) — third entry point
│   │   ├── __init__.py
│   │   ├── main.py                 # project create/update/rename/list/show/rotate-key/enable/disable/scaffold
│   │   ├── scaffold.py             # Generates a new project's code files (single or multi-entity)
│   │   └── templates.py            # Code templates for scaffolding
│   │
│   ├── registry/                   # Top-level registry domain — wires schemas, scoring & governance
│   │   ├── __init__.py             # Re-exports: EntityConfig, ProjectRegistryEntry, ProjectBuilder, registry
│   │   ├── base.py                 # ProjectBuilder ABC — interface every project must implement
│   │   ├── manager.py              # Registry singleton + EntityConfig & ProjectRegistryEntry dataclasses
│   │   └── projects/               # One ProjectBuilder subclass per registered project
│   │       ├── __init__.py
│   │       └── trees.py            # TreeProjectBuilder — composer for tree-app (schemas+rules+governance)
│   │
│   ├── scoring/                    # Domain layer — pure scoring rules only (no registry knowledge)
│   │   ├── __init__.py
│   │   ├── base.py                 # Abstract base: ScoringRule protocol / ABC
│   │   ├── pipeline.py             # ScoringPipeline — iterates rules, aggregates weighted scores
│   │   ├── common/                 # Generic scoring rules reusable across all projects
│   │   │   ├── __init__.py
│   │   │   ├── trust_level.py      # Tₙ — User trust-level scoring factor (Stage 4 input)
│   │   │   └── trust_advisor.py    # Trust Advisor — config & domain model for Stage 4 output deltas
│   │   └── projects/               # Project-specific scoring rule sets
│   │       ├── __init__.py
│   │       └── trees/              # Scoring rules for the tree-tracking project
│   │           ├── __init__.py
│   │           ├── height_factor.py        # Hₙ — height normalisation
│   │           ├── distance_factor.py      # Aₙ — measured vs. estimated step length
│   │           ├── plausibility_factor.py  # Pₙ — species-typical deviation
│   │           └── comment_factor.py       # Kₙ — comment-based penalty
│   │
│   ├── governance/                 # Governance layer — workflow orchestration (Stage 3 authority)
│   │   ├── __init__.py
│   │   └── base.py                 # GovernanceTier + GovernancePolicy — project-agnostic engine
│   │                               #   driven entirely by injected tier config (Sprint 5.1: the
│   │                               #   per-project subclasses under projects/ were deleted)
│   │
│   ├── db/                         # Database infrastructure
│   │   ├── __init__.py
│   │   ├── session.py              # Async engine, sessionmaker (asyncpg), get_db & session_scope()
│   │   └── migrations/             # Alembic migrations root
│   │       ├── env.py
│   │       ├── alembic.ini
│   │       └── versions/           # One consolidated baseline revision: a1b2c3d4e5f6
│   │
│   ├── core/                       # Cross-cutting application configuration
│   │   ├── __init__.py
│   │   ├── config.py               # Pydantic Settings (DATABASE_URL, DEBUG, PROBLEM_BASE_URI,
│   │   │                           #   API_KEY*, WEBHOOK_* delivery policy, …)
│   │   ├── exceptions.py           # Domain exception hierarchy (WinnowError, ProjectNotFoundError, …)
│   │   ├── slug.py                 # Project slug format + Python-keyword guard
│   │   └── logging.py              # Structured JSON logging (python-json-logger)
│   │
│   └── tests/                      # Pytest test suite (mirrors app/ structure)
│       ├── __init__.py
│       ├── conftest.py             # Fixtures: session-scoped bootstrap, authenticated + anonymous
│       │                           #   test clients, test DB session, outbox/webhook helpers
│       ├── test_schemas.py
│       ├── api/
│       │   ├── test_auth.py        # API-key auth + project scoping
│       │   ├── test_multi_entity.py# Multi-entity EntityConfig, reclassification, tenant isolation
│       │   ├── test_submissions.py
│       │   ├── test_supersede.py
│       │   └── test_voting.py
│       ├── cli/
│       │   └── test_project_cli.py
│       ├── services/
│       │   ├── test_project_service.py
│       │   ├── test_scoring_service.py
│       │   └── test_webhook_service.py
│       ├── workers/
│       │   └── test_outbox_worker.py
│       ├── registry/
│       │   └── test_registry.py
│       └── scoring/
│           ├── test_common_rules.py
│           ├── test_pipeline.py
│           └── test_tree_rules.py
│
├── examples/                       # Reference blueprints outside bootstrap (verified by tests)
│   └── ecology_app/                # Multi-entity example (sighting + track)
│
├── docs/                           # Documentation (this folder)
│   ├── architecture/               # Architecture guides & Decision Records (00–06)
│   ├── sprints/                    # Per-sprint retrospective reports
│   ├── typ/                        # Typst thesis sources (READ-ONLY — Rule 4)
│   └── tree_db/                    # Laravel migration reference files (client system)
│
├── demo_client.py                  # Interactive Rich CLI demo & smoke runner against live API
├── pyproject.toml                  # Project metadata, dependencies (uv / pip)
├── uv.lock                         # Reproducible lock file
├── Dockerfile                      # Multi-stage build (dev / prod)
├── compose.yaml                    # Production stack (API + Caddy)
├── compose.dev.yaml                # Dev overrides (hot-reload, exposed ports)
├── Caddyfile                       # Reverse-proxy & auto-TLS config
├── .env.example                    # Template for environment variables
└── README.md
```

---

## Stage Mapping to Directories

| Stage | Concern | Where in the codebase |
|---|---|---|
| **Stage 1 — Validation** | Schema correctness, types, required fields, range bounds, completeness | `app/schemas/` — especially `app/schemas/projects/*.py` (Pydantic `Field` constraints) |
| **Stage 2 — Scoring** | Confidence Score factors: Hₙ, Aₙ, Pₙ, Kₙ | `app/scoring/projects/` (domain-specific `ScoringRule` implementations) |
| **Stage 3 — Governance (Role-Based Validation)** | Determine review requirements ("Target State"), filter eligible tasks per reviewer role/trust, collect votes, auto-finalize on threshold | `app/governance/` (policies), `app/services/governance_service.py` (task queue), `app/services/voting_service.py` (voting & finalization) |
| **Stage 4 — Trust Evaluation & Advisory** | Dual role: (a) use client-provided `trust_level` as scoring input Tₙ, (b) compute incremental `trust_delta` on finalization via `TrustAdvisorConfig` & ledger CTE | `app/scoring/common/trust_level.py` (Tₙ factor), `app/scoring/common/trust_advisor.py` (config & domain model), `app/services/scoring_service.py` (`_target_trust` & CTE delta) |

> **Stage 1 is the gatekeeper.** If the payload fails Pydantic validation, the request is rejected with a `422` error *before* any scoring rule is invoked. This keeps scoring rules clean — they can safely assume that the data they receive has already passed all structural checks.
>
> **Where is Stage 5?** *Community-Reporting* from the conceptual design (`docs/typ/design_trees.typ`) is intentionally deferred from the prototype — see [`06_design_vs_implementation.md`](06_design_vs_implementation.md) for the full design-to-implementation mapping.

### Finalization & Trust Advisory Flow

The scoring pipeline (Stages 1 → 2 → 4-input) runs synchronously on submission. The **Stage 4-output `trust_delta`** is computed on every terminal or corrective `status_ledger` transition (auto-approval/rejection, voting conclusion, withdrawal/edit, or admin override) and delivered asynchronously via `webhook_outbox`.

| Phase | Trigger | Result |
|---|---|---|
| **Initial scoring** | `POST /api/v1/submissions` | Confidence Score, `required_validations` (all applicable tiers), initial status (`pending_review`, `approved`, or `rejected`) + outbox event |
| **Task query** | `GET /api/v1/tasks/available?project_slug=…&user_trust=X&user_role=Y&user_id=Z` | Pending submissions eligible for the reviewer (excluding own submissions when `user_id` is supplied) |
| **Voting & Finalization** | `POST /api/v1/submissions/{id}/votes` | Reviewer decision recorded (append-only latest-wins, self-voting blocked); threshold evaluation auto-triggers `status_ledger` INSERT + `trust_delta` + outbox webhook |

---

## Layer Responsibilities

### `app/api/` — Presentation Layer

| Concern | Detail |
|---|---|
| **Role** | Accepts HTTP requests and returns HTTP responses. |
| **Contains** | Route handlers, dependency injection (`Depends`), request/response mapping, authentication. |
| **Authentication** | `deps.py` resolves the `X-API-Key` header to a project (`require_project`) and enforces that a request stays inside that project's data (`assert_project_scope`, `require_submission_scope`). Auth dependencies raise **domain** exceptions, never `HTTPException`, so 401/403 render as RFC 9457 like every other error. |
| **Rule** | No business logic here. Handlers call into `services/` and return `schemas/` models. |

### `app/schemas/` — API Contracts & Stage 1 Validation (Pydantic V2)

| Concern | Detail |
|---|---|
| **Role** | Define the shape of data that crosses the API boundary **and** enforce Stage 1 validation. |
| **Contains** | Pydantic `BaseModel` classes. Strictly **no** SQLAlchemy imports. |
| **Key file** | `envelope.py` — implements the **Envelope Pattern** (see `03_api_contracts.md`). |
| **`projects/` sub-folder** | Each project registers its own payload schema here. These schemas enforce **all Stage 1 checks**: required fields (completeness), type correctness, range constraints (e.g., `height: float = Field(gt=0, le=150)`), and structural rules (e.g., `photos: list[TreePhoto] = Field(min_length=2)`). |

### `app/models/` — Persistence Layer (SQLAlchemy 2.0)

| Concern | Detail |
|---|---|
| **Role** | Map Python objects to PostgreSQL tables. |
| **Contains** | SQLAlchemy `Mapped` classes. Strictly **no** Pydantic imports. |
| **Immutability** | Follows an **append-only** pattern. Submissions are never updated; status changes are recorded as new entries in the `status_ledger` using the backward-pointer supersession pattern. Two tables are exempt as operational state: `webhook_outbox` (delivery machine) and `projects` (key rotation, enable/disable). |
| **Primary keys** | UUID primary keys are used uniformly across all tables, including `projects` (`projects.id` UUID PK + unique mutable `slug`, introduced in Sprint 6.2). `submissions.project_id` references `projects.id` (`ON DELETE RESTRICT`) so historical submissions remain attributed across slug renames without ever mutating append-only rows (see ADR-DB-012). |
| **Rule** | Models are always separated from schemas to avoid tight coupling between API shape and DB schema. |

### `app/services/` — Application / Use-Case Layer

| Concern | Detail |
|---|---|
| **Role** | Orchestrate domain operations: receive a submission, run Stage 1 validation via the registry's Pydantic schema, trigger the Stage 2 + Stage 4 scoring pipeline, determine governance requirements, persist results, process voting signals, and serve task queries. |
| **Contains** | Stateless service functions or thin classes that coordinate `scoring/`, `governance/` rules and `models/` persistence. |
| **Key files** | `scoring_service.py` — resolves the project config from the registry, validates the raw payload against the project-specific Pydantic schema (Stage 1), then passes the validated object to the `ScoringPipeline` (Stage 2 + Stage 4 input). After scoring, invokes the governance policy to compute `required_validations`. `voting_service.py` — manages reviewer votes, enforces eligibility, and evaluates thresholds for automated finalization. `governance_service.py` — queries eligible tasks for a given trust level using the project's governance policy. `webhook_service.py` — owns the outbox **state machine** (enqueue, claim, deliver, reclaim); the polling loop that drives it lives in `workers/`, not here. |
| **Rule** | May depend on `scoring/`, `governance/`, `models/`, `schemas/`, `core/`; must **not** depend on `api/`. Services raise domain exceptions from `core/exceptions.py` — never `fastapi.HTTPException`. Service functions receive a session and `flush()`; they never `commit()` — the caller owns the transaction boundary. |

### `app/workers/` — Background Loops

| Concern | Detail |
|---|---|
| **Role** | Long-running loops that run alongside the HTTP server, outside the request cycle. |
| **Contains** | `outbox_worker.py` — `OutboxWorker` polls `webhook_outbox`, reclaims stranded entries, claims a batch, and POSTs each to its snapshotted `target_url`. |
| **Why not `services/`** | A worker owns its own session (via `db.session.session_scope`) and issues its own commits, which is precisely the contract `services/` does not have. Keeping it separate stops request-scoped modules from reaching for `AsyncSessionLocal`. |
| **Rule** | May depend on `services/`, `db/`, `core/`. Nothing imports `workers/` except `app/main.py`, which starts and cancels the task in the lifespan. |

### `app/cli/` — Operator Command Line

| Concern | Detail |
|---|---|
| **Role** | The `winnow` command: scaffolding a new project's code, and administering the credentials and operational config in `projects`. |
| **Contains** | `main.py` (typer commands), `scaffold.py` (file generation), `templates.py` (code templates). |
| **Rule** | Commands are thin — every mutation goes through `services/project_service.py`, never the models directly. Each command owns one `session_scope()`, so a failed command leaves nothing half-applied. A full API key is printed only by `create`, `rotate-key`, and `scaffold`. |
| **Entry point** | Declared as `[project.scripts] winnow` in `pyproject.toml`; `tool.uv.package = true` installs it into the venv. |

### `app/registry/` — Registry Domain (Project Composer)

| Concern | Detail |
|---|---|
| **Role** | The single top-level domain that wires together schemas, scoring rules, and governance policies for each registered project. Decoupled from all three sub-domains it composes. |
| **Contains** | `EntityConfig` & `ProjectRegistryEntry` dataclasses, `Registry` singleton, `ProjectBuilder` ABC, and one concrete `ProjectBuilder` per project under `projects/`. |
| **Key abstraction** | `ProjectBuilder` (Open/Closed): adding a new project means creating a new subclass in `registry/projects/` — `bootstrap.py` auto-discovers and loads it, no existing code changes required. |
| **Rule** | No HTTP, no DB imports. The registry is populated at startup by `bootstrap.py` and consumed by services via dependency injection. |

### `app/bootstrap.py` — Startup Bootstrap

| Concern | Detail |
|---|---|
| **Role** | Auto-discovers and loads all active `ProjectBuilder` instances at application startup using `pkgutil`, `importlib`, and `inspect`. Scans every module in `app.registry.projects`, finds concrete `ProjectBuilder` subclasses, and calls `registry.load(builder)` for each. |
| **Usage** | Must be **explicitly called** — does **not** execute on import. In production, call `bootstrap()` inside the FastAPI `lifespan` context manager in `main.py`. In tests, call it once via a session-scoped `autouse` fixture in `conftest.py`. |
| **Fault-tolerance** | Every module import and every `registry.load()` call is individually wrapped in `try/except`. A broken or misconfigured project builder is logged and skipped; all remaining projects continue to load. A single bad file can never crash the entire application. |
| **Rule** | Adding a new project = create `app/registry/projects/<name>.py` with a `ProjectBuilder` subclass. `bootstrap.py` requires **no changes**. See `02_architecture_patterns.md § 3b` for the full auto-discovery flow. |

### `app/scoring/` — Domain Layer (Scoring Core)

| Concern | Detail |
|---|---|
| **Role** | Houses all **scoring rules** (the "strategies") and the pipeline that runs them. This is the Confidence Score engine. |
| **Contains** | An abstract `ScoringRule` base, the `ScoringPipeline`, and concrete rule implementations. The registry has been extracted to `app/registry/`. |
| **Sub-folders** | `common/` for reusable scoring factors (e.g., `trust_level.py` for Tₙ input, `trust_advisor.py` for Stage 4 advisory config & domain model), `projects/<name>/` for domain-specific scoring rules. |
| **Rule** | Pure logic — no HTTP, no DB imports. Rules receive **validated** data (Pydantic model instances that already passed Stage 1) and return score components. |
| **Not here** | Completeness checks, range checks, type validation — these belong in `app/schemas/projects/` as Pydantic `Field` constraints (Stage 1). Governance decisions belong in `app/governance/`. |

### `app/governance/` — Domain Layer (Governance Authority)

| Concern | Detail |
|---|---|
| **Role** | Determines the **review requirements** ("Target State") for each scored submission and controls **task eligibility** — which submissions a reviewer of a given trust level may validate. Winnow is the single source of truth for the validation workflow. |
| **Contains** | `GovernanceTier` (declarative config) and a single project-agnostic `GovernancePolicy` engine driven by an injected list of tiers, encoding rules like "score ≥ 75 → 1 peer vote; score < 50 → expert review". Sprint 5.1 removed the per-project policy subclasses — tiers are configuration, not code (Rule 3). |
| **Key output** | A `list[RequiredValidations]` (all tiers whose threshold the score meets — each carrying `threshold_score`, `role_configs`, `default_config`, `blocked_roles`, and `review_tier`) persisted in `scoring_snapshots` and exposed on `POST /submissions`, `GET /results/{id}`, and `GET /tasks/available`. |
| **Rule** | Pure logic — no HTTP, no DB imports. Receives a `ScoringResult` and project config, returns governance metadata. |
| **Design intent** | By centralising "who is allowed to validate what" logic in Winnow, client projects (Laravel) are relieved from re-implementing this complex workflow. They act as **Task Clients** — rendering whatever Winnow permits. |

### `app/db/` — Database Infrastructure

| Concern | Detail |
|---|---|
| **Role** | Provide async SQLAlchemy engine, session factory, and Alembic migration environment. |
| **Contains** | `session.py` — engine, `async_sessionmaker`, the `get_db` request dependency, and `session_scope()` for non-request work. Alembic config and a linear revision chain under `migrations/versions/`. |
| **Rule** | Single source of truth for connection management. API layers obtain sessions via FastAPI `Depends(get_db)`; background workers use `session_scope()`. Nothing else touches `AsyncSessionLocal` directly. |

### `app/core/` — Configuration & Cross-Cutting Concerns

| Concern | Detail |
|---|---|
| **Role** | Centralised application settings, logging setup, and any shared utilities. |
| **Contains** | `config.py` — `pydantic-settings` for environment variable validation (DB, API-key auth, webhook delivery policy). `exceptions.py` — domain exception hierarchy (`WinnowError` → `ProjectNotFoundError`, `NotImplementedYetError`, `MissingApiKeyError`, `InvalidApiKeyError`, `ProjectScopeMismatchError`, …). `logging.py` — structured JSON logging via `python-json-logger`. |

### `app/tests/` — Test Suite

| Concern | Detail |
|---|---|
| **Role** | Automated tests mirroring the source tree. |
| **Contains** | Pytest fixtures (`conftest.py`), unit tests for scoring rules and services, integration tests for API endpoints, auth, and the outbox worker. |
| **Rule** | Each test gets a fresh in-memory SQLite database; `get_db` is overridden per test. Outbound HTTP is faked with `httpx.MockTransport` — no mocking library is a dependency. |

---

## Dependency Flow

The following diagram shows the allowed import direction between layers. Arrows mean "depends on".

```mermaid
graph TD
    API["api/ (Presentation)"]
    SCHEMAS["schemas/ (Pydantic — Stage 1 Validation)"]
    SERVICES["services/ (Use Cases)"]
    SCORING["scoring/ (Domain — Stage 2 + Stage 4 Trust Evaluation & Advisory)"]
    GOVERNANCE["governance/ (Domain — Workflow Authority)"]
    MODELS["models/ (SQLAlchemy)"]
    DB["db/ (Infrastructure)"]
    CORE["core/ (Config + Exceptions + Logging)"]
    WORKERS["workers/ (Background Loops)"]
    CLI["cli/ (Operator Commands)"]

    API --> SCHEMAS
    API --> SERVICES
    API --> CORE
    SERVICES --> SCORING
    SERVICES --> GOVERNANCE
    SERVICES --> MODELS
    SERVICES --> SCHEMAS
    SERVICES --> CORE
    WORKERS --> SERVICES
    WORKERS --> DB
    WORKERS --> CORE
    CLI --> SERVICES
    CLI --> DB
    MODELS --> DB
    DB --> CORE
```

> **Key constraint:** `scoring/` and `governance/` have **zero** dependencies on `models/`, `db/`, or `api/`. This keeps the scoring engine and governance logic portable and testable in isolation. The `governance/` layer depends on scoring outputs (the Confidence Score) but not on scoring internals.
>
> **Exception flow:** Services raise domain exceptions from `core/exceptions.py` (`ProjectNotFoundError`, `NotImplementedYetError`, the `AuthenticationError` family, …). The `api/errors.py` handlers catch these and translate them to RFC 9457 `ProblemDetail` responses. The `fastapi` package is never imported by any service module.
>
> **Entry-point boundary:** `api/`, `workers/`, and `cli/` are three entry points into the same service layer. All three drive `services/`; none is imported by it. `api/` supplies a request-scoped session via `Depends(get_db)`, while `workers/` and `cli/` supply their own via `session_scope()`.
