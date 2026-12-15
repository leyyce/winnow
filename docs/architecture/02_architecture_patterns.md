# 02 — Architecture Patterns

> Design patterns that make Winnow's scoring logic dynamic, extensible, and project-agnostic.

**Terminology reminder:** *"Validation"* = Stage 1 (Pydantic schema checks). *"Scoring"* = Stage 2 (Confidence Score factors). *"Trust Evaluation & Advisory"* = Stage 4 — dual role: (a) Tₙ as scoring input from the wire, (b) `trust_adjustment` recommendation computed after ground-truth finalization. See `01_project_structure.md` for the full convention.

---

## Overview of Applied Patterns

| Pattern | Where | Why |
|---|---|---|
| **Strategy Pattern** | `app/scoring/` | Swap scoring rules per project without changing the pipeline. |
| **Envelope Pattern** | `app/schemas/envelope.py` | Separate stable metadata from variable domain payloads. |
| **Registry Pattern** | `app/registry/` | Dynamically resolve which Pydantic schema (Stage 1), scoring strategies (Stage 2 + 4), and governance policy apply to a given `project_id`. |
| **Builder Pattern** | `app/registry/base.py` + `app/registry/projects/` | `ProjectBuilder` ABC defines a standard interface for composing a `ProjectRegistryEntry`. Each project implements its own builder — no registry code changes when a new project is added. |
| **Bootstrap Pattern** | `app/bootstrap.py` | Auto-discovery startup module: dynamically scans `app.registry.projects`, finds every concrete `ProjectBuilder` subclass, and loads each into the registry — no manual imports required when adding a new project. |
| **Trust Advisor Pattern** | `app/scoring/common/trust_advisor.py` | Winnow advises, the client decides. Computes per-submission `trust_adjustment` deltas based on ground-truth finalization signals. |
| **Task Orchestration Pattern** | `app/governance/` + `app/services/governance_service.py` | Winnow is the **Governance Authority**: it determines review requirements (Target State) per submission and controls which tasks are available to which reviewers. Client projects act as Task Clients. |
| **Transactional Outbox** | `app/models/webhook_outbox.py` + `app/services/webhook_service.py` + `app/workers/outbox_worker.py` | Guarantee event delivery to the client: the outbox row commits in the same transaction as the state change, and an in-process async worker drains it with retries and back-off (§5b). |
| **Repository Pattern** | `app/services/` + `app/models/` | Abstract database access behind service functions so domain logic stays DB-free. |
| **Dependency Injection** | FastAPI `Depends` | Wire sessions, configs, and registries into handlers at runtime. Also used outside HTTP: `OutboxWorker` takes an injectable session factory and HTTP client, which is what makes the delivery loop testable without a network. |

---

## 1. Strategy Pattern — Dynamic Scoring Rules

The **Strategy Pattern** is the architectural backbone of Winnow. Each scoring factor is encapsulated as a self-contained *strategy* that conforms to a common interface. The `ScoringPipeline` does not know which rules it runs — it simply iterates over whatever strategies the registry provides for the current project.

### Class Diagram

```mermaid
classDiagram
    class ScoringRule~P~ {
        <<abstract, Generic[P]>>
        +name: str
        +weight: float
        +payload_type: type~P~
        +evaluate(payload: BaseModel, context: UserContext) RuleResult
        #_evaluate(payload: P, context: UserContext) RuleResult
    }

    note for ScoringRule "evaluate() is the public entry point.\nIt performs isinstance(payload, payload_type)\nand delegates to _evaluate().\nSubclasses implement _evaluate() only."

    class RuleResult {
        +rule_name: str
        +score: float
        +details: str | None
    }

    class TrustLevelRule {
        +payload_type: type~BaseModel~
        +max_trust_level: int
        #_evaluate(payload, context) RuleResult
    }

    note for TrustLevelRule "Stage 4 input: uses\ntrust_level from the wire"

    class HeightFactorRule {
        +payload_type: type~TreePayload~
        +h_max: float
        #_evaluate(payload, context) RuleResult
    }

    class DistanceFactorRule {
        +payload_type: type~TreePayload~
        #_evaluate(payload, context) RuleResult
    }

    class PlausibilityFactorRule {
        +payload_type: type~TreePayload~
        +species_params: dict
        #_evaluate(payload, context) RuleResult
    }

    class CommentFactorRule {
        +payload_type: type~TreePayload~
        +penalty: float
        #_evaluate(payload, context) RuleResult
    }

    ScoringRule <|-- TrustLevelRule : implements
    ScoringRule <|-- HeightFactorRule : implements
    ScoringRule <|-- DistanceFactorRule : implements
    ScoringRule <|-- PlausibilityFactorRule : implements
    ScoringRule <|-- CommentFactorRule : implements

    ScoringRule ..> RuleResult : returns

    class ScoringPipeline {
        +rules: tuple~ScoringRule~ <<property, read-only>>
        +run(payload: BaseModel, context: UserContext) ScoringResult
    }
    note for ScoringPipeline "Validates sum(weights) == 1.0 at\nconstruction time (math.isclose, tol=1e-6).\nAlso validates each individual weight ∈ [0,1].\nRaises ValueError if misconfigured."

    ScoringPipeline o-- ScoringRule : iterates over
```

