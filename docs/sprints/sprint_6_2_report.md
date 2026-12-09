# Sprint 6.2 — `projects` Table, UUID Identity & Slug Discipline

**Date**: 2026-08-11
**Status**: ✅ Complete — 550 tests passed

---

## Goal

Make the relationship between a submission and its project explicit in the schema, and give a project a stable identity that survives being renamed.

---

## Summary

Sprint 6.1 introduced `project_configs` keyed by a plain string, with `submissions.project_id` holding the same string and **no foreign key**. A design review settled four points:

1. **The relationship is real.** Since 6.1 a submission cannot be created without a project row — authentication requires one — so a foreign key encodes an invariant that already held at runtime but was invisible in the schema.
2. **Projects must be non-deletable.** As long as the submissions exist, the project they belong to must too. `ON DELETE RESTRICT` states that rule where it can be enforced.
3. **Projects must be renamable.** With a string key, renaming would mean `UPDATE submissions SET project_id = …` across an append-only table — a direct Rule 10 violation. Pointing the FK at an immutable UUID makes a rename a single-row update.
4. **The FK target is a *project*, not a config bundle**, so the table is now `projects`.

The result is three deliberately distinct identifiers:

| Field | Type | Mutable | On the wire | Referenced by |
|---|---|---|---|---|
| `projects.id` | UUID | no | never | `submissions.project_id` |
| `projects.slug` | text | **yes** | yes, as `project_slug` | the code registry, clients |
| `projects.display_name` | text | yes | no | nothing — it is a label |

**Two ADR reversals are recorded, not quietly rewritten.** ADR-DB-012 previously argued for a string primary key and dismissed the rename benefit as "illusory". That reasoning held only under its own premise — that submissions keep storing the slug. Once the FK stores the UUID, rename becomes genuinely achievable. The same ADR also argued that a table named `projects` would violate Rule 5; that applied Rule 5 one level too high. Rule 5 prevents **dual write and drift**, so the test is *"does another system also claim ownership of this record?"* — and no other system has the concept of "a project registered with Winnow". The client stores a reference to this row, never a copy.

---

## Changes Made

### 1. `app/core/slug.py` *(new)*
- `SLUG_PATTERN` (`^[a-z][a-z0-9]*(-[a-z0-9]+)*$`), 2–63 character bounds, `validate_slug`, `module_name_for`, `class_prefix_for`, `InvalidSlugError`.
- **The keyword guard is the load-bearing check.** A slug like `class` or `import` passes the regex but generates `app/registry/projects/class.py`, which `importlib` cannot load — and `bootstrap()` deliberately swallows import failures, so the project would silently never register. That is exactly the invisible-failure class Sprint 6.1 existed to remove, so it is rejected up front. Soft keywords (`match`, `case`, `type`) are legal module names and are deliberately allowed.
- Promoted from the private copies in `app/cli/scaffold.py`, which now imports from here.

### 2. `app/models/project.py` *(was `project_config.py`)*
- `ProjectConfig` → `Project`, `__tablename__ = "projects"`.
- New `id` UUID PK and `slug` Text UNIQUE; everything else carries over.
- The slug-format `CHECK` lives in the migration rather than the model: it uses PostgreSQL's `~` operator, which SQLite (the test database) cannot parse, and `CheckConstraint` has no `with_variant` escape hatch.

### 3. `app/models/submission.py`
- `project_id` is now `Mapped[uuid.UUID]` with `ForeignKey("projects.id", ondelete="RESTRICT")`.

### 4. Migrations — consolidated to one revision
- Everything folded into `a1b2c3d4e5f6`; `b2c3d4e5f6a7` and `c3d4e5f6a7b8` deleted.
- Rule 10 governs *submission data*, not source code. Nothing was deployed, so the intermediate states never existed on any real database — and the chain was never faithful history anyway: the initial revision already folded Sprint 5's in-place rewrite into itself. The next schema change starts a real chain from here.

### 5. Wire contract — `project_id` → `project_slug`
- Renamed in `app/schemas/{envelope,tasks,webhooks,results}.py` and the `/tasks/available` query parameter.
- This is the point of the rename: afterwards `project_slug` always means the string and `project_id` always means the UUID. Leaving both named `project_id` while they held different types would have been a latent bug.

