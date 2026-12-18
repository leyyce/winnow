# Winnow

> Project-agnostic **QA & Governance Engine** for citizen-science data submissions.

Winnow is a stateless FastAPI microservice that decouples data quality assurance and review governance from client applications (e.g., a Laravel tree-mapping app). Clients submit structured data envelopes; Winnow validates them, computes a Confidence Score, orchestrates peer/expert review voting, auto-finalizes submissions, and delivers status changes plus trust-level advisories back to the client via a transactional webhook outbox.

Winnow **never owns domain data** (trees, species, users) — it owns only the immutable validation/governance ledger and registered project credentials/settings.

---

## Core Pipeline

1. **Stage 1 — Structural Validation (`422`):** Per-project Pydantic V2 schemas validate types, ranges, and required fields before any scoring runs.
2. **Stage 2 — Plausibility Scoring:** Weighted `ScoringRule` pipelines compute a Confidence Score (including the submitter's wire-provided `trust_level` as an input factor).
3. **Governance & Voting:** Declarative `GovernanceTier` policies decide whether a submission auto-approves, auto-rejects, or enters manual review — and control who is eligible to vote (`GET /api/v1/tasks/available`, `POST /api/v1/submissions/{id}/votes`).
4. **Trust Advisory & Webhooks:** Every `status_ledger` transition atomically enqueues an event in `webhook_outbox`. An in-process background worker (`OutboxWorker`) delivers callbacks with configured retry back-off and jitter; after ground-truth finalization, the `TrustAdvisor` includes an advisory `trust_delta` for the client to apply.

**Key architectural split:**
- **Project behaviour** (payload schema, scoring rules/weights, thresholds, governance tiers) lives **in code** as a `ProjectBuilder` under `app/registry/projects/`.
- **Project identity & operational config** (UUID, mutable `slug`, hashed API key, `webhook_url`, retry budget, active flag) lives **in PostgreSQL** (`projects` table) and is administered via the `winnow` CLI with no restart required.

---

## Tech Stack & Requirements

- **Runtime:** Python ≥ 3.14, FastAPI, Uvicorn
- **Persistence:** PostgreSQL 18, SQLAlchemy 2.0 (async / `asyncpg`), Alembic
- **Tooling:** [`uv`](https://docs.astral.sh/uv/), Typer (`winnow` CLI), Pytest (`aiosqlite` in-memory tests)
- **Containers:** Multi-stage `Dockerfile` (`dev` & `prod`), Docker Compose, Caddy (automatic TLS)

---

## Quickstart

### Option A — Docker Compose (Recommended for Local Development)

1. **Create your environment file:**
   ```bash
   cp .env.example .env
   ```
   Optionally uncomment `COMPOSE_FILE=compose.dev.yaml` in `.env` so plain `docker compose` defaults to the dev stack locally.

2. **Build and start the stack** (PostgreSQL 18 + FastAPI with hot-reload + Caddy):
   ```bash
   docker compose -f compose.dev.yaml up -d --build
   ```

3. **Apply database migrations:**
   ```bash
   docker compose -f compose.dev.yaml exec api alembic -c app/db/migrations/alembic.ini upgrade head
   ```
   On startup, Winnow auto-provisions any code-registered project (such as the bundled `tree-app`) that does not yet have a `projects` row and logs its generated key once at `WARNING`.

4. **Verify health & inspect registered projects:**
   ```bash
   docker compose -f compose.dev.yaml exec api winnow project list
   ```

5. **Browse docs / optional local HTTPS:**
   - FastAPI is directly available at `http://localhost:8000/docs` (and `http://localhost:8000/health`) — ideal for server-to-server calls from a co-located client container via `http://host.docker.internal:8000` without self-signed TLS friction.
   - To also use Caddy over local HTTPS (one-time CA trust):
     ```bash
     docker compose -f compose.dev.yaml exec caddy caddy trust
     ```
     Restart your browser and open `https://winnow.localhost:8443/docs` (or `https://winnow.localhost:8443/health`).

   > **Co-located dev ports:** `compose.dev.yaml` binds non-standard host ports (`5433` for Postgres, `8000` for FastAPI, `8080`/`8443` for Caddy) so Winnow can run alongside client stacks occupying `80`/`443`/`5432`. Direct `api` (`8000`) and `db` (`5433`) host bindings are dev-only conveniences — in production (`compose.yaml`), both stay internal behind Caddy's automatic HTTPS. Override any host port via `WINNOW_*_PORT` in `.env` (handy on Windows if a dynamic Hyper-V port exclusion ever claims `5433`).
   >
   > **Shared Docker network with a co-located client (e.g. TreeScope):** To connect Winnow and a client container directly without exposing Winnow publicly (and without dev TLS friction for webhooks), create the shared network once (`docker network create winnow-net`) and enable the optional [`compose.shared-net.yaml`](compose.shared-net.yaml) overlay in `.env`:
   > ```env
   > COMPOSE_PATH_SEPARATOR=:
   > COMPOSE_FILE=compose.dev.yaml:compose.shared-net.yaml   # or compose.yaml:... in prod
   > ```
   > Only the `api` service joins `winnow-net` (under `http://winnow-api:8000`), keeping `db` private. Plain `docker compose up` / `exec` commands then work with no extra `-f` flags. On a production server where the client owns ports `80`/`443`, start only the internal services via `docker compose up -d db api`.

### Option B — Running on the Host (`uv`)

Requires Python ≥ 3.14, `uv`, and a reachable PostgreSQL instance (you can start only the DB container via `docker compose -f compose.dev.yaml up -d db`):

```bash
uv sync
```

Because `.env` defaults to `POSTGRES_HOST=db` and `POSTGRES_PORT=5432` (the Docker network address), override `POSTGRES_HOST=localhost` and `POSTGRES_PORT=5433` when connecting from your host machine to Docker's exposed dev Postgres port:

- **PowerShell:**
  ```powershell
  $env:POSTGRES_HOST="localhost"; $env:POSTGRES_PORT="5433"
  uv run alembic -c app/db/migrations/alembic.ini upgrade head
  uv run fastapi dev app/main.py
  ```
- **Bash / zsh:**
  ```bash
  POSTGRES_HOST=localhost POSTGRES_PORT=5433 uv run alembic -c app/db/migrations/alembic.ini upgrade head
  POSTGRES_HOST=localhost POSTGRES_PORT=5433 uv run fastapi dev app/main.py
  ```

### Option C — Production Stack (`compose.yaml`)

`compose.yaml` builds the lean `prod` image (non-root user, no `uv`, no dev dependencies) behind Caddy with automatic Let's Encrypt TLS:

1. Configure `.env` with your real `APP_DOMAIN`, `ACME_EMAIL`, strong `POSTGRES_PASSWORD`, and `SECRET_KEY` (leave `COMPOSE_FILE` unset/commented).
2. Start the stack and apply migrations:
   ```bash
   docker compose up -d --build
   docker compose exec api alembic -c app/db/migrations/alembic.ini upgrade head
   ```
3. Issue or rotate production API keys via `docker compose exec api winnow project ...` (never deploy with an auto-provisioned key).

---

## Configuration

All environment variables are documented in [`.env.example`](.env.example).

| Group | Variables | Purpose |
|---|---|---|
| **App & Domain** | `APP_NAME`, `ENVIRONMENT`, `APP_DOMAIN`, `PROBLEM_BASE_URI`, `ACME_EMAIL` | Service metadata, RFC 9457 error URIs, Caddy TLS domain |
| **Host Ports** | `WINNOW_DB_PORT`, `WINNOW_API_PORT`, `WINNOW_HTTP_PORT`, `WINNOW_HTTPS_PORT` | Optional Docker host-port overrides (`compose.dev.yaml` defaults: `5433`, `8000`, `8080`, `8443`; `compose.yaml`: `80`, `443`) |
| **Database** | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `ALEMBIC_CONFIG` | Assembled into async `DATABASE_URL` in `app/core/config.py` |
| **Auth Policy** | `API_KEY_HEADER` (`X-API-Key`), `API_KEY_ENFORCE_PROJECT_SCOPE` (`true`) | Auth header name & tenant scoping (**keys live in PostgreSQL, not `.env`**) |
| **Webhook Worker** | `WEBHOOK_WORKER_ENABLED`, `WEBHOOK_WORKER_POLL_INTERVAL_SECONDS`, `WEBHOOK_WORKER_BATCH_SIZE`, `WEBHOOK_DELIVERY_TIMEOUT_SECONDS`, `WEBHOOK_MAX_ATTEMPTS`, `WEBHOOK_RETRY_SCHEDULE_SECONDS`, `WEBHOOK_RETRY_JITTER_RATIO`, `WEBHOOK_STALE_PROCESSING_SECONDS` | Outbox poller cadence, retry schedule, and stale-claim recovery |

---

## Operator CLI (`winnow`)

The `winnow` CLI administers projects in PostgreSQL and scaffolds new project modules.

Run commands **inside the Docker container** (no `POSTGRES_HOST` override needed):
```bash
docker compose -f compose.dev.yaml exec api winnow project <command>
```
Or **on the host** via `uv run winnow project <command>` (with `POSTGRES_HOST=localhost` and `POSTGRES_PORT=5433` when connecting to Docker's exposed dev Postgres port).

| Command | Description |
|---|---|
| `winnow project list` | List all projects with status, key prefix (never a full key), and code-registry status |
| `winnow project show <slug>` | Display UUID, slug, metadata, registered entity types, key prefix, active flag, and webhook settings |
| `winnow project create <slug> [options]` | Create a `projects` row and print its new API key **once** |
| `winnow project update <slug> [options]` | Update metadata, `--webhook-url`, `--webhook-max-attempts`, or `--clear-webhook-url` (sets `NULL` to disable callbacks) |
| `winnow project rename <old> <new>` | Rename the DB slug while preserving UUID, API key, and submission history; checks code registry and warns if `ProjectBuilder.slug` still needs updating before restart |
| `winnow project rotate-key <slug>` | Issue a new API key (invalidates the previous key immediately) |
| `winnow project enable \| disable <slug>` | Restore or suspend API access (`403 project-disabled`) without touching history |
| `winnow project scaffold <slug> [--entity-type TYPE]... [--no-db]` | Generate the 5 project source/test files (repeatable `--entity-type` for multi-entity projects) and optionally the DB row + key |

> **Note on `scaffold` and Docker:** `winnow project scaffold` generates source files and intentionally refuses to run inside a container (in `dev`, `./app` is mounted read-only; in `prod`, writes would be lost on restart). Run it on your host machine directly (creates files + DB row in one step when Postgres is reachable), or pass `--no-db` and register the project later via `uv run winnow project create <slug>` (host) or `docker compose exec api winnow project create <slug>` (Docker).

---

## Adding a New Project

Adding a new citizen-science project requires **zero edits to existing core files** (auto-discovered by `app/bootstrap.py`):

1. **Scaffold the project** (on the host — creates files + DB row + API key in one step; add `--no-db` if Postgres isn't reachable from the host; repeat `--entity-type` for multi-entity projects):
   ```bash
   uv run winnow project scaffold bird-app --entity-type bird
   # Multi-entity example:
   uv run winnow project scaffold ecology-app --entity-type sighting --entity-type track
   ```
   This generates:
   - `app/schemas/projects/<name>.py` (Stage 1 Pydantic V2 `<ClassPrefix>BasePayload` + per-entity subclasses)
   - `app/scoring/projects/<name>/` (Stage 2 `ScoringRule`s)
   - `app/registry/projects/<name>.py` (`ProjectBuilder` wiring one `EntityConfig` per `entity_type` — schema, rule weights summing to `1.0`, thresholds, `GovernanceTier`s — plus a project-wide `TrustAdvisor`)
   - `app/tests/scoring/test_<name>_rules.py` (smoke tests)
2. **Implement your schema, scoring rules, and governance tiers.** For a complete multi-entity blueprint showing shared base-payload rules, entity-specific pipelines, and per-entity governance policies, see [`examples/ecology_app/`](examples/ecology_app/) (`schemas.py` → `app/schemas/projects/`, `rules.py` → `app/scoring/projects/`, `builder.py` → `app/registry/projects/` — kept outside `app/registry/projects/` so `bootstrap()` does not auto-load it, and continuously verified by `app/tests/api/test_multi_entity.py`).
3. **Create the DB row & API key** *(only needed if `--no-db` was passed in step 1 — run wherever PostgreSQL is reachable)*:
   ```bash
   # On host:
   uv run winnow project create bird-app --webhook-url https://client.example/webhooks/winnow
   # Or inside Docker:
   docker compose -f compose.dev.yaml exec api winnow project create bird-app --webhook-url https://client.example/webhooks/winnow
   ```
4. **Run `uv run pytest`** to verify all invariants (rule weights sum to `1.0`, every rule's `payload_type` matches its entity schema, governance tiers cover the manual-review band).

---

## API Overview

Every `/api/v1/*` endpoint except `/health` requires `X-API-Key: wnw_<...>` and enforces strict project scoping. All errors use **RFC 9457 Problem Details** (`application/problem+json`).

| Method & Path | Purpose |
|---|---|
| `POST /api/v1/submissions` | Validate (Stage 1), score (Stage 2), auto-supersede open edits/reclassifications, enqueue webhook |
| `PATCH /api/v1/submissions/{id}/withdraw` | Submitter withdraws an open submission |
| `PATCH /api/v1/submissions/{id}/override` | Privileged override (`approved` / `rejected` / `voided`) with reversible trust delta |
| `POST /api/v1/submissions/{id}/votes` | Cast reviewer vote → threshold check → possible auto-finalization + outbox event |
| `GET /api/v1/tasks/available` | Governance-filtered review queue for the calling user's role & trust level (optional `?entity_type=...` & `?user_id=...` self-exclusion filters) |
| `GET /api/v1/results/{id}` | Query current status, scoring breakdown, and lineage |
| `GET /health`, `GET /api/v1/health` | Unauthenticated liveness & registry-loaded probe |

Interactive OpenAPI docs are available at `/docs` when the server is running, and a static snapshot is exported at [`docs/integration/openapi.json`](docs/integration/openapi.json). For integrating a client application (e.g. the Laravel `tree-app`), start with [`docs/integration/client_integration_guide.md`](docs/integration/client_integration_guide.md); full request/response schemas and error slugs are documented in [`docs/architecture/03_api_contracts.md`](docs/architecture/03_api_contracts.md).

---

## Testing & Local Development Cheatsheet

### Automated Test Suite

Tests use an isolated in-memory SQLite database (`aiosqlite`) and `httpx.MockTransport` — **no running PostgreSQL or Docker container is required**:

```bash
uv run pytest                                  # full test suite
uv run pytest app/tests/api/test_auth.py       # single test file
uv run pytest -k "supersede"                   # filter by keyword
```

### Resetting the Dev Database (Alembic)

Alembic has no built-in `fresh` command (unlike Laravel's `migrate:fresh`); chain `downgrade base` and `upgrade head` instead. This wipes all tables and reapplies the schema **without touching Docker volumes** (so Caddy's trusted local TLS certificate stays intact):

```bash
# Drop all tables & reapply current migrations (ALEMBIC_CONFIG is set via .env in the container)
docker compose -f compose.dev.yaml exec api sh -c "alembic downgrade base && alembic upgrade head"

# Restart API so startup auto-provisions code-registered projects (logs the generated key once)
docker compose -f compose.dev.yaml restart api
docker compose -f compose.dev.yaml logs --tail 30 api
```

*(Only if `alembic_version` holds an orphaned revision ID from an older pre-baseline database, reset the Postgres schema once via `docker compose -f compose.dev.yaml exec db psql -U winnow -d winnow -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"` before running `alembic upgrade head`.)*

Quick Postgres inspection inside Docker:
```bash
docker compose -f compose.dev.yaml exec db psql -U winnow -d winnow
```

### Interactive Demo Client & Local Webhook Receiver

Two standalone throwaway scripts are included for manual end-to-end testing against a running Docker stack (neither is part of the application):

1. **Start the local webhook receiver** ([`webhook_receiver.py`](webhook_receiver.py), port `8001`) and point `tree-app` at it:
   ```bash
   uv run python webhook_receiver.py
   ```
   ```bash
   docker compose -f compose.dev.yaml exec api winnow project update tree-app \
     --webhook-url http://host.docker.internal:8001/api/webhooks/winnow
   docker compose -f compose.dev.yaml exec api winnow project rotate-key tree-app
   ```
2. **Launch the interactive demo client** ([`demo_client.py`](demo_client.py)) for a menu-driven **Interactive Submission Sandbox** (create a submission and branch freely through votes, edits, withdrawals, admin overrides, and task queue checks) plus repeatable guided presets:
   ```bash
   uv run python demo_client.py --api-key wnw_<your-key>
   uv run python demo_client.py --api-key wnw_<your-key> --auto   # non-interactive smoke run
   uv run python demo_client.py --api-key wnw_<your-key> --auto --scenario community-approve,edit-supersede
   ```

---

## Architecture & Further Documentation

| Document | Contents |
|---|---|
| [`docs/architecture/00_overview.md`](docs/architecture/00_overview.md) | System vision, domain boundaries, core ADRs, end-to-end walkthrough |
| [`docs/architecture/01_project_structure.md`](docs/architecture/01_project_structure.md) | Clean Architecture layers, dependency rules, directory responsibilities |
| [`docs/architecture/02_architecture_patterns.md`](docs/architecture/02_architecture_patterns.md) | Strategy/Registry/Builder, Task Orchestration, Outbox Worker ADR (§5b) |
| [`docs/architecture/03_api_contracts.md`](docs/architecture/03_api_contracts.md) | Authentication (§0), JSON envelopes, endpoints, RFC 9457 errors, webhook payloads |
| [`docs/architecture/04_risk_analysis.md`](docs/architecture/04_risk_analysis.md) | Security & operational risks, mitigations, architecture decision log |
| [`docs/architecture/05_database_design.md`](docs/architecture/05_database_design.md) | Append-only Lifecycle Ledger schema, locking (ADR-DB-004), Outbox (ADR-DB-011), `projects` split (ADR-DB-012) |
| [`docs/architecture/06_design_vs_implementation.md`](docs/architecture/06_design_vs_implementation.md) | Comparison of theoretical thesis pre-studies (`docs/typ/*.typ`) vs. implemented prototype, intentional deviations & future work |
| [`docs/integration/client_integration_guide.md`](docs/integration/client_integration_guide.md) | Standalone client integration handbook (Laravel `tree-app` payload contract, task client, webhooks, RFC 9457 errors, checklist) |
| [`docs/integration/openapi.json`](docs/integration/openapi.json) | Machine-generated OpenAPI 3.1.0 specification exported from the FastAPI application |
| [`docs/sprints/`](docs/sprints/) | Chronological sprint reports documenting each implementation milestone |