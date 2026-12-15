# Sprint 6.3 — Multi-Entity Project Support (`EntityConfig`), Reclassification & Task Filtering

**Date**: 2026-12-10
**Status**: ✅ Complete — 615 tests passed

---

## Goal

Close the conceptual gap between the documented multi-entity capability (`03_api_contracts.md` §8) and the registry implementation: allow a single registered project to support multiple `entity_type` variants with distinct Stage 1 schemas, Stage 2 scoring pipelines/weights, routing thresholds, and governance tiers, while keeping shared rules ergonomic and `tree-app` untouched for the Laravel prototype.

---

## Summary

Previously, `ProjectRegistryEntry` carried a single `payload_schema`, single `ScoringPipeline`, single `ThresholdConfig`, and single `GovernancePolicy`, leaving `valid_entity_types` as a pure allowlist.

This sprint introduces **`EntityConfig`** inside `ProjectRegistryEntry(entities: dict[str, EntityConfig], trust_advisor: TrustAdvisor)` (documented as **ADR-REG-001** in [`docs/architecture/02_architecture_patterns.md`](../architecture/02_architecture_patterns.md)):

1. **Three scoring rule scopes with zero changes to `app/scoring/` or `app/governance/`:**
   - *Context-only rules* (`payload_type = BaseModel`, e.g. `TrustLevelRule`) work across all entities with per-entity weights.
   - *Project-shared base-payload rules* (`payload_type = <Project>BasePayload`) work across any entity inheriting from the base schema, with per-entity weights/parameters.
   - *Entity-specific rules* (`payload_type = <Entity>Payload`) are statically verified at construction time by `EntityConfig.__post_init__` (`issubclass(payload_schema, rule.payload_type)`).
2. **Project-wide `TrustAdvisor` (conscious trade-off):** Client systems maintain a single scalar `users.trust_level` per user, so all entity types within a project participate in one shared trust economy.
3. **Reclassification via the existing identity triplet:** Re-submitting a `pending_review` triplet `(project_id, entity_id, measurement_id)` under a new `entity_type` auto-supersedes the prior chain with `supersede_reason = "reclassified"` and emits `event_type = "submission.reclassified"`. Terminal prior chains still return `409 Conflict`.
4. **Task queue filtering & superseded-chain exclusion:** `GET /api/v1/tasks/available` accepts an optional `entity_type` query parameter (validated against the registry; `422 /errors/invalid-entity-type` with `field: "entity_type"` when unknown) and excludes superseded `status_ledger` entries (`NOT EXISTS` check on `supersedes`).
5. **Reference example outside bootstrap:** A complete multi-entity blueprint (`ecology-app` with `sighting` and `track`) lives in `examples/ecology_app/` — never auto-loaded into production by `bootstrap()`, yet imported directly by `app/tests/api/test_multi_entity.py` so it cannot rot.

---

## Changes Made

### 1. Registry & Builder (`app/registry/`)
- **`app/registry/manager.py`**: Added frozen `EntityConfig(payload_schema, pipeline, thresholds, governance_policy)` with construction-time checks (`BaseModel` subclass, rule-to-schema `issubclass` compatibility, and governance coverage of `thresholds.manual_review_min`). Refactored `ProjectRegistryEntry` to `entities: dict[str, EntityConfig]` + `trust_advisor`, preserving `@property valid_entity_types` and adding `get_entity_config(entity_type, project_slug)`.
- **`app/registry/__init__.py`**: Exported `EntityConfig`.
- **`app/registry/projects/trees.py`**: Updated `TreeProjectBuilder.build()` to wrap `tree` in `entities={"tree": EntityConfig(...)}` with identical runtime behaviour.