### 6. Registry vocabulary
- `ProjectBuilder.project_id` → `ProjectBuilder.slug`, with matching changes in `trees.py`, `templates.py`, and `Registry.load()`. The registry is still keyed by the slug string and still needs no database.

### 7. `app/services/project_service.py`
- `get_config` split into `get_by_slug` (request path, wire values) and `get_by_id` (resolving a stored FK).
- `create_config` → `create_project`, now calling `validate_slug` first; `ensure_config` → `ensure_project`.
- **New `rename(slug, new_slug, db)`** — validates the new slug, guards uniqueness, and updates one row. Submissions are untouched.

### 8. API layer
- `AuthenticatedProject` carries both `id` and `slug`.
- Scope enforcement split by what is being compared: `assert_project_scope` for wire slugs, `assert_project_scope_by_id` for a submission's stored FK. `404 beats 403` is preserved.

### 9. `app/services/scoring_service.py`
- Resolves slug → `Project` once per submission and stores `project.id`.
- New `_resolve_slug(submission, db)` for the reverse direction, since responses and the registry speak slugs. One indexed primary-key lookup, and the `RESTRICT` foreign key guarantees the row exists.

### 10. CLI
- `show` now prints **ID**, **Slug**, and **Display name** as three separate rows.
- `create` and `scaffold` reject malformed slugs with a clear message rather than a traceback.

### 11. Tests *(+46 net)*
- **`app/tests/core/test_slug.py`** *(new, 41)* — accept/reject tables, length bounds, and an **exhaustive** guard derived from `keyword.kwlist` rather than a hand-maintained list that would drift as the language evolves.
- **`test_project_service.py`** — eight new rename tests: the slug changes, the UUID does not, submissions stay attributed, the API key survives, format is validated, a taken slug is refused, renaming to the same slug is a no-op, and the FK is declared `RESTRICT`.
- Every envelope helper across the suite switched to `project_slug`; `conftest` seeds a `Project` with a fixed UUID.

---

## Files Modified

| File | Change |
|---|---|
| `app/core/slug.py` | **New** — slug format, length bounds, keyword guard |
| `app/models/project.py` | **Renamed from** `project_config.py`; UUID id + slug |
| `app/models/submission.py` | `project_id` → UUID FK, `ON DELETE RESTRICT` |
| `app/db/migrations/versions/…a1b2c3d4e5f6…` | Consolidated; `projects` table, FK, slug CHECK |
| *(deleted)* `…b2c3d4e5f6a7…`, `…c3d4e5f6a7b8…` | Folded into the initial revision |
| `app/schemas/{envelope,tasks,webhooks,results}.py` | `project_id` → `project_slug` |
| `app/registry/{base,manager}.py`, `projects/trees.py` | `ProjectBuilder.slug`; registry keyed by slug |
| `app/services/project_service.py` | `get_by_slug`/`get_by_id`, `create_project`, `rename` |
| `app/services/{scoring,voting,governance,submission}_service.py` | UUID FK; slug resolution |
| `app/api/deps.py` | `AuthenticatedProject(id, slug)`; two scope assertions |
| `app/api/v1/tasks.py` | `project_slug` query parameter |
| `app/cli/{main,scaffold,templates}.py` | Slug vocabulary; `show` prints all three identifiers |
| `app/tests/core/test_slug.py` | **New** — 41 tests |
| `app/tests/conftest.py` | Seeds a `Project` with a fixed UUID; `seed_projects` |
| `app/tests/**` | `project_slug` on the wire; rename and FK tests |
| `docs/architecture/05_database_design.md` | `projects` table; **ADR-DB-012 rewritten** with both reversals |
| `docs/architecture/04_risk_analysis.md` | Three ADL rows replaced |
| `docs/architecture/03_api_contracts.md` | `project_slug` throughout; new slug section |
| `docs/architecture/{00,01,02}*.md` | `projects`, `app/core/slug.py`, three entry points |

---

## Tests Passed

```
550 passed in 12.46s
```

Up from 504 at the end of Sprint 6.1.

### Verified against PostgreSQL

