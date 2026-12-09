# Sprint 6.1 — DB-backed Project Configs & the `winnow` CLI

**Date**: 2026-08-05
**Status**: ✅ Complete — 504 tests passed

---

## Goal

Fix a silent multi-project failure introduced in Sprint 6, and give operators a real tool for onboarding projects and managing their credentials.

---

## Summary

Sprint 6 put `api_key` on the in-memory `ProjectRegistryEntry`, sourced from a single global `settings.API_KEY`. With a second project this failed — and failed **invisibly**:

1. Both builders returned the same key string.
2. `Registry.register` hit the api-key uniqueness guard and raised `ValueError`.
3. `bootstrap()` caught it, logged `"project_id collision for builder ..."` — the wrong reason — at WARNING, and **skipped the project**.
4. `/health` still reported `registry_loaded: true`, and every request for that project returned `401 invalid-api-key` because it had never registered.

It also broke a promise the codebase makes in three places (`bootstrap.py`, `CLAUDE.md`, `02` §3b): *adding a project is a one-file change*. A second project would have needed a new field in `app/core/config.py`.

An interim attempt to source keys from convention-based environment variables was abandoned mid-implementation; the only artefact, `app/core/api_keys.py`, was dead code and has been deleted.

The fix splits project configuration by **kind** rather than by convenience, which is the design `app/models/project_config.py` was written as a placeholder for and which `manager.py` already referenced:

| Concern | Home | Changing it means |
|---|---|---|
| Payload schema, `ScoringRule`s and weights, thresholds, `GovernanceTier`s | **Code** (`ProjectBuilder`) | A pull request and a deploy |
| API key, `webhook_url`, attempt budget, `is_active`, metadata | **Database** (`project_configs`) | A CLI command, effective immediately |

---

## Changes Made

### 1. `app/models/project_config.py` *(placeholder → real model)*
- `ProjectConfig`: `project_id` PK, `display_name`/`description`/`contact_email`, `api_key_hash` (**UNIQUE**), `api_key_prefix`, `api_key_created_at`, `is_active`, `webhook_url`, `webhook_max_attempts`, `auto_provisioned`.
- `webhook_url` is nullable by design — `enqueue_ledger_event` already returns early on a falsy URL, so a project without a callback simply produces no outbox rows rather than being given a placeholder.
- **No foreign key** from `submissions.project_id`. Coupling the append-only ledger to mutable config would block config deletion and entangle audit data with operational state.

### 2. Migration — the `project_configs` table
- Added as revision `c3d4e5f6a7b8` at the time. **Consolidated into the initial revision in Sprint 6.2**, which also renamed the table to `projects`; that file no longer exists.

### 3. `app/services/project_service.py` *(new)*
- `generate_api_key()` → `wnw_` + `secrets.token_urlsafe(32)`, returning `(plaintext, sha256, prefix)`. The plaintext exists only at that moment.
- `authenticate()` hashes the presented key and looks up the digest. Returns inactive projects too — the caller must distinguish "unknown key" (401) from "suspended project" (403).
- `create_config`, `rotate_api_key`, `set_active`, `update_config`, `list_configs`, `get_config`/`require_config`, and `ensure_config` (auto-provisioning).
- **Plain SHA-256, not bcrypt/argon2.** Those are deliberately slow because human-chosen passwords have little entropy; a 256-bit CSPRNG key has nothing to guess, so a slow KDF buys no security while forcing a per-row scan instead of an indexed lookup on every authenticated request.
- Absorbs the `webhook_url` / `webhook_max_attempts` validation relocated from `ProjectRegistryEntry.__post_init__`.

### 4. `app/registry/manager.py`
- `ProjectRegistryEntry` **lost** `api_key`, `webhook_url`, and `webhook_max_attempts` — it is now purely behavioural, holds no secrets, and needs no database.
- `Registry` lost `_api_key_index`, `resolve_api_key`, `_evict_api_key`, and the api-key collision guard. A DB `UNIQUE` constraint on the hash supersedes all of it — enforced by the database rather than by in-memory bookkeeping.