### 2. Lifecycle Ledger, Reclassification & Baseline Migration
- **`app/models/status_ledger.py`**: Added `SupersedeReason.RECLASSIFIED = "reclassified"`.
- **`app/db/migrations/versions/20260313_0000_a1b2c3d4e5f6_initial_schema.py`**: Updated `ck_status_ledger_supersede_reason` in-place to include `'reclassified'` (keeping the single consolidated baseline revision `a1b2c3d4e5f6`).
- **`app/services/scoring_service.py`**:
  - Resolved `entity_config = config.get_entity_config(entity_type, project_slug)` for Stage 1 validation, Stage 2 scoring, governance snapshot, and threshold routing.
  - Emitted `supersede_reason = "reclassified"` and webhook `event_type = "submission.reclassified"` when a pending triplet changes `entity_type`.
  - Fixed `_find_triplet_match` with `.order_by(Submission.created_at.desc()).limit(1)` so chained edits (`A → B → C`) no longer raise `MultipleResultsFound`.
  - Fixed missing `ProjectNotFoundError` import in `_resolve_slug`.
- **`app/schemas/webhooks.py`** & **`app/schemas/results.py`**: Documented `submission.reclassified` and `reclassified` in schema docstrings/descriptions.

### 3. Governance Task Queue Filtering (`GET /api/v1/tasks/available`)
- **`app/core/exceptions.py`** & **`app/api/errors.py`**: Parameterized `InvalidEntityTypeError.field` (defaulting to `"metadata.entity_type"`) so query-param errors report `field: "entity_type"`.
- **`app/api/v1/tasks.py`** & **`app/services/governance_service.py`**: Added optional `entity_type` query parameter validated against the project's `entities` map; added `NOT EXISTS` guard on `status_ledger.supersedes` so edited/reclassified chains disappear from the review queue as required by `05_database_design.md`.

### 4. CLI Scaffolding & Introspection (`app/cli/`)
- **`app/cli/scaffold.py`** & **`app/cli/templates.py`**: Replaced single `entity_type` with `entity_types: tuple[str, ...]` (regex, duplicate, and class-name collision validation). Templates now **always** generate `<ClassPrefix>BasePayload(BaseModel)` plus per-entity `<Entity>Payload(<ClassPrefix>BasePayload)` subclasses, an `ExampleFactorRule` targeting the base payload, and `EntityConfig`-based builders.
- **`app/cli/main.py`**: Made `--entity-type` repeatable on `winnow project scaffold`; `winnow project show` (and `update`/`rename` summaries) now prints registered `Entity types` for code-registered projects.

### 5. Reference Example & Tests *(+65 net tests over Sprint 6.2)*
- **`examples/ecology_app/`** *(new)*: Standalone `EcologyProjectBuilder` (`ecology-app`) demonstrating `EcologyBasePayload` → `SightingPayload` + `TrackPayload`, shared `PhotoEvidenceRule` with per-entity parameters, entity-specific rules/weights, per-entity thresholds, community vs. expert-only governance tiers, and a project-wide `TrustAdvisor`.
- **`app/tests/api/test_multi_entity.py`** *(new, 16 tests)*: End-to-end coverage of bootstrap isolation, Stage 1 cross-entity mismatches and negative boundaries (with RFC 7807 field assertions), per-entity scoring/shared rules/thresholds, reclassification + outbox + task-queue shadowing, `?entity_type` filtering and `422` validation, per-entity voting eligibility + project-wide trust delta, and strict multi-project isolation when two projects both define `entity_type="tree"`.
- **`app/tests/registry/test_registry.py`**, **`app/tests/api/test_supersede.py`**, **`app/tests/cli/test_project_cli.py`**: Added invariant tests (`TestEntityConfigInvariants`), chained-edit and reclassification tests, and parametrized single-/multi-entity scaffold-and-build tests.

---

## Files Modified