The two properties this sprint exists for were confirmed on a live database, not only in tests:

```
DELETE FROM projects WHERE slug='tree-app';
→ ERROR: update or delete on table "projects" violates foreign key constraint
         "fk_submissions_project_id_projects" on table "submissions"

UPDATE projects SET slug='urban-forest' WHERE slug='tree-app';
→ UPDATE 1
SELECT p.slug, count(s.*) FROM projects p JOIN submissions s ON s.project_id=p.id GROUP BY p.slug;
→ urban-forest | 1        -- the pre-rename submission is still attributed
```

The database-level slug constraint was also confirmed:

```
UPDATE projects SET slug='Bad_Slug' …
→ ERROR: violates check constraint "ck_projects_slug_format"
```

And through the CLI:

```
$ winnow project create Bad_Slug
Error: Invalid project slug 'Bad_Slug'. Use lower-case kebab-case …

$ winnow project create class
Error: Project slug 'class' maps to the Python keyword 'class', which cannot be
used as a module name. The generated project file would be impossible to import.
```

One flaw was caught during that verification and fixed: the CHECK constraint was emitting as `ck_projects_ck_projects_slug_format`, because the metadata naming convention already prefixes `ck_%(table_name)s_`. Renamed to `slug_format`, which renders correctly.

---

## Known Limitations / Follow-ups

1. ~~**`rename` is service-only — there is no CLI command for it yet.**~~ **Resolved in post-review hardening below** (`winnow project rename` updates the DB row only and checks the code registry afterwards so no source files are touched automatically).
2. **A rename has no alias period.** The moment the slug changes, clients sending the old one get `403`. Accepting both for a window would need a `previous_slug` column or an alias table.
3. **Interpreting a submission now requires a join** (`project_id` → `projects.slug`). One indexed lookup, and `RESTRICT` guarantees the row exists — but a raw `SELECT * FROM submissions` no longer tells you which project a row belongs to.
4. Carried forward from Sprint 6/6.1: no rotation overlap window, no per-user authorization, no dead-letter drain, no HMAC on webhooks, at-least-once delivery (**R11**, **R12**).
5. **The delivery loop still has not been run against a live client.** Tests cover it with `httpx.MockTransport`, and migrations, the CLI, and both schema guarantees are now verified against real PostgreSQL — but an actual webhook POST to a running receiver remains unexercised.

---

## Post-Review Hardening Addendum

A follow-up code review of Sprints 6–6.2 addressed the following edge cases and operator ergonomics items:

- **Cross-tenant isolation & secret hygiene:**
  - `POST /submissions` idempotency lookup now checks `existing.project_id != project_id` and raises `403 project-scope-mismatch` instead of returning another project's submission if a client reuses a foreign `submission_id`.
  - `assert_project_scope_by_id` no longer exposes another project's internal UUID in `403` error detail strings.
  - `project_service._validate_webhook_url` now requires a non-empty network host (`parsed.netloc`), rejecting bare strings like `"https://"`.
- **Outbox worker resilience (ADR-DB-011):**
  - `reclaim_stale_processing` transitions stale `processing` rows with `attempts >= max_attempts` directly to `dead` (and `claim_batch` filters on `attempts < max_attempts`), preventing a crash on the final attempt from exceeding `max_attempts`.
  - `OutboxWorker.run_once` materializes claimed rows into immutable `DeliveryTarget` snapshots and commits the claim transaction *before* calling `post_webhook`, ensuring no DB transaction is held open across HTTP I/O.
- **CLI & Dev-Container ergonomics:**
  - Added `winnow project update` (including `--clear-webhook-url` to reset `webhook_url` to `NULL` and disable outbound callbacks) and `winnow project rename` (with confirmation prompt and post-rename code-registry warning against startup auto-provisioning duplicates).
  - Added centralized DB connection error handling in `app/cli/main.py` (`socket.gaierror`, TCP errors, `SQLAlchemyError`) with copy-paste Docker and host commands and zero password leakage.
  - Added editable package installation to `Dockerfile`'s `dev` stage so `docker compose exec api winnow ...` works identically in dev and prod without breaking live bind-mount hot-reload.