> **Note:** `RangeCheckRule` and `CompletenessRule` are deliberately **absent** from this diagram. Those concerns are handled entirely by Pydantic `Field` constraints in `app/schemas/projects/` (Stage 1). Scoring rules only receive data that has already passed Stage 1.
>
> The **Trust Advisor** (Stage 4 output) is also absent here — it is not a `ScoringRule`. It runs *after* finalization, not during the scoring pipeline. See [Section 6](#6-trust-advisor-pattern--finalization-loop) below.

### How It Works

`ScoringRule` implements the **Template Method Pattern**. The base class owns the public `evaluate()` method; concrete rules implement the protected `_evaluate()` method.

1. **`evaluate(payload, context)` — the public entry point (base class, do not override).** It verifies that `isinstance(payload, self.payload_type)` and raises a `TypeError` if the wrong payload type is passed. It then delegates to `_evaluate()`. This centralises runtime type safety across all rules, eliminating the need for per-rule `assert isinstance` guards.
2. **`_evaluate(payload: P, context)` — the abstract hook (subclass responsibility).** Receives a payload already confirmed to be of type `P` and returns a `RuleResult`. The payload is a **validated Pydantic model instance** (e.g., `TreePayload`), not a raw dict — Stage 1 validation is guaranteed to have run first.
3. `RuleResult` contains a normalised `score ∈ [0, 1]` and an optional human-readable `details` string. The `score` is validated at instantiation via `__post_init__` — a value outside `[0.0, 1.0]` raises `ValueError` immediately, preventing malformed results from propagating.
4. The `ScoringPipeline` collects all `RuleResult` objects, multiplies each by its `weight`, sums them, and produces the final **Confidence Score (CS)**. The pipeline verifies `∑weights = 1.0` at construction time (see [Strict Weight Validation](#strict-weight-validation) below).

### Adding a New Rule

To add a scoring rule for a new project (e.g., a biodiversity observation app):

1. Create `app/scoring/projects/biodiversity/observation_plausibility.py`.
2. Subclass `ScoringRule[YourPayloadType]`, specifying the concrete payload type as the generic parameter.
3. Define the `payload_type` property returning the same concrete type (e.g., `return ObservationPayload`). The base class uses this at runtime to enforce type safety in `evaluate()`.
4. Implement `_evaluate(self, payload: YourPayloadType, context: UserContext) → RuleResult` with your scoring logic. Do **not** override `evaluate()` — type checking is handled for you.
5. Register the rule instance in the project's `ProjectBuilder.build()` method (e.g., `app/registry/projects/biodiversity.py`), providing its configured `weight`.

**No existing code needs to change — including `bootstrap.py`.** The auto-discovery mechanism (see [Section 3b](#3b-bootstrap-pattern--auto-discovery)) picks up the new builder automatically. This is the [Open/Closed Principle](https://en.wikipedia.org/wiki/Open%E2%80%93closed_principle) in action.

### Strict Weight Validation

The `ScoringPipeline` enforces two mathematical invariants at construction time:

1. **Individual bounds** — every rule weight must satisfy `0.0 ≤ wᵢ ≤ 1.0`. A `ValueError` is raised for the first out-of-bounds weight found.
2. **Sum constraint** — the weights must satisfy $\sum_{i} w_i = 1.0$ (checked with `math.isclose`, tolerance `1e-6`). Raises `ValueError` if violated.

Both checks run at construction time, before any submission is processed. A misconfigured `ProjectBuilder` is caught at bootstrap, never silently at runtime. Empty pipelines (zero rules) are exempt from both checks.

---

## 2. Envelope Pattern — Dynamic API Payloads

Detailed in [03_api_contracts.md](03_api_contracts.md). In summary:

```text
┌──────────────────────────────────┐
│  SubmissionEnvelope              │
│  ┌────────────────────────────┐  │
│  │ metadata (strictly typed)  │  │  ← project_id, submission_id, timestamp
│  ├────────────────────────────┤  │
│  │ user_context (typed)       │  │  ← user_id, role, trust_level (Data on the wire)
│  ├────────────────────────────┤  │
│  │ payload (dynamic JSON)     │  │  ← domain data; shape depends on project_id
│  └────────────────────────────┘  │
└──────────────────────────────────┘
```

The envelope's `metadata` and `user_context` sections are **always** validated by Pydantic. The `payload` section is accepted as a raw `dict[str, Any]` at the API level, then validated by project-specific Pydantic schemas resolved through the registry (Stage 1).

---

## 3. Registry Pattern — Project-to-Rules Mapping

### Structure

The registry domain lives in `app/registry/` and is composed of three layers:

| Module | Responsibility |
|---|---|
| `manager.py` | `Registry` singleton + `ProjectRegistryEntry` + `EntityConfig` dataclasses. Value-agnostic — stores whatever a builder hands it and enforces cross-component invariants at construction time. See [Pragmatic Domain Imports](#pragmatic-domain-imports-w2-trade-off) note below. |
| `base.py` | `ProjectBuilder` ABC — declares `slug` property and `build() → ProjectRegistryEntry` method. |
| `projects/<name>.py` | Concrete builder per project — the single authoritative source for all project-specific numeric config. |
| `app/bootstrap.py` | Auto-discovers every concrete `ProjectBuilder` in `app.registry.projects` via `pkgutil`/`importlib`/`inspect` and calls `registry.load(builder)` for each. Adding a new project file is sufficient — `bootstrap.py` never needs to be edited. |

### What the Registry Provides

Given a `project_slug`, the registry returns a `ProjectRegistryEntry` containing:

- **`entities: dict[str, EntityConfig]`** — one `EntityConfig` per supported `entity_type` (single-entity projects simply register a one-entry map, e.g. `{"tree": EntityConfig(...)}`). Each `EntityConfig` bundles:
  1. The **Pydantic schema class** (`payload_schema`) to validate the raw payload against (Stage 1).
  2. The **`ScoringPipeline`** of ordered `ScoringRule` instances (with entity-specific weights summing to `1.0`) to run (Stage 2 + Stage 4 input).
  3. The **`ThresholdConfig`** (e.g., auto-approve ≥ 80, manual review 50–79, auto-reject < 50).
  4. The **`GovernancePolicy`** instance (configured with review-tier rules for task orchestration and voting).
- **`trust_advisor: TrustAdvisor`** — project-wide reward/penalty configuration (Stage 4 output).

At construction time, `EntityConfig.__post_init__` enforces two cross-component invariants so misconfigured projects fail fast during `bootstrap()`:
1. Every rule in `pipeline.rules` must satisfy `issubclass(payload_schema, rule.payload_type)`.
2. `governance_policy.reaches_threshold(thresholds.manual_review_min)` must hold.

```mermaid
flowchart LR
    subgraph Registry
        direction TB
        TREE["project: 'tree-app'"]
        ECO["project: 'ecology-app' (example)"]
    end

    TREE --> T_TA["TrustAdvisor (project-wide)"]
    TREE --> T_E1["entity: 'tree' → EntityConfig"]
    T_E1 --> TS["TreePayload + 5 Tree Rules + Thresholds + GovernancePolicy"]

    ECO --> E_TA["TrustAdvisor (project-wide)"]
    ECO --> E_E1["entity: 'sighting' → EntityConfig"]
    ECO --> E_E2["entity: 'track' → EntityConfig"]
    E_E1 --> ES["SightingPayload + SightingPipeline + Community/Expert Governance"]
    E_E2 --> ET["TrackPayload + TrackPipeline + Expert-Only Governance"]
```

### How `scoring_service.py` Uses the Registry

This is the critical orchestration flow that enforces the **Stage 1 → Stage 2 → Governance → Stage 4-input** order:

```python
# Conceptual pseudo-code — NOT implementation

async def process_submission(envelope: SubmissionEnvelope) -> ScoringResultResponse:
    # 1. Resolve project configuration and per-entity EntityConfig from the registry
    config = registry.get_config(envelope.metadata.project_slug)
    entity_config = config.get_entity_config(
        envelope.metadata.entity_type, envelope.metadata.project_slug
    )
    #    → entity_config contains: payload_schema, pipeline, thresholds, governance_policy
    #    → config also carries the project-wide trust_advisor

    # 2. STAGE 1 — Validate raw payload against this entity_type's Pydantic schema
    #    This enforces completeness, types, range bounds — all structural checks.
    #    If this fails, a 422 error is raised immediately. No scoring occurs.
    validated_payload = entity_config.payload_schema.model_validate(envelope.payload)

    # 3. Auto-supersede: detect triplet collision on (project_id, entity_id, measurement_id)
    #    If a prior pending submission for the same triplet exists, link to its latest ledger row.
    prev_submission, prev_ledger = await find_triplet_collision(envelope.metadata)
    supersedes_id = prev_ledger.id if prev_ledger else None

    # 4. STAGE 2 + STAGE 4 INPUT — Run this entity_type's scoring pipeline
    #    The pipeline receives a typed Pydantic model instance, NOT a raw dict.
    #    TrustLevelRule uses user_context.trust_level from the wire as Tₙ.
    result = entity_config.pipeline.run(
        payload=validated_payload,       # ← already validated (Stage 1 passed)
        context=envelope.user_context,
    )

    # 5. Determine initial status and supersede_reason
    initial_status = resolve_status(result.total_score, entity_config.thresholds)
    if supersedes_id is not None:
        supersede_reason = (
            "reclassified"
            if prev_submission.entity_type != envelope.metadata.entity_type
            else "edited"
        )

    # 6. GOVERNANCE — Determine review requirements ("Target State")
    required_validations = entity_config.governance_policy.determine_requirements(
        confidence_score=result.total_score,
        user_context=envelope.user_context,
    )

    # 7. Persist results in the Lifecycle Ledger (append-only) + enqueue outbox event
    await persist_all(
        submission_id=envelope.metadata.submission_id,
        status=initial_status,
        supersedes=supersedes_id,
        reason=supersede_reason,
        ...
    )
    return build_response(...)


async def cast_vote(submission_id: UUID, request: VoteRequest) -> VoteResponse:
    """Called when the client sends POST /submissions/{id}/votes.
    
    The ground-truth decision (approved/rejected by expert/community)
    triggers the project-wide Trust Advisor to compute a trust_adjustment delta.
    """
    # 1. Load submission + latest scoring snapshot (carries snapshotted required_validations)
    submission = await get_submission(submission_id)

    # 2. Append vote, evaluate threshold; if finalized, append status_ledger + outbox
    ...

    # 3. STAGE 4 OUTPUT — Trust Advisor computes recommendation (project-wide)
    config = registry.get_config(project_slug)
    trust_result = config.trust_advisor.compute_adjustment(
        user_id=submission.user_id,
        final_status=final_status,
        user_history=await get_user_submission_stats(submission.user_id),
    )

    return build_finalization_response(submission_id, final_status, trust_result)
```

> **Key insight:** The scoring pipeline, the governance policy, and the Trust Advisor run at **different times**. The pipeline + governance run synchronously on submission (Stage 2 + Tₙ + governance). The Trust Advisor runs only when a submission is finalized with ground-truth data. Because `required_validations` and `thresholds` are snapshotted per submission into `scoring_snapshots`, `VotingService` and `GovernanceService` automatically enforce each entity type's governance without needing to re-read `EntityConfig` at vote time.
>
> The `validated_payload` passed to `pipeline.run()` is a typed Pydantic model (e.g., `TreePayload` or `SightingPayload`), not a `dict`. Scoring rules declare their required `payload_type` and access fields with full type safety.

### Pragmatic Domain Imports (W2 trade-off)

`ProjectRegistryEntry` and `EntityConfig` in `manager.py` import concrete types from the scoring and governance layers (`ScoringPipeline`, `TrustAdvisor`, `GovernancePolicy`). Architecturally the registry should be fully domain-agnostic; however, replacing these typed fields with `Any` would destroy IDE type-hinting and auto-complete for every service and test that consumes `ProjectRegistryEntry`.

**Decision:** accept this as a pragmatic trade-off.
- Only **abstract base types / infrastructure classes** are imported — never project-specific rule implementations.
- The registry never inspects or invokes domain logic; it is a typed container only.
- This decision is documented in the `manager.py` module docstring and here.

### ADR-REG-001 — Per-Entity Configuration (`EntityConfig`) & Project-Wide Trust Economy

**Context:** A single citizen-science project may collect multiple distinct `entity_type` variants (e.g. `sighting` vs. `track`, or `tree` vs. `shrub`) that require different Stage 1 schemas, different Stage 2 rules/weights, different routing thresholds, and different review governance tiers, while still sharing some rules (context-only rules like `TrustLevelRule` or rules operating on shared payload fields).

**Decision:** Replace flat per-project fields on `ProjectRegistryEntry` with an explicit `entities: dict[str, EntityConfig]` map while keeping `trust_advisor: TrustAdvisor` project-wide. Shared objects (e.g. a common `GovernancePolicy`, `ThresholdConfig`, or base-payload rule) are composed explicitly as local Python variables inside `ProjectBuilder.build()` — no hidden fallback/inheritance layer in `ProjectRegistryEntry`.

This enables **three clean scoring rule scopes** with zero changes to `ScoringRule` or `ScoringPipeline`:
1. **Context-only rules** (`payload_type = BaseModel`, e.g. `TrustLevelRule`) — compatible with every entity schema; each entity assigns its own weight.
2. **Project-shared base-payload rules** (`payload_type = <Project>BasePayload`) — operate on fields common to multiple entities via standard Pydantic model inheritance, while allowing per-entity weights and parameters.
3. **Entity-specific rules** (`payload_type = <Entity>Payload`) — statically guarded at startup by `EntityConfig.__post_init__` (`issubclass(payload_schema, rule.payload_type)`).

A complete reference implementation is maintained at `examples/ecology_app/` (`schemas.py`, `rules.py`, `builder.py` — outside `app/registry/projects/` so `bootstrap()` does not auto-load it into production, yet continuously tested by `app/tests/api/test_multi_entity.py`).

**Rejected alternatives:**
- *Runtime rule filtering inside one flat `ScoringPipeline`:* breaks `Σweights == 1.0` when subsets of rules are skipped for a given entity, and cannot express per-entity schemas, thresholds, or governance policies.
- *Composite `(slug, entity_type)` keys in `Registry`:* fragments project-level lookups (`ProjectRegistryEntry`, `TrustAdvisor`, CLI introspection) across multiple independent registry entries and complicates project-wide invariants.

**Accepted trade-off (Project-wide `TrustAdvisor`):** `TrustAdvisor` remains scoped to the **project**, not to individual `EntityConfig`s. Client applications maintain a single scalar `users.trust_level` per user (transmitted via `UserContext.trust_level`), so all entity types within a project participate in one shared trust economy (shared reward/penalty scales, and shared streak counts once path-dependent streaks are wired — see §7 and `06_design_vs_implementation.md`). If a future project ever needs separate per-entity reputation tracks, the wire contract (`UserContext`) would first need per-entity trust maps — which is outside the current scope.

### Configuration Source — the code/database split

Sprint 6.1 settled this as a **hybrid**, split by the *kind* of configuration rather than by convenience. The full rationale is ADR-DB-012 in [05_database_design.md](05_database_design.md); the shape is:

| Concern | Home | Changing it means |
|---|---|---|
| Payload schema, `ScoringRule`s and weights, `ThresholdConfig`, `GovernanceTier`s | **Code** — the `ProjectBuilder` | A pull request and a deploy |
| API key, `webhook_url`, attempt budget, `is_active`, descriptive metadata | **Database** — `projects` | A CLI command, effective immediately |

The dividing question is *"who should be able to change this, and how fast?"* Altering how a submission is **scored** is a change to the system's judgement — it belongs in review, in git history, and under test. Rotating a leaked key or suspending a misbehaving client is an **operational act** that must not wait for a release.

Two consequences worth internalising:

- **The registry holds no secrets and needs no database.** `ProjectRegistryEntry` is purely behavioural, so it stays trivially constructible in tests.
- **Credentials are read per request**, not cached at startup, which is what makes rotation and suspension take effect without a restart.

A project is only fully operational when both halves exist. `winnow project list` reports either half missing, and startup auto-provisions an absent config row so a fresh clone runs immediately.

---

## 3b. Bootstrap Pattern — Auto-Discovery

The bootstrap module (`app/bootstrap.py`) is responsible for populating the registry at application startup. Rather than requiring manual imports for every new project, it uses Python's standard introspection tools to discover all registered project builders automatically.

### How It Works

1. `pkgutil.walk_packages` recursively iterates every module inside the `app.registry.projects` package.
2. `importlib.import_module` imports each module, triggering its top-level definitions.
3. `inspect.getmembers` enumerates all classes exported by the module.
4. Any class that is a concrete subclass of `ProjectBuilder` (i.e., `issubclass(cls, ProjectBuilder)` and `cls is not ProjectBuilder`) and is **defined in that module** (not just imported into it) is instantiated and passed to `registry.load(builder)`.

### Developer Experience

To add a new project to Winnow:

1. Create `app/registry/projects/<new_project>.py`.
2. Implement a concrete `ProjectBuilder` subclass inside it.
3. **Done.** `bootstrap.py` discovers and loads it automatically on next startup.

No changes to `bootstrap.py`, `registry/manager.py`, or any other infrastructure file are required.

### Integration with FastAPI

`bootstrap()` must be **explicitly called** — it does **not** execute on import. The canonical integration points are:

- **Production:** call `setup_logging()` first, then `bootstrap()` inside the FastAPI `lifespan` async context manager in `main.py`. Logging must be configured before bootstrap runs so that all startup warnings (e.g. skipped project builders) are emitted as valid JSON records.
- **Tests:** call `bootstrap()` once via a session-scoped `autouse` fixture in `conftest.py`. This ensures the registry is populated for all tests without duplicating setup.

This design prevents import-time side effects: a syntax error or misconfiguration in any project builder file cannot crash the application or contaminate unrelated test modules.

### Fault-Tolerant Loading

Each module import and each `registry.load()` call is individually wrapped in `try/except`. If a project builder raises any exception during discovery (e.g., a missing dependency, a bad configuration value, a `ValueError` from weight validation), Winnow logs a structured error for that project and **continues loading all remaining projects**. A single broken project file never prevents the rest of the application from starting.

```python
# Conceptual pseudo-code — NOT implementation

import pkgutil, importlib, inspect, logging
from app.registry.base import ProjectBuilder
from app.registry.manager import registry
import app.registry.projects as _projects_pkg

logger = logging.getLogger(__name__)

def bootstrap() -> None:
    """Discover and load all ProjectBuilder subclasses. Call explicitly from
    the FastAPI lifespan handler or a test fixture — never on import."""
    for finder, module_name, _ in pkgutil.walk_packages(
        path=_projects_pkg.__path__,
        prefix=_projects_pkg.__name__ + ".",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:
            logger.exception("Failed to import project module %s — skipping", module_name)
            continue

        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(obj, ProjectBuilder)
                and obj is not ProjectBuilder
                and obj.__module__ == module.__name__  # defined here, not re-imported
            ):
                try:
                    registry.load(obj())
                except Exception:
                    logger.exception("Failed to load builder %s — skipping", obj.__name__)
```

### Scaffolding a new project

Because discovery is create-only — no `__init__.py` and no existing module needs editing — a new project is entirely generated (passing `--entity-type` once or multiple times):

```bash
uv run winnow project scaffold bird-app --entity-type bird
uv run winnow project scaffold ecology-app --entity-type sighting --entity-type track
```

This writes five files (payload schema hierarchy, one example scoring rule and its package, the `ProjectBuilder`, and smoke tests), creates the `projects` row, and prints the API key once. Even for a single `--entity-type`, the generated schema always includes a `<ClassPrefix>BasePayload(BaseModel)` base class with concrete `<Entity>Payload(<ClassPrefix>BasePayload)` subclasses so adding more entity types later requires no structural rewrite. The generated project registers and scores correctly out of the box; every value a real project must revisit is marked `TODO`.

The templates must preserve three invariants, or `bootstrap()` would skip the project with only a logged warning:

1. **Rule weights sum to exactly 1.0** — `ScoringPipeline` validates this at construction. The template ships one example rule at `0.5` plus the generic `TrustLevelRule` at `0.5`.
2. **Rule-to-schema compatibility** — `EntityConfig` checks `issubclass(payload_schema, rule.payload_type)` for every rule in each entity's pipeline; the generated example rule targets `<ClassPrefix>BasePayload` so it works for all generated entity subclasses.
3. **Governance covers the manual-review band** — `EntityConfig` requires `governance_policy.reaches_threshold(thresholds.manual_review_min)`, so the template includes a tier at `confidence_threshold=0.0`.

All three are asserted by parametrized tests that generate both single- and multi-entity projects, import the generated builder, and call `build()` for real.

---

## 4. Scoring Pipeline — Sequence Diagram (Initial Submission)

```mermaid
sequenceDiagram
    participant Client as Laravel App
    participant API as FastAPI Endpoint
    participant Service as ScoringService
    participant Registry as ScoringRegistry
    participant Schema as Pydantic PayloadSchema
    participant Pipeline as ScoringPipeline
    participant Rule as ScoringRule(s)
    participant DB as PostgreSQL

    Client->>API: POST /api/v1/submissions {envelope}
    API->>API: Validate envelope structure (Pydantic)
    API->>Service: process(envelope)

    Note over Service,Registry: Stage 1 — Validation
    Service->>Registry: get_config(project_id)
    Registry-->>Service: PayloadSchema, rules[], thresholds, trust_advisor_config
    Service->>Schema: model_validate(envelope.payload)
    Schema-->>Service: validated_payload (TreePayload instance)
    alt Stage 1 fails
        Schema-->>API: ValidationError → 422 response
    end

    Note over Service,DB: Auto-supersede (Triplet Collision Check)
    Service->>DB: find_triplet_match(project, entity, measurement)
    DB-->>Service: prev_submission (if exists)
    alt prev_submission exists
        Service->>DB: lock latest ledger entry (FOR UPDATE)
        alt prev is terminal
            Service-->>API: ConflictError → 409 response
        end
    end

    Note over Service,Rule: Stage 2 + Stage 4 input — Scoring (incl. Tₙ from wire)
    Service->>Pipeline: run(validated_payload, user_context)
    loop For each ScoringRule (incl. TrustLevelRule)
        Pipeline->>Rule: evaluate(validated_payload, user_context)
        Rule-->>Pipeline: RuleResult(score, details)
    end
    Pipeline-->>Service: ScoringResult(total_score, breakdown[])

    Service->>DB: Persist Submission, Snapshots, and StatusLedger (supersedes=prev_ledger_id)
    Service-->>API: ScoringResultResponse
    API-->>Client: 201 Created {result, status: ...}
```

## 4b. Voting & Auto-Finalization — Sequence Diagram

```mermaid
sequenceDiagram
    participant Client as Laravel App
    participant API as FastAPI Endpoint
    participant VoteService as VotingService
    participant Advisor as TrustAdvisor
    participant DB as PostgreSQL
    participant Worker as OutboxWorker

    Note over Client: Reviewer casts a vote
    Client->>API: POST /api/v1/submissions/{id}/votes {vote: "approve", ...}
    API->>VoteService: cast_vote(submission_id, vote_request)

    VoteService->>DB: Load submission + governance snapshot
    VoteService->>DB: INSERT submission_votes
    VoteService->>VoteService: Tally active votes vs. threshold

    alt Threshold NOT met
        VoteService-->>API: VoteResponse {threshold_met: false}
        API-->>Client: 201 Created
    else Threshold MET → Auto-Finalize
        VoteService->>DB: INSERT status_ledger (status: "approved")
        
        Note over VoteService,Advisor: Stage 4 output — Trust Evaluation & Advisory
        VoteService->>DB: Query user’s history via StatusLedger
        VoteService->>Advisor: compute_adjustment(...)
        Advisor-->>VoteService: TrustAdjustment(delta: +2)
        
        Note over VoteService,DB: The ledger is append-only — trust_delta is set on
        Note over VoteService,DB: the INSERT above, never by a later UPDATE (Rule 10).
        VoteService->>DB: INSERT webhook_outbox (same transaction — Rule 11)
        
        VoteService-->>API: VoteResponse {threshold_met: true, final_status: "approved"}
        API-->>Client: 201 Created {final_status, trust_adjustment}
    end

    Note over Worker,Client: Async Delivery (Rule 11) — see §5b
    Worker->>DB: Claim due entries → 'processing' (commit)
    Worker->>Client: POST {target_url} {event_type: "submission.approved", ...}
    Client-->>Worker: 2xx acknowledgement
    Worker->>DB: Mark 'delivered' (commit)
```

---

## 5. Status Lifecycle

Submissions move through a defined lifecycle:

```mermaid
stateDiagram-v2
    [*] --> pending_review: POST /submissions (Stages 1→2→4-input)
    pending_review --> approved: POST /votes (Threshold Met)
    pending_review --> rejected: POST /votes (Threshold Met)
    pending_review --> voided: PATCH /withdraw
    pending_review --> pending_review: POST /submissions (Auto-supersede / Edit)
    approved --> [*]
    rejected --> [*]
    voided --> [*]

    note right of pending_review: Confidence Score computed.\nAwaiting reviewer votes.\nMay be superseded by a new submission.
    note right of approved: Trust Advisor computes\ntrust_adjustment delta.
```

### Confidence Score Thresholds (Advisory)

The Confidence Score is included in the initial response to **help the client decide** how to route the submission (auto-approve, manual review, auto-reject). However, the definitive status is always set by the finalization signal.

| Confidence Score | Suggested Action (for client) |
|---|---|
| **≥ upper threshold** (e.g., 80) | Client may auto-approve without expert review. |
| **≥ lower threshold** (e.g., 50) | Flag for community or expert validation. |
| **< lower threshold** (e.g., 50) | Client may auto-reject; submitter notified. |

Thresholds are **per-project** and stored in the registry/config. This allows each Citizen Science project to tune its own tolerance. **Winnow advises; the client decides.**

### ThresholdConfig — 2-Boundary Integer Design

#### Why 2 boundaries, not 3?

A 0-100 integer Confidence Score scale divided into three contiguous, non-overlapping routing regions requires **exactly 2 boundary values**. The old 3-field design (`approve`, `review`, `reject`) allowed two classes of misconfiguration that a 2-field design eliminates by construction:

| Failure mode | 3-field system | 2-field system |
|---|---|---|
| **Routing gap** | `reject=20, review=50` → scores 21–49 fall into no region | Impossible: `[0, manual_review_min)` is always contiguous |
| **Overlapping logic** | `approve=50, reject=50` → ambiguous | Impossible: only one ordering constraint needed |

The **auto-reject region is implicit**: any score `< manual_review_min` is auto-rejected by the client. Winnow does not return a third field because it would be arithmetically redundant (`reject_max = manual_review_min - 1`) and could create the illusion that a gap between the review and reject bands is permissible.

#### Fields

| Field | Type | Constraint | Meaning |
|---|---|---|---|
| `auto_approve_min` | `int` | `[0, 100]` | Scores ≥ this value → client may auto-approve |
| `manual_review_min` | `int` | `[0, 100]` | Scores ≥ this (but < `auto_approve_min`) → queue for review; scores below → implicit auto-reject |

#### Cross-field validation

`ThresholdConfig` enforces the single ordering constraint via `@model_validator(mode="after")`:

$$auto\_approve\_min \geq manual\_review\_min$$

Pydantic raises a `ValueError` at model construction time if this is violated, preventing silent governance corruption. The special case `auto_approve_min == manual_review_min` collapses the review band to zero width (all submissions either auto-approve or auto-reject) — degenerate but logically valid.

---

## 5b. Transactional Outbox — Async Delivery Worker

> Introduced in Sprint 6. This is the section that `app/services/webhook_service.py` and `app/schemas/webhooks.py` reference as "the Outbox Pattern".

The Transactional Outbox has two halves. The **write** half is synchronous and transactional: every `status_ledger` INSERT enqueues a `webhook_outbox` row in the *same* database transaction, so an event can never be lost to a failed HTTP call (Rule 11). The **delivery** half — this section — is the background loop that drains those rows and POSTs them to the client's callback URL.

### Separation of concerns

| Module | Owns |
|---|---|
| `app/services/webhook_service.py` | The **state machine**: `enqueue_ledger_event`, `claim_batch`, `deliver_entry`, `reclaim_stale_processing`, `compute_next_retry`. Session-scoped functions that `flush()` but never `commit()` — identical to every other service. |
| `app/workers/outbox_worker.py` | The **loop**: session acquisition, HTTP client lifetime, batching, commits between phases, cancellation, and error isolation. |

That split keeps the entire state machine unit-testable against the ordinary `db_session` fixture, and keeps `services/` free of any component that owns a session or commits on its own.

### Delivery state machine

```mermaid
stateDiagram-v2
    [*] --> pending: INSERT (same tx as status_ledger)
    pending --> processing: claim_batch (attempts += 1)
    failed --> processing: claim_batch (back-off elapsed)
    processing --> delivered: 2xx acknowledgement
    processing --> failed: non-2xx / transport error, budget remains
    processing --> dead: non-2xx / transport error, budget exhausted
    processing --> failed: reclaim_stale_processing (worker crashed)
    delivered --> [*]
    dead --> [*]
```

The five states are exactly `OutboxStatus` and exactly the table's CHECK constraint: `pending`, `processing`, `delivered`, `failed`, `dead`. `delivered` and `dead` are terminal.

### Claim protocol

Each cycle runs three phases, committing between them:

```
reclaim stale 'processing'   → commit
claim batch → 'processing'   → commit      ← before any network I/O
per entry: POST, record outcome → commit   ← one commit per entry
```

Two properties matter:

- **`attempts` is incremented at claim time, not after the response.** A process killed mid-POST leaves a `processing` row whose attempt is already counted, so when the reclaimer requeues it the budget has genuinely shrunk. A permanently-hanging endpoint therefore cannot drive an unbounded retry loop.
- **No transaction is ever held open across the HTTP call.** With `pool_size=5`, a hung client would otherwise pin a connection for the full delivery timeout.

The claim query is covered end-to-end by `ix_webhook_outbox_status_retry (status, next_retry_at)`:

```sql
SELECT id FROM webhook_outbox
WHERE status IN ('pending', 'failed')
  AND (next_retry_at IS NULL OR next_retry_at <= :now)
ORDER BY created_at ASC
LIMIT :batch_size
FOR UPDATE SKIP LOCKED;          -- PostgreSQL only
```

### Multi-process safety

`FOR UPDATE SKIP LOCKED` is applied only when the session is bound to PostgreSQL. Replicated containers or `uvicorn --workers N` therefore partition the backlog rather than contending on it — each worker skips rows another has locked. SQLite (the test environment) has no such syntax and ignores the hint; table-level write serialisation is the equivalent guarantee there, mirroring the reasoning in ADR-DB-004.

### Retry schedule

Back-off comes from `settings.WEBHOOK_RETRY_SCHEDULE_SECONDS`, a 1-based list whose final element repeats to cap the delay:

| Attempt | 1 | 2 | 3 | 4 | 5 | 6+ |
|---|---|---|---|---|---|---|
| Delay | 30s | 1m | 2m | 5m | 15m | 1h |

A configured **list** is used rather than a `base * factor ** (n-1)` formula because the documented schedule is deliberately not geometric (30, 60, 120, **300**, **900**, **3600**). A formula would quietly contradict the contract; a list matches it exactly, satisfies Rule 3 with a single configuration value, and is trivially table-tested. Each delay is jittered by ±`WEBHOOK_RETRY_JITTER_RATIO` so a fleet of entries failing against one endpoint does not retry in lockstep.

### Crash recovery

`claim_batch` only considers `pending` and `failed`, so a row stranded in `processing` by a crashed worker would never be picked up again. `reclaim_stale_processing` — run at the top of every cycle — requeues any `processing` row whose `updated_at` is older than `WEBHOOK_STALE_PROCESSING_SECONDS`. This is the outbox's only crash-recovery mechanism.

### Delivery semantics

Delivery is **at-least-once**. A crash between a 2xx response and the outcome commit re-delivers the event. Clients deduplicate on `event_id` (the `status_ledger` row id), as documented in `app/schemas/webhooks.py`. Each request also carries `X-Winnow-Delivery` (the outbox row id) for correlating retries in client logs.

### Configuration

| Setting | Default | Purpose |
|---|---|---|
| `WEBHOOK_WORKER_ENABLED` | `true` | Start the worker in the FastAPI lifespan |
| `WEBHOOK_WORKER_POLL_INTERVAL_SECONDS` | `5.0` | Sleep between cycles |
| `WEBHOOK_WORKER_BATCH_SIZE` | `20` | Max entries claimed per cycle |
| `WEBHOOK_DELIVERY_TIMEOUT_SECONDS` | `10.0` | HTTP timeout per attempt |
| `WEBHOOK_MAX_ATTEMPTS` | `5` | Fallback attempt budget (per-project `webhook_max_attempts` wins) |
| `WEBHOOK_RETRY_SCHEDULE_SECONDS` | `[30,60,120,300,900,3600]` | Back-off schedule |
| `WEBHOOK_RETRY_JITTER_RATIO` | `0.1` | ± jitter fraction |
| `WEBHOOK_STALE_PROCESSING_SECONDS` | `300` | Reclaim threshold |
| `WEBHOOK_LAST_ERROR_MAX_CHARS` | `500` | `last_error` truncation |

Retry *policy* is infrastructure configuration and lives in `Settings`; the retry *budget* is a per-project concern and comes from `ProjectRegistryEntry.webhook_max_attempts`, snapshotted onto each row at enqueue time.

---

### ADR: In-Process Async Task Loop over an External Worker Queue

> **Status:** Accepted (Sprint 6)

**Context.** The outbox needs a component that periodically drains pending rows and performs HTTP delivery with retries. The conventional Python answer is Celery or RQ with a Redis or RabbitMQ broker and a separate worker process.

**Decision.** Run the delivery loop as an `asyncio` task inside the FastAPI process, started and cancelled by the lifespan handler.

**Rationale.**

1. **The database is already the queue, and it is already transactional.** This is the decisive argument. The Transactional Outbox exists precisely so that enqueueing an event is atomic with the state change that caused it. A broker cannot join that transaction — publishing to Redis inside a DB transaction reintroduces the dual-write problem the pattern was adopted to eliminate. A broker-based worker would therefore *still* need the outbox table, leaving the broker as pure duplication.
2. **ACID durability without a second durable store.** Postgres already gives us persistence, crash recovery, and — via `FOR UPDATE SKIP LOCKED` — safe concurrent consumption. Adding Redis means a second system to deploy, monitor, secure, back up, and reason about during partial failure.
3. **YAGNI, honestly applied.** This is a Bachelor's-thesis prototype serving a single client backend. Volume is orders of magnitude below the point where a broker's throughput pays for its operational cost. Celery would add a second process type to both Compose files and any future Kubernetes manifest, plus a dependency tree larger than the application itself.
4. **Operational simplicity is a thesis-relevant property.** The whole system remains `docker compose up` with two services. A reader can trace the entire delivery path through two files.

**Alternatives considered.**

| Alternative | Why rejected |
|---|---|
| **Celery + Redis/RabbitMQ** | Cannot participate in the ledger transaction, so the outbox table would remain anyway; adds a broker, a worker process, and a large dependency tree for throughput we do not need. |
| **APScheduler** | Solves scheduling, which `asyncio.sleep` already solves here, while adding a dependency and a second concurrency model. |
| **`pg_cron` / DB-side scheduling** | Pushes HTTP delivery into the database, which cannot make outbound calls without extensions, and moves application logic out of the application. |
| **Cron + a management command** | Process start-up per tick, no in-process connection reuse, coarse (minute) granularity, and delivery latency bounded below by the cron interval. |

**Consequences (accepted).**

- On an **ungraceful** shutdown (SIGKILL), in-flight entries stay `processing` until the stale-reclaim window elapses. Graceful shutdown is clean: the lifespan cancels the task and awaits it.
- Delivery capacity does not scale beyond what `SKIP LOCKED` gives across replicas; there is no work-stealing across a broker.
- There is no retry-visibility UI or dead-letter drain endpoint. Dead entries are inspected via SQL (`status = 'dead'`, `last_error`). Tracked as risk **R11** in [04_risk_analysis.md](04_risk_analysis.md).
- Entries in a batch are delivered **sequentially**: `AsyncSession` is not safe for concurrent use, and fanning out with `asyncio.gather` over one session raises `MissingGreenlet`. Bounded concurrency would require a session per task — a deliberate follow-up, not a Sprint 6 requirement.
- **Migration path.** Should volume ever justify a broker, the change is contained: the outbox table, the payload contract, and `webhook_service`'s state machine all stay as they are. Only `app/workers/outbox_worker.py` is replaced by a consumer process.

---

## 6. Task Orchestration Pattern — Governance Authority

The **Task Orchestration Pattern** positions Winnow as the authoritative **Governance Engine** for the validation workflow. While the client project (Laravel) owns the domain data (trees, species, measurements), **Winnow owns the validation process state**: it decides which submissions need review, by whom, and how many validators are required.

### Design Principles

| Principle | Detail |
|---|---|
| **Winnow is the Governance Authority** | Winnow is the single source of truth for the validation workflow status. It determines review requirements ("Target State") across multiple independent tiers and controls task eligibility. |
| **Client as Task Client** | The client project (Laravel) acts as a Task Client: it renders whatever Winnow permits. It calls `GET /tasks/available?user_trust=X&user_role=Y` to discover which submissions the current user may review, and displays them accordingly. |
| **Score-driven governance** | Review requirements are determined by the Confidence Score and project-specific governance rules configured in the registry. |
| **Project-configurable** | Each project uses the universal `GovernancePolicy` but injects its own declarative `GovernanceTier` lists. No project-specific subclasses are needed (Rule 3: Configuration is King). |

### Conceptual Interface

```python
# Conceptual pseudo-code — NOT implementation

class RequiredValidations(BaseModel):
    """The 'Target State' — what must happen before this submission can be finalized."""
    threshold_score: int                 # minimum accumulated role-weight to finalise
    role_configs: dict[str, RoleConfig]  # role -> specific weight and min_trust
    default_config: RoleConfig | None    # fallback config for roles not listed
    blocked_roles: list[str]             # roles that are absolutely ineligible
    review_tier: str                     # e.g., "peer_review", "expert_review"

class GovernancePolicy:
    """Universal governance engine driven entirely by registry config."""

    def determine_requirements(
        self,
        confidence_score: float,
        user_context: UserContext,
    ) -> list[RequiredValidations]:
        """Given a scored submission, determine the review requirements.
        Returns ALL tiers whose score_threshold <= confidence_score."""
        ...

    @staticmethod
    def get_vote_weight(
        requirements: RequiredValidations,
        reviewer_role: str,
        reviewer_trust: int,
    ) -> int:
        """Evaluates eligibility for a single tier snapshot.
        Returns the vote weight if eligible, else raises NotEligibleError."""
        ...
```

### Tree-App Governance Configuration Example

Instead of hardcoding rules in subclasses, the project builder simply injects a list of `GovernanceTier` objects into the universal `GovernancePolicy`:

```python
# Conceptual pseudo-code — NOT implementation

governance_policy = GovernancePolicy(
    tiers=[
        GovernanceTier(
            confidence_threshold=75.0,
            review_tier="peer_review",
            vote_threshold=1,
            role_configs={
                "expert": RoleConfig(weight=1, min_trust=0),
                "citizen": RoleConfig(weight=1, min_trust=30),
            },
            default_config=RoleConfig(weight=1, min_trust=30),
            blocked_roles=["guest", "banned"]
        ),
        GovernanceTier(
            confidence_threshold=50.0,
            review_tier="community_review",
            vote_threshold=2,
            role_configs={
                "expert": RoleConfig(weight=2, min_trust=0),
                "citizen": RoleConfig(weight=1, min_trust=50),
            },
            default_config=RoleConfig(weight=1, min_trust=50),
            blocked_roles=["guest", "banned"]
        ),
        GovernanceTier(
            confidence_threshold=0.0,
            review_tier="expert_review",
            vote_threshold=3,
            role_configs={
                "expert": RoleConfig(weight=3, min_trust=75),
            },
            # default_config=None (only experts allowed)
            blocked_roles=["guest", "banned"]
        )
    ]
)
```

### Task Query Flow

```mermaid
sequenceDiagram
    participant Laravel as Laravel App (Task Client)
    participant API as Winnow API
    participant GovService as GovernanceService
    participant DB as Winnow PostgreSQL

    Note over Laravel: User opens "Review Queue" page
    Laravel->>API: GET /api/v1/tasks/available?project_id=tree-app&user_trust=5&user_role=trusted
    API->>GovService: get_available_tasks(project_id, user_trust=5, user_role="trusted")

    GovService->>DB: Query submissions WHERE status="pending_review"
    DB-->>GovService: [submissions with required_validations JSON arrays]

    GovService->>GovService: Filter: for each submission and each tier,<br/>try: GovernancePolicy.get_vote_weight(...)

    GovService-->>API: [submissions where reviewer is eligible in >=1 tier]
    API-->>Laravel: 200 OK {tasks: [{submission_id, score, review_tiers, ...}]}
    Laravel->>Laravel: Render review queue UI
```

### Domain Ownership Diagram

```mermaid
graph LR
    subgraph "Laravel (Domain Data Owner)"
        TREES["Trees, Species,\nMeasurements, Photos"]
        USERS["Users, Trust Levels"]
        UI["UI / Review Queue"]
    end

    subgraph "Winnow (Governance Authority)"
        SCORING["Confidence Scores"]
        GOV["Review Requirements\n(Target State)"]
        TASKS["Task Eligibility\n(Who reviews what)"]
        AUDIT["Submission Snapshots\n& Audit Trail"]
    end

    TREES -->|payload on the wire| SCORING
    USERS -->|trust on the wire| SCORING
    SCORING --> GOV
    GOV --> TASKS
    TASKS -->|GET /tasks/available| UI
    UI -->|renders whatever\nWinnow permits| USERS
```

---

## 7. Trust Advisor Pattern — Finalization Loop

The **Trust Advisor** (`app/scoring/common/trust_advisor.py`) is a dedicated component (not a `ScoringRule`) that models the Stage 4 output trust-reward/penalty rules and carries `TrustAdvisorConfig` (`reward_per_approval`, `penalty_per_rejection`, `streak_bonus`, `streak_threshold`, `max_trust`).

### Design Principles

| Principle | Detail |
|---|---|
| **Winnow advises, client decides** | Winnow computes an incremental `trust_delta` and delivers it asynchronously via `StatusLedgerWebhookPayload` (`webhook_outbox`). The client (Laravel) owns `users.trust_level` and applies/clamps the delta atomically. |
| **Reversible ledger accounting (Sprint 5)** | In the active Sprint 5 lifecycle ledger, `trust_delta` is computed as `target_trust(new_status) − SUM(prior trust_deltas in lineage)` via a `WITH RECURSIVE` CTE over `status_ledger.supersedes`, reading `reward_per_approval` / `-penalty_per_rejection` from `TrustAdvisorConfig` (`_target_trust` in `app/services/scoring_service.py`). |
| **Status-deterministic vs. path-dependent streaks** | `TrustAdvisor.compute_adjustment()` implements the streak-bonus calculation as a pure, unit-tested domain component, but the live ledger intentionally uses status-deterministic targets only. Path-dependent streaks would break single-chain CTE reversibility if an older submission in a streak were later overridden (`PATCH /override`), requiring cascading cross-submission recalculation. See [`06_design_vs_implementation.md`](06_design_vs_implementation.md). |
| **No user table in Winnow** | All trust deltas are derived purely from Winnow's own `status_ledger` and project config. No synchronized `users` table is needed. |
| **Configurable per project** | Reward/penalty magnitudes and scale bounds are injected per project in `ProjectBuilder` (Rule 3). |

### Conceptual Interface

```python
# app/scoring/common/trust_advisor.py (domain model & config)

class TrustAdvisor:
    """Models trust_adjustment rules and carries TrustAdvisorConfig."""

    def __init__(self, config: TrustAdvisorConfig):
        self._config = config  # reward_per_approval, penalty_per_rejection,
                               # streak_bonus, streak_threshold, max_trust

    def compute_adjustment(
        self,
        user_id: UUID,
        current_trust_level: int,
        final_status: str,                  # "approved" or "rejected"
        user_history: UserSubmissionStats,  # prepared for future streak/history wiring
    ) -> TrustAdjustment:
        ...
```

### Data Flow (Sprint 5/6 Outbox Loop)

```text
Laravel                          Winnow
  │                                │
  │  POST /submissions {envelope}  │
  │ ─────────────────────────────► │  → Stage 1 → Stage 2 + Tₙ → Governance
  │  ◄───────────────────────────  │  ← 201 {score, status: pending_review, required_validations}
  │                                │
  │  (reviewer casts vote)         │
  │                                │
  │  POST /submissions/{id}/votes  │
  │    {user_id, vote: "approve"}  │
  │ ─────────────────────────────► │  → Tally meets threshold → INSERT status_ledger
  │                                │    (trust_delta via CTE) + INSERT webhook_outbox
  │  ◄───────────────────────────  │  ← 201 {threshold_met: true, final_status: "approved"}
  │                                │
  │  ◄─ POST {webhook_url} ─────── │  (OutboxWorker delivers StatusLedgerWebhookPayload
  │     {user_id, trust_delta, …}  │   with event_id, new_status, trust_delta)
  │  ─── 200 OK ─────────────────► │
  │                                │
  │  applies trust_delta to        │
  │  users.trust_level             │
```

---

## 8. Separation of Concerns Summary

```mermaid
graph TB
    subgraph "Presentation (api/)"
        A[HTTP Handlers]
        A2[Finalization Endpoint]
        A3[Tasks Endpoint]
    end
    subgraph "Application (services/)"
        B[SubmissionService]
        C[ScoringService]
        GS[GovernanceService]
    end
    subgraph "Stage 1 — Validation (schemas/projects/)"
        D1[TreePayload]
        D2[Future ProjectPayload...]
    end
    subgraph "Stage 2 + 4-input — Scoring (scoring/)"
        E0[ScoringRule ABC]
        E1[Concrete Rules — Hₙ Aₙ Pₙ Kₙ Tₙ]
        F[ScoringRegistry]
        G[ScoringPipeline]
    end
    subgraph "Governance Authority (governance/)"
        GP[GovernancePolicy]
    end
    subgraph "Stage 4-output — Trust Advisory (scoring/common/)"
        TA[TrustAdvisor]
    end
    subgraph "Infrastructure (db/ + models/)"
        H[SQLAlchemy Models]
        I[Async Session]
    end
    subgraph "Background (workers/)"
        W[OutboxWorker]
        WS[WebhookService]
    end

    A -->|calls| B
    A2 -->|calls| C
    A3 -->|calls| GS
    W -->|drives| WS
    WS -->|reads/writes outbox| H
    B -->|delegates| C
    C -->|resolves config| F
    C -->|validates payload| D1
    C -->|runs| G
    C -->|determines requirements| GP
    C -->|on finalization| TA
    GS -->|filters eligible tasks| GP
    G -->|iterates| E1
    E1 -.->|implements| E0
    B -->|persists via| H
    H -->|uses| I
```

> **The golden rule:** Domain logic (`scoring/`, `governance/`) never imports from infrastructure (`db/`, `models/`) or presentation (`api/`). It receives validated data and returns plain results. The Trust Advisor receives pre-computed user stats (derived by the service layer from the submissions table) — it does not query the database itself. The Governance Policy receives scoring results and returns review requirements — it does not query the database itself.
>
> **Exception flow contract:** Services (`services/`) raise domain exceptions from `app/core/exceptions.py` (`ProjectNotFoundError`, `NotImplementedYetError`, the `AuthenticationError` family). They never import or raise `fastapi.HTTPException`. The `api/errors.py` exception handlers catch each domain exception type and translate it to the correct RFC 9457 `ProblemDetail` response. This keeps the service layer fully decoupled from the HTTP transport layer. The API-key dependencies in `api/deps.py` follow the same contract even though they legitimately may import fastapi — so 401 and 403 responses are RFC 9457 documents like every other error.
>
> **Two entry points, one service layer:** `api/` and `workers/` both drive `services/`; neither is imported by it. `api/` supplies a request-scoped session via `Depends(get_db)`, `workers/` supplies its own via `session_scope()`. Service functions `flush()` and let the caller own the transaction boundary.