| File | Change |
|---|---|
| `app/registry/manager.py`, `__init__.py`, `projects/trees.py` | `EntityConfig`, `ProjectRegistryEntry.entities`, invariants |
| `app/models/status_ledger.py` | `SupersedeReason.RECLASSIFIED` |
| `app/db/migrations/versions/…a1b2c3d4e5f6…` | Added `'reclassified'` to `ck_status_ledger_supersede_reason` |
| `app/services/scoring_service.py` | `EntityConfig` lookup, reclassification event, chained-edit fix |
| `app/services/governance_service.py`, `app/api/v1/tasks.py` | Optional `entity_type` filter, exclude superseded tasks |
| `app/core/exceptions.py`, `app/api/errors.py` | Configurable `InvalidEntityTypeError.field` |
| `app/schemas/{results,webhooks}.py` | Documented `reclassified` / `submission.reclassified` |
| `app/cli/{main,scaffold,templates}.py` | Repeatable `--entity-type`, `<ClassPrefix>BasePayload`, `show` entity types |
| `examples/__init__.py`, `examples/ecology_app/` | **New** — standalone multi-entity reference example |
| `app/tests/api/test_multi_entity.py` | **New** — 16 end-to-end multi-entity & isolation tests |
| `app/tests/{registry,scoring,cli,api}/…` | Updated + new invariant, supersede, and CLI tests |
| `docs/architecture/{02,03,05}*.md`, `README.md` | **ADR-REG-001**, API contracts, DB schema, README CLI & example link |

---

## Verification

```
uv run pytest -q
615 passed in 14.15s

uv run alembic -c app/db/migrations/alembic.ini heads
a1b2c3d4e5f6 (head)
```

---

## Known Limitations / Follow-ups

1. **Project-wide trust scale:** Per-entity trust economies (separate `trust_level` per `entity_type`) are intentionally out of scope unless a future wire contract extends `UserContext` beyond a single scalar `trust_level` (ADR-REG-001).
2. **Baseline migration edited in-place:** Existing local dev PostgreSQL volumes created before Sprint 6.3 need a fresh DB reset before re-running `alembic upgrade head` so `ck_status_ledger_supersede_reason` includes `'reclassified'`.

---

## Pre-Freeze Hardening & Documentation Alignment (2026-12-15)

Before freezing Winnow for the Laravel client integration, a small backwards-compatible DX/security pass and a full documentation audit were completed:

1. **Webhook payload (`StatusLedgerWebhookPayload`):** Added `user_id` (submitting user UUID) in `app/schemas/webhooks.py`, `app/services/webhook_service.py`, `app/services/scoring_service.py`, and `webhook_receiver.py` so client webhook handlers can apply `trust_delta` directly without an extra measurement lookup.
2. **Review queue DX & self-review prevention:**
   - Added `entity_id` and `measurement_id` to `TaskItem` (`app/schemas/tasks.py`, `app/services/governance_service.py`).
   - Added optional `user_id` query parameter on `GET /api/v1/tasks/available` (`app/api/v1/tasks.py`) to exclude a reviewer's own pending submissions (`Submission.user_id != user_id`).
   - Added server-side self-vote guard in `app/services/voting_service.py`: normal votes where `request.user_id == submission.user_id` now fail with `403 /errors/not-eligible` (`PATCH /override` still bypasses this check).
3. **Architecture documentation sync (`00`–`05`) & Design-vs-Implementation guide (`06`):**
   - Aligned `docs/architecture/00_overview.md` through `05_database_design.md` with the current Sprint 6.3 codebase (Stage 3 = Governance mapping, Sprint 6.2 `projects.id` UUID PK, Sprint 5 latest-wins voting without `409 duplicate-vote`, async outbox flow, status-deterministic `trust_delta` vs. deferred streaks, and non-chaining rationale for `submission_votes`).
   - Added [`docs/architecture/06_design_vs_implementation.md`](../architecture/06_design_vs_implementation.md) documenting the complete mapping and intentional deviations between the theoretical thesis pre-studies (`docs/typ/*.typ`) and the implemented prototype.
4. **Tests:** Added 7 new unit/API tests covering `user_id` in outbox payloads, self-vote rejection (`approve`/`reject`), admin override bypass, `TaskItem` triplet IDs, `?user_id` self-exclusion, and malformed `user_id` `422` RFC 7807 field reporting (**622 passed**).