### 5. `app/api/deps.py`
- `require_project` now takes `db: AsyncSession = Depends(get_db)` and calls `project_service.authenticate(...)`. Reading **per request** rather than caching at startup is what makes rotation and suspension take effect immediately, and it avoids a scope mismatch between the session-scoped registry and the function-scoped test database.
- Adds `ProjectDisabledError` → **403 `project-disabled`**, distinct from a 401: the caller has already proven they hold a genuine key, so naming the reason leaks nothing and makes the failure actionable.

### 6. `app/services/scoring_service.py`
- `_enqueue_webhook` reads delivery config from `project_configs` itself, so all four enqueue call sites simply dropped their `webhook_url` / `max_attempts` arguments.

### 7. `app/main.py`
- `_provision_project_configs()` runs after `bootstrap()`: any code-registered project without a config row gets one, with its generated key logged once at WARNING. Projects still on an auto-provisioned key are warned about on every subsequent boot outside debug mode.
- Wrapped in `try/except` — an unmigrated or briefly unreachable database must not stop the API from serving health probes.
- Removed the old `settings.API_KEY == "dev-insecure-key"` check.

### 8. `app/cli/` *(new package)*
- `winnow project` — `scaffold`, `create`, `list`, `show`, `rotate-key`, `enable`, `disable`. Built on typer, already present in the lock file via `fastapi-cli` and now declared explicitly.
- Commands are thin: every mutation goes through `project_service`, each owning one `session_scope()` so a failure leaves nothing half-applied.
- `list` and `show` print `api_key_prefix` only. A full key appears **once**, from `create`, `rotate-key`, or `scaffold`.
- `list` cross-references code and database, flagging projects with a `missing builder` or an orphaned config row.
- `rotate-key` prompts before destroying a live credential (`--yes` to skip).
- `scaffold` generates five files, refusing outright if **any** target exists so a partial project is never left behind.

### 9. `pyproject.toml`
- `[project.scripts] winnow`, plus a hatchling `[build-system]` and `tool.uv.package = true` so the console script is actually installed.

### 10. Reverted from the abandoned env-var attempt
- Deleted `app/core/api_keys.py` (dead code — never imported).
- Removed `settings.API_KEY`; kept `API_KEY_HEADER` and `API_KEY_ENFORCE_PROJECT_SCOPE`.
- `trees.py` no longer declares `api_key` or `webhook_url`.

### 11. Tests *(+40 net)*
- **`app/tests/services/test_project_service.py`** *(new, 39)* — key shape and uniqueness, hash stability, authenticate/rotate/enable/disable semantics, `ensure_config` idempotency, validation.
- **`app/tests/cli/test_project_cli.py`** *(new, 40)* — identifier derivation, template validity, atomic-on-conflict scaffolding, and every command. The decisive test **generates a project, imports its builder, and calls `build()` for real** — a template producing weights that sum to 0.9 would otherwise leave every scaffolded project silently unregistered.
- **`app/tests/api/test_auth.py`** — the second-project fixture now inserts a real `project_configs` row; added disabled-project 403, rotation invalidation, and a two-projects-coexist regression test.
- **`app/tests/conftest.py`** — autouse `seed_project_configs` gives `tree-app` a row per test (auth reads that table per request, and the test DB is function-scoped); `TEST_API_KEY` replaces `settings.API_KEY`.

---

## Files Modified

| File | Change |
|---|---|
| `app/models/project_config.py` | Placeholder → real `ProjectConfig` model |
| `app/db/migrations/versions/…_add_project_configs.py` | **New** — revision `c3d4e5f6a7b8` *(later consolidated into the initial revision in Sprint 6.2)* |
| `app/services/project_service.py` | **New** — keys, authentication, CRUD |
| `app/cli/{__init__,main,scaffold,templates}.py` | **New** — the `winnow` CLI |
| `app/core/api_keys.py` | **Deleted** — dead code from the abandoned env approach |
| `app/registry/manager.py` | Entry is behaviour-only; api-key index removed |
| `app/registry/projects/trees.py` | No `api_key`, no `webhook_url` |
| `app/api/deps.py` | DB-backed `require_project`; `ProjectDisabledError` |
| `app/api/errors.py` | `403 project-disabled` handler |
| `app/core/exceptions.py` | `ProjectDisabledError` |
| `app/core/config.py` | `API_KEY` removed |
| `app/main.py` | Startup auto-provisioning; old key warning removed |
| `app/services/scoring_service.py` | `_enqueue_webhook` reads config from the DB |
| `app/services/voting_service.py` | Dropped webhook args at both call sites |
| `app/models/__init__.py` | Export `ProjectConfig` |
| `pyproject.toml` | typer, `[project.scripts]`, build-system, `uv.package` |
| `app/tests/services/test_project_service.py` | **New** — 39 tests |
| `app/tests/cli/test_project_cli.py` | **New** — 40 tests |
| `app/tests/api/test_auth.py` | DB-backed fixture; disabled/rotation/multi-project tests |
| `app/tests/conftest.py` | `seed_project_configs`, `TEST_API_KEY` |
| `app/tests/registry/test_registry.py` | Removed api-key-index tests (mechanism gone) |
| `.env.example` | `API_KEY` removed; points at the CLI |
| `CLAUDE.md` | CLI commands, config split, two immutability exceptions |
| `docs/architecture/00_overview.md` | Onboarding starts with `winnow project scaffold` |
| `docs/architecture/01_project_structure.md` | `app/cli/`, `project_service.py`, three entry points |
| `docs/architecture/02_architecture_patterns.md` | §3 config-source rewrite; scaffolding section |
| `docs/architecture/03_api_contracts.md` | §0 rewrite; `403 project-disabled` |
| `docs/architecture/04_risk_analysis.md` | R12 rewrite; 5 new ADL rows |
| `docs/architecture/05_database_design.md` | `project_configs` table; **ADR-DB-012** |

---

## Tests Passed

```
504 passed in 11.81s
```

Up from 431 at the end of Sprint 6.

### Verified end-to-end against PostgreSQL

Not only unit-tested — the full chain was exercised against a live database:

```
alembic downgrade base && alembic upgrade head    # all three revisions clean
winnow project create tree-app --webhook-url ...  # key printed once
winnow project scaffold bird-app --entity-type bird
winnow project list                               # both projects, prefixes only
winnow project show bird-app
winnow project disable bird-app
```

The scaffolded `bird-app` was then run through the full suite: **its six generated tests passed and both projects registered simultaneously** — the exact scenario the Sprint 6 defect made impossible. The demo project was removed afterwards.

That run also surfaced a genuine fragility: `test_auth.py`'s second-project fixture hardcoded `bird-app`, which collided with the real scaffolded project and errored nine tests. The fixture now uses `scope-test-project`, a name nobody would scaffold.

---

## Known Limitations / Follow-ups

1. **Rotation has no overlap window.** `rotate-key` invalidates the old key instantly, so a rollout must be coordinated with the client. Accepting both generations during a window is the obvious next step. (**R12**)
2. **No per-user authorization.** Any holder of a project key may call `PATCH /submissions/{id}/override`. Winnow trusts the client backend to have authorized the acting human. (**R12**)
3. **No `delete` command.** A project can be disabled but not removed; deleting one would need a decision about its submission history, which the append-only design deliberately preserves.
4. **No `rename` command.** `project_id` is a plain string on every submission row, so renaming is a data migration rather than a refactor. Deliberately out of scope.
5. **Auto-provisioned keys are insecure until rotated.** Flagged in the database and warned about on every boot outside debug mode, but nothing enforces rotation.
6. **Scaffolding does not update the test suite's shared fixtures.** `conftest.py`'s `_payload()` factory is tree-specific; a new project's tests must supply their own.
7. **No dead-letter drain, no HMAC on webhooks, at-least-once delivery** — all carried forward from Sprint 6 (**R11**).
8. **The delivery loop has still never been run against a live client.** Tests cover it with `httpx.MockTransport`, and the CLI/migration path is now verified against real PostgreSQL, but an actual webhook POST to a running receiver remains unexercised.
