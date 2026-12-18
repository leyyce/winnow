# 03 — API Contracts

> JSON payload design for communication between client systems (e.g., Laravel tree-app) and the Winnow FastAPI microservice.

**Terminology reminder:** *"Validation"* = Stage 1 (Pydantic schema checks). *"Scoring"* = Stage 2 (Confidence Score factors). *"Trust Evaluation & Advisory"* = Stage 4 — dual role: (a) Tₙ as scoring input, (b) `trust_adjustment` recommendation after ground-truth finalization. See `01_project_structure.md` for the full convention.

---

## Design Principles

1. **Envelope Pattern** — Every request wraps domain data inside a stable, strictly-typed outer structure.
2. **Data on the Wire** — User metadata (role, trust level) travels with every request because databases are separated (Database-per-Service).
3. **Dynamic Payload** — The inner `payload` varies per project; it is accepted as raw JSON, then validated server-side against the project-specific Pydantic schema (Stage 1).
4. **Stage 1 as Prerequisite** — The raw payload **must** pass Stage 1 validation (Pydantic schema — types, ranges, completeness) before any scoring (Stage 2 + Stage 4 input) is attempted. A failed Stage 1 results in an immediate `422` error response with no scoring.
5. **Winnow Advises, Client Decides** — Winnow returns a Confidence Score and scoring breakdown. After expert/community finalization, it returns a `trust_adjustment` recommendation. The client (Laravel) owns the trust level and decides whether to apply it.
6. **Immutable Submission Snapshots** — Winnow stores submissions as point-in-time snapshots. Data corrections in the client trigger a new submission, not an update to the old one.
7. **RFC 9457 Problem Details** — All error responses follow a standardised structure.
8. **Winnow as Governance Authority** — Winnow owns the validation workflow state. It determines review requirements ("Target State") for each submission and controls which submissions are eligible for review by which users. The client (Laravel) acts as a **Task Client** — it renders whatever Winnow permits. See `02_architecture_patterns.md` §6 for the full Task Orchestration Pattern.
9. **Domain Ownership Separation** — Laravel owns domain data (trees, species, measurements) and user identity. Winnow owns the validation process state (submission lifecycle, review requirements, scoring results, audit trail). Neither system accesses the other's database.
10. **Server-to-Server Only** — Winnow's API is never exposed to end users. Every caller is a trusted client backend authenticating with a project API key (§0). End-user identity travels *inside* the envelope, not in the credential.

---

## 0. Authentication — `X-API-Key`

> Implemented in Sprint 6. Every endpoint below except the health probes requires this header.

### The credential

Each registered project owns an API key, presented by the client backend on every request:

```
X-API-Key: wnw_<random>
```

The key authenticates the **project**, not a person. The acting user's identity, role, and trust level travel in the envelope's `user_context` — Winnow trusts the client backend to have authenticated the human. This is why Winnow must never be exposed directly to end users (see R7 in `04_risk_analysis.md`).

Keys live in the `projects` table as **SHA-256 digests** — never in plaintext (ADR-DB-012). Authentication hashes the presented key and looks up the digest, one indexed query per request on the session the endpoint already holds. A `UNIQUE` constraint on the hash guarantees a key resolves to exactly one project.

Because resolution happens per request rather than being cached at startup, **rotating a key or suspending a project takes effect immediately** — no restart, no cache to invalidate.

### Managing keys

Keys are issued and administered with the `winnow` CLI, not by editing code or environment variables:

```bash
uv run winnow project create bird-app --webhook-url https://birds.example.com/hooks
uv run winnow project update bird-app --webhook-url https://new.example.com/hooks
uv run winnow project update bird-app --clear-webhook-url   # disable outbound callbacks
uv run winnow project rename bird-app avian-watch           # DB slug rename (keep builder in sync)
uv run winnow project list                  # prefixes only, never a usable key
uv run winnow project rotate-key tree-app   # old key dies immediately
uv run winnow project disable bird-app      # suspend without deleting anything
```

A full key is printed **once**, when it is created or rotated. Only its digest is stored, so it cannot be recovered — the remedy for a lost key is rotation. `list` and `show` display `api_key_prefix` (e.g. `wnw_xY3kQ2mP…`), enough to identify a key but not to use one.

### The slug

`project_slug` is the project's stable public identifier. It must be lower-case kebab-case, 2–63 characters: `^[a-z][a-z0-9]*(-[a-z0-9]+)*$`. The format is not cosmetic — a slug is also turned into a Python module name and a class prefix when a project is scaffolded, so `tree-app` becomes `tree_app.py` and `TreeAppPayload`. Slugs that are Python keywords (`class`, `import`, …) are rejected for the same reason.

A slug is **mutable**: a project can be renamed via `winnow project rename <old-slug> <new-slug>`. Submissions reference the project's internal UUID, not its slug, so a rename leaves every historical submission correctly attributed and never writes to the append-only ledger (ADR-DB-012). Clients must start sending the new slug once it changes — there is no alias period — and the corresponding `ProjectBuilder.slug` in code must be updated before restarting Winnow so startup auto-provisioning does not recreate a duplicate row for the old slug.

On first startup, any code-registered project without a config row is **auto-provisioned** with a generated key, logged once at WARNING. Such keys are flagged in the database and warned about on every subsequent boot outside debug mode, so a convenience default cannot quietly become a production credential.

### Project scoping

Authentication answers *who is calling*; scoping answers *what they may touch*. A key may only address its own project's data:

| Endpoint | Scope is checked against |
|---|---|
| `POST /submissions` | `metadata.project_slug` in the request body |
| `GET /tasks/available` | the `project_slug` query parameter |
| `POST /submissions/{id}/votes` | the stored `project_id` (UUID) of that submission |
| `PATCH /submissions/{id}/withdraw` | the stored `project_id` (UUID) of that submission |
| `PATCH /submissions/{id}/override` | the stored `project_id` (UUID) of that submission |
| `GET /results/{id}` | the stored `project_id` (UUID) of that submission |

A mismatch returns `403 /errors/project-scope-mismatch`. For the `{id}` routes the check uses the value stored on the row, never client input.

**Two deliberate consequences:**

- **404 beats 403.** A request for a submission that does not exist returns `404`, not `403` — otherwise the response would disclose which ids exist.
- **A foreign `project_slug` returns `403`, not `422 unknown-project`.** With scoping active a caller can only ever name its own project, so whether some other project exists is deliberately not disclosed. The `unknown-project` path remains reachable with `API_KEY_ENFORCE_PROJECT_SCOPE=false`.

### Unauthenticated paths

`GET /health` and `GET /api/v1/health` are open so container, load-balancer, and Kubernetes probes need no credential. `/docs` and `/openapi.json` are also open — acceptable for a prototype, and noted as a hardening item.

### Failure responses

Both failure modes are RFC 9457 documents like every other error (§4):

```http
HTTP/1.1 401 Unauthorized
Content-Type: application/problem+json
WWW-Authenticate: ApiKey realm="winnow"

{
  "type": "https://winnow.example.com/errors/missing-api-key",
  "title": "Missing API Key",
  "status": 401,
  "detail": "Missing 'X-API-Key' header.",
  "instance": "/api/v1/submissions"
}
```

An unrecognised key yields the same shape with `/errors/invalid-api-key` and title `Invalid API Key`, so a client can distinguish "I forgot the header" from "my key is wrong". Both carry `WWW-Authenticate` per RFC 9110 §11.6.1. Authentication is evaluated **before** body validation: a bad key with a malformed body returns `401`, not `422`.

A **valid** key belonging to a suspended project returns `403 /errors/project-disabled` instead. Naming the reason leaks nothing — the caller has already proven they hold a genuine key — and makes the failure actionable rather than an inscrutable 401.

### Example

```bash
curl -X POST https://winnow.example.com/api/v1/submissions \
  -H "X-API-Key: $WINNOW_API_KEY" \
  -H "Content-Type: application/json" \
  -d @submission.json
```

### Configuration & limitations

Keys themselves are **not** configured through settings — they live in `projects` and are managed with the CLI. Only the surrounding policy is settings-driven:

| Setting | Default | Purpose |
|---|---|---|
| `API_KEY_HEADER` | `X-API-Key` | Header name |
| `API_KEY_ENFORCE_PROJECT_SCOPE` | `true` | Enforce the scope table above |

Remaining limitations, tracked as **R12** in `04_risk_analysis.md`: rotation has no overlap window (the old key dies instantly, so rollout must be coordinated), there is no per-*user* authorization (any holder of a project key may call `/override`), auto-provisioned keys are insecure until rotated, and outbound webhooks carry no request signature. Phase 2 paths: overlapping key generations, OAuth2 client credentials or mTLS, and HMAC-signed callbacks.

---

## 1. Submission Request — Envelope Structure

### Endpoint

```
POST /api/v1/submissions
Content-Type: application/json
X-API-Key: <project api key>          # required — see §0
```

### Full JSON Example (Tree Measurement)

```json
{
  "metadata": {
    "project_slug": "tree-app",
    "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    "entity_type": "tree",
    "entity_id": "b8f9e0d1-2a3b-4c5d-6e7f-8a9b0c1d2e3f",
    "measurement_id": "c1d2e3f4-5a6b-7c8d-9e0f-1a2b3c4d5e6f",
    "submitted_at": "2026-03-10T17:30:00Z",
    "client_version": "1.2.0"
  },
  "user_context": {
    "user_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
    "username": "maria_oak",
    "role": "citizen",
    "trust_level": 3,
    "account_created_at": "2025-01-15T10:00:00Z",
    "account_updated_at": null,
    "custom_data": null
  },
  "payload": {
    "species_id": "c1d2e3f4-5a6b-7c8d-9e0f-1a2b3c4d5e6f",
    "measurement": {
      "height": 18.5,
      "trunk_diameter": 45,
      "inclination": 5,
      "note": null
    },
    "step_length_measured": true,
    "photos": [
      {
        "path": "photos/abc123.jpg",
        "note": null
      },
      {
        "path": "photos/def456.jpg",
        "note": null
      }
    ],
    "species_stats": {
      "mean_height": 20.0,
      "std_height": 5.0,
      "mean_inclination": 3.0,
      "std_inclination": 2.0,
      "mean_trunk_diameter": 50.0,
      "std_trunk_diameter": 10.0
    }
  }
}
```

### Envelope Anatomy

```mermaid
graph TD
    E["SubmissionEnvelope"]
    M["metadata"]
    U["user_context"]
    P["payload (dynamic)"]

    E --> M
    E --> U
    E --> P

    M --> M1["project_slug: str"]
    M --> M2["submission_id: UUID"]
    M --> M3["entity_type: str"]
    M --> M4["entity_id: UUID"]
    M --> M5["measurement_id: UUID"]
    M --> M6["submitted_at: datetime"]
    M --> M7["client_version: str | None"]

    U --> U1["user_id: UUID"]
    U --> U2["username: str"]
    U --> U3["role: str (project-specific)"]
    U --> U4["trust_level: int (project-specific scale)"]
    U --> U5["account_created_at: datetime"]
    U --> U6["account_updated_at: datetime | None"]
    U --> U7["custom_data: dict | None"]

    P --> P1["dict — validated per project_slug (Stage 1)"]
```

---

## 2. Pydantic Schema Design (Conceptual)

> These are **design sketches**, not implementation code. They show the intended structure.

### Envelope (stable across all projects)

```python
# app/schemas/envelope.py  (conceptual)

class SubmissionMetadata(BaseModel):
    project_slug: str                     # e.g. "tree-app"
    submission_id: UUID
    entity_type: str                      # e.g. "tree", "shrub"
    entity_id: UUID                       # Triplet identity field
    measurement_id: UUID                  # Triplet identity field
    submitted_at: AwareDatetime           # timezone-aware ISO-8601 timestamp (required)
    client_version: str | None = None

class UserContext(BaseModel):
    user_id: UUID
    username: str
    role: str = Field(min_length=1)       # project-specific roles
    trust_level: int = Field(ge=0)        # scale is project-specific
    account_created_at: AwareDatetime     # timezone-aware ISO-8601 timestamp (required)
    account_updated_at: AwareDatetime | None = None
    custom_data: dict | None = None

class SubmissionEnvelope(BaseModel):
    metadata: SubmissionMetadata
    user_context: UserContext
    payload: dict[str, Any]               # Validated later by project-specific schema (Stage 1)
```

### Tree Project Payload — Stage 1 Validation Schema

> These Pydantic models in `app/schemas/projects/trees.py` enforce **all Stage 1 checks**: required fields (completeness), type correctness, and range constraints. Any submission that fails these checks is immediately rejected with a `422` error — the scoring pipeline is never invoked.

```python
# app/schemas/projects/trees.py  (conceptual)

class TreePhotoPayload(BaseModel):
    path: str = Field(min_length=1)       # relative or absolute path/URL to stored photo
    note: str | None = None               # optional free-text note for this photo

class TreeMeasurementPayload(BaseModel):
    height: float = Field(gt=0)           # metres (must be positive; no upper cap — governed by scoring)
    trunk_diameter: int = Field(gt=0)     # centimetres (DBH)
    inclination: int = Field(ge=0, le=90) # degrees from vertical
    note: str | None = None

class SpeciesStats(BaseModel):
    """Historical species statistics forwarded by the client for Pₙ scoring.
    Winnow is stateless w.r.t. species data — Laravel supplies μ/σ per submission."""
    mean_height: float = Field(gt=0)
    std_height: float = Field(ge=0)
    mean_inclination: float = Field(ge=0, le=90)
    std_inclination: float = Field(ge=0)
    mean_trunk_diameter: float = Field(gt=0)
    std_trunk_diameter: float = Field(ge=0)

class TreePayload(BaseModel):
    species_id: UUID
    measurement: TreeMeasurementPayload
    photos: list[TreePhotoPayload] = Field(min_length=2)  # ≥ 2 photos required
    step_length_measured: bool          # True = physically measured; False = estimated (Aₙ input)
    species_stats: SpeciesStats         # mandatory — required for Pₙ plausibility scoring

    @model_validator(mode="after")
    def photos_have_unique_paths(self) -> "TreePayload":
        """Guard: no duplicate photo paths within one submission."""
        ...
```

> **Key design notes vs. earlier drafts:**
> - The payload is **flat** — `entity_id` and `measurement_id` are no longer embedded in `TreePayload`, but extracted to `SubmissionMetadata` for the identity triplet. Fields like `condition`, `location`, and `location_confidence` belong to Laravel's domain data and are not forwarded to Winnow.
> - `trunk_diameter` is in **centimetres** (not mm).
> - The distance field is `step_length_measured: bool` (was it physically measured?), not a separate `distance_to_tree` float — Winnow only needs the boolean for the Aₙ factor.
> - Photos carry a `path` string and an optional `note`; there is no `photo_id`, `type`, or `url` field — photo identity and classification are Laravel's concern.
> - `species_stats` (μ/σ values for height, inclination, and trunk diameter) replaces the old allometric `species_reference` (a–g coefficients). It is **required** — every submission must include species statistics for Pₙ plausibility scoring.

### Stage 1 → Stage 2 Validation Flow

```mermaid
flowchart TD
    A["Incoming JSON request"] --> B["Pydantic: validate SubmissionEnvelope"]
    B -->|valid| C["Extract project_slug and entity_type from metadata"]
    B -->|invalid| ERR1["422 — envelope structure error"]
    C --> D["Registry: lookup EntityConfig for (project_slug, entity_type)"]
    D -->|unknown project| ERR2["422 — unknown-project"]
    D -->|unknown entity_type| ERR2B["422 — invalid-entity-type"]
    D -->|found| E["Stage 1: validate payload against EntityConfig.payload_schema"]
    E -->|invalid| ERR3["422 — payload validation error (Stage 1 failed)"]
    E -->|valid| F["Stage 1 passed ✓ — Proceed to EntityConfig.pipeline (Stage 2 + 4)"]

    style E fill:#e6f3ff,stroke:#0066cc
    style F fill:#e6ffe6,stroke:#009900
    style ERR2B fill:#ffe6e6,stroke:#cc0000
    style ERR3 fill:#ffe6e6,stroke:#cc0000
```

> **Stage 1 is the gatekeeper:** If the payload fails Pydantic validation (missing required fields, out-of-range values, wrong types), the request is rejected immediately. The scoring pipeline **never** receives invalid data.

---

## 3. Scoring Response (Initial Submission)

### Endpoint

```
← 201 Created
Content-Type: application/json
```

### JSON Example

```json
{
  "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "project_slug": "tree-app",
  "entity_type": "tree",
  "entity_id": "b8f9e0d1-2a3b-4c5d-6e7f-8a9b0c1d2e3f",
  "measurement_id": "c1d2e3f4-5a6b-7c8d-9e0f-1a2b3c4d5e6f",
  "ledger_entry_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
  "status": "pending_review",
  "supersedes": null,
  "supersede_reason": null,
  "trust_delta": 0,
  "confidence_score": 67.5,
  "breakdown": [
    {
      "rule": "height_factor",
      "weight": 0.20,
      "score": 0.85,
      "weighted_score": 17.0,
      "details": "Height 18.5m normalised against h_max=72m"
    },
    {
      "rule": "distance_factor",
      "weight": 0.20,
      "score": 1.00,
      "weighted_score": 20.0,
      "details": "Distance was measured (not estimated)"
    },
    {
      "rule": "trust_level",
      "weight": 0.25,
      "score": 0.30,
      "weighted_score": 7.5,
      "details": "Trust level 3/10 (Stage 4 input: from wire)"
    }
  ],
  "required_validations": [
    {
      "threshold_score": 2,
      "role_configs": {
        "citizen": {"weight": 1, "min_trust": 0},
        "expert": {"weight": 2, "min_trust": 0}
      },
      "default_config": {"weight": 1, "min_trust": 50},
      "blocked_roles": ["guest"],
      "review_tier": "community_review"
    }
  ],
  "thresholds": {
    "auto_approve_min": 80,
    "manual_review_min": 50
  },
  "votes": [],
  "created_at": "2026-03-10T17:30:01Z"
}
```

> **Note:** The initial response returns `status: "pending_review"` (or auto-finalized `approved`/`rejected`). The Confidence Score, thresholds, and `required_validations` are provided so the client has **immediate metadata for its UI**. The `required_validations` list defines the tiers of review needed — how many role-weighted points are needed, and what minimum trust level they require. The client renders its review queue and permissions accordingly.
>
> **Threshold design — 2 boundaries, not 3:** The `thresholds` object intentionally contains only two integer fields. Dividing a 0-100 integer scale into three contiguous routing regions requires exactly 2 boundaries. A third `reject` field would be arithmetically redundant (`reject_max = manual_review_min - 1`) and would open the door to configuration gaps (scores that fall into no region) or overlaps (ambiguous routing). The auto-reject region is **implicit**: any score below `manual_review_min` is auto-rejected by the client without Winnow needing to declare an explicit lower bound. See `02_architecture_patterns.md §5` for the full rationale.

### Response Schema (Conceptual)

```python
# app/schemas/results.py  (conceptual)

class RuleBreakdown(BaseModel):
    rule: str
    weight: float = Field(ge=0.0, le=1.0)   # fractional weight (0–1)
    score: float = Field(ge=0.0, le=1.0)    # normalised rule output (0–1)
    weighted_score: float = Field(ge=0.0)   # score × weight × 100
    details: str | None = None

class ThresholdConfig(BaseModel):
    # 2-boundary integer design: 3 contiguous regions need exactly 2 boundaries.
    # Scores < manual_review_min are implicitly auto-rejected — no third field.
    auto_approve_min: int = Field(ge=0, le=100)   # scores >= this → auto-approve
    manual_review_min: int = Field(ge=0, le=100)  # scores >= this (but < auto_approve_min) → review
    # Cross-field invariant enforced by @model_validator(mode="after"):
    # auto_approve_min >= manual_review_min

class RoleConfig(BaseModel):
    weight: int = Field(ge=0)
    min_trust: int = Field(ge=0)

class RequiredValidations(BaseModel):
    threshold_score: int         # minimum accumulated role-weight to finalise
    role_configs: dict[str, RoleConfig] # role -> weight & min_trust map
    default_config: RoleConfig | None   # fallback for unlisted roles
    blocked_roles: list[str]     # roles explicitly barred from voting
    review_tier: str             # e.g., "community_review"

class ScoringResultResponse(BaseModel):
    submission_id: UUID
    project_slug: str
    entity_type: str
    entity_id: UUID
    measurement_id: UUID
    ledger_entry_id: UUID
    status: Literal["pending_review", "approved", "rejected", "voided"]
    supersedes: UUID | None = None
    supersede_reason: str | None = None
    trust_delta: int = 0
    confidence_score: float = Field(ge=0.0, le=100.0)  # 0–100
    breakdown: list[RuleBreakdown]
    required_validations: list[RequiredValidations]
    thresholds: ThresholdConfig
    active_votes: list[ActiveVoteItem] = Field(serialization_alias="votes")
    created_at: AwareDatetime             # timezone-aware ISO-8601 timestamp
```

---

## 3b. Automatic Superseding (Triplet Collisions & Reclassification)

Winnow enforces the **Immutable Submissions** principle (Rule 10). When a user corrects their data — or a moderator reclassifies an observation to a different `entity_type` (e.g. `sighting` → `track`) — the client sends a brand-new submission.

If Winnow detects a new submission for the same **(project_id, entity_id, measurement_id)** triplet while the latest prior submission in that chain is still `pending_review`, it **automatically supersedes** the prior one:

- The new submission's first ledger entry carries a `supersedes` pointer to the latest prior submission's active ledger entry (chained edits `A → B → C` always attach to the most recent prior entry).
- The `supersede_reason` is set to `"edited"` when `entity_type` is unchanged (webhook `event_type = "submission.superseded"`), or `"reclassified"` when `entity_type` changed (webhook `event_type = "submission.reclassified"`).
- The old submission remains immutable in the audit log, is shadowed by the new one in the results lineage, and is excluded from `GET /api/v1/tasks/available`.
- If the latest prior submission is already in a **terminal state** (`approved`, `rejected`, or `voided`), Winnow rejects the new submission with a `409 Conflict` error.

This process ensures that both edits and reclassifications are tracked without mutating existing audit logs, maintaining a single, unbroken chain of truth for every measurement event.

---

> **Important:** Trust adjustments (deltas) are now delivered exclusively via the `trust_delta` field in the webhook payload (Section 10) or by querying the `status_ledger` via the results endpoint. The client (Laravel) receives the delta and applies it atomically to `users.trust_level`.


> **Race-condition safeguard:** The `TrustAdjustment` response deliberately omits a `recommended_new_level` field. Returning a pre-computed new level would tempt the client to blindly overwrite its DB value, causing race conditions when parallel submissions produce concurrent deltas. The client **MUST** apply only the `recommended_delta` atomically, using the returned bounds to clamp the result (e.g., `UPDATE users SET trust_level = CLAMP(trust_level + delta, project_min_trust, project_max_trust) WHERE id = ?`). The trust scale boundaries (`project_min_trust`, `project_max_trust`) are project-specific and configured in the Winnow registry.

---

## 4. Error Responses — RFC 9457 Problem Details

All error responses use a consistent structure based on [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) (*Problem Details for HTTP APIs*, which obsoletes RFC 7807 in a backwards-compatible manner).

### Schema

```json
{
  "type": "https://winnow.example.com/errors/validation-error",
  "title": "Payload Validation Failed",
  "status": 422,
  "detail": "Stage 1 validation failed: 2 errors in tree measurement payload.",
  "instance": "/api/v1/submissions",
  "errors": [
    {
      "field": "payload.measurement.height",
      "message": "Value must be greater than 0.",
      "type": "value_error"
    },
    {
      "field": "payload.photos",
      "message": "At least 2 photos are required.",
      "type": "value_error"
    }
  ]
}
```

### Error Types

This table is the complete set of handlers registered in `app/api/errors.py`.

| HTTP Status | `type` suffix | When |
|---|---|---|
| `400` | `/errors/bad-request` | Malformed JSON, missing required envelope fields. |
| `401` | `/errors/missing-api-key` | No `X-API-Key` header on a protected endpoint (§0). |
| `401` | `/errors/invalid-api-key` | The presented key matches no registered project (§0). |
| `403` | `/errors/project-scope-mismatch` | The key's project differs from the project addressed (§0). |
| `403` | `/errors/project-disabled` | The key is valid but its project is suspended (§0). |
| `403` | `/errors/not-eligible` | Reviewer fails the tier's role/trust requirements (blocked role, trust below `min_trust`, or weight 0) or attempted to vote on their own submission (self-vote guard). |
| `404` | `/errors/submission-not-found` | Submission ID not found. |
| `409` | `/errors/already-finalized` | Vote or state change attempted on an already-finalized submission. |
| `409` | `/errors/duplicate-vote` | Legacy handler kept in `app/api/errors.py` (unused under Sprint 5 append-only latest-wins voting; see §9). |
| `409` | `/errors/submission-conflict` | New submission collides with a triplet already in a terminal state (§3b). |
| `422` | `/errors/validation-error` | Stage 1 Pydantic validation failure on envelope or payload. |
| `422` | `/errors/unknown-project` | `project_slug` not registered. Unreachable while project scoping is enabled — see §0. |
| `422` | `/errors/invalid-entity-type` | `entity_type` not in the project's `valid_entity_types` allowlist. |
| `500` | `/errors/internal` | Unexpected server error. |
| `501` | `/errors/not-implemented` | Endpoint exists but requires the DB persistence layer (Phase 2 stub). |

> **URI construction:** All `type` values are absolute URIs formed as `{PROBLEM_BASE_URI}/errors/{slug}` where `PROBLEM_BASE_URI` is configured in `Settings` (default: `https://winnow.example.com`). The `instance` field is omitted when not applicable, per RFC 9457 §3.3.
>
> **Response media type:** Every error is served as `application/problem+json`. `401` responses additionally carry `WWW-Authenticate`.

### Design Rationale (Why RFC 9457 Instead of FastAPI's Default Format)

- **Uniform, language-agnostic contract:** By default, FastAPI emits two incompatible error shapes — `{"detail": [{"loc": ..., "msg": ..., "type": ...}]}` (`HTTPValidationError`) for `422` and a bare `{"detail": "..."}` string for `HTTPException`. RFC 9457 replaces both with one standardized `application/problem+json` envelope across all `4xx`/`5xx` responses, matching Winnow's role as a framework-agnostic microservice consumed by non-Python clients (e.g. Laravel/PHP).
- **Machine-readable branching without string parsing:** Distinct `type` URIs let clients differentiate same-status business errors programmatically (e.g. `403 project-disabled` vs. `403 project-scope-mismatch` vs. `403 not-eligible`, or `409 already-finalized` vs. `409 submission-conflict`) while keeping `errors[]` as an RFC 9457 extension member for field-level `422` form feedback.
- **`type` URIs are identifiers, not required web pages:** Per RFC 9457 §3.1.1, clients compare `type` as a URI string and never dereference it at runtime; serving human-readable documentation at `{PROBLEM_BASE_URI}/errors/{slug}` is optional (`SHOULD`, not `MUST`) and can be added later without changing the API contract.
- **OpenAPI alignment:** `app/api/v1/router.py` and `app/main.py` explicitly register `ProblemDetail` (`application/problem+json`) on secured routes (`401`, `403`, `422`) so Swagger UI (`/docs`) and exported OpenAPI documents (`docs/integration/openapi.json`) match the runtime error contract instead of advertising FastAPI's unused `HTTPValidationError`.

---

## 5. Data Flow — Full Lifecycle (Laravel ↔ Winnow)

```mermaid
sequenceDiagram
    participant User as Citizen Scientist
    participant Laravel as Laravel Tree-App
    participant Winnow as Winnow (FastAPI)
    participant WinnowDB as Winnow PostgreSQL

    rect rgb(230, 243, 255)
    Note over User,WinnowDB: Phase 1 — Submission & Scoring
    User->>Laravel: Submit tree measurement via form
    Laravel->>Laravel: Client-side form validation (required fields, types)
    Laravel->>Laravel: Build envelope (metadata + user_context + payload)
    Laravel->>Winnow: POST /api/v1/submissions {envelope}

    Note over Winnow: Stage 1 — Validation (Pydantic)
    Winnow->>Winnow: Validate envelope structure
    Winnow->>Winnow: Resolve project → validate payload against schema
    alt Stage 1 fails
        Winnow-->>Laravel: 422 {validation errors}
    end

    Note over Winnow: Triplet Collision Check (Auto-supersede)
    Winnow->>WinnowDB: Find existing submission for triplet
    alt Already terminal
        Winnow-->>Laravel: 409 Conflict
    else Still pending
        Winnow->>Winnow: Link to prior ledger entry (supersedes FK)
    end

    Note over Winnow: Stage 2 + Stage 4 input — Scoring (Hₙ, Aₙ, Pₙ, Kₙ, Tₙ)
    Winnow->>WinnowDB: Persist submission + snapshots + status_ledger
    Winnow-->>Laravel: 201 {confidence_score, breakdown, required_validations, status, supersedes}
    Laravel->>Laravel: Route based on score + required_validations (render review queue)
    Laravel-->>User: Show preliminary result in UI
    end

    rect rgb(230, 255, 230)
    Note over User,WinnowDB: Phase 2 — Voting, Finalization & Async Trust Feedback
    User->>Laravel: Reviewer casts vote
    Laravel->>Winnow: POST /api/v1/submissions/{id}/votes {user_id, vote, user_trust_level, user_role}

    Note over Winnow: Stage 3 (Governance) + Stage 4 output (CTE trust_delta)
    Winnow->>WinnowDB: INSERT submission_votes; if threshold met: INSERT status_ledger + webhook_outbox
    Winnow-->>Laravel: 201 {vote_registered, current_votes, threshold_met, final_status}
    Winnow-->>Laravel: (Async OutboxWorker) POST {webhook_url} {event_id, user_id, new_status, trust_delta, …}
    Laravel->>Laravel: Apply trust_delta to users.trust_level (idempotent via event_id)
    Laravel-->>User: Updated status & trust level reflected in UI
    end

    rect rgb(255, 243, 230)
    Note over User,WinnowDB: Phase 3 — Task Query (Governance)
    User->>Laravel: Open "Review Queue" page
    Laravel->>Winnow: GET /api/v1/tasks/available?project_slug=tree-app&user_trust=50&user_role=citizen&user_id=<uuid>
    Winnow->>WinnowDB: Query active pending_review submissions (excluding user_id's own)
    Winnow->>Winnow: Apply governance policy (filter by eligibility)
    Winnow-->>Laravel: 200 {tasks: [{submission_id, entity_id, measurement_id, score, review_tiers, …}]}
    Laravel-->>User: Render eligible review tasks
    end
```

---

## 6. Task Query — Available Review Tasks (Governance)

This endpoint enables the client to ask Winnow: *"Which submissions are currently eligible for review by a user with Trust Level X?"*

Winnow filters its `submissions` table using the project's governance policy (registered in the registry). The client acts as a **Task Client** — it renders whatever Winnow permits.

### Endpoint

```
GET /api/v1/tasks/available?project_slug=tree-app&user_trust=50&user_role=citizen&user_id=<uuid>&entity_type=tree
```

### Query Parameters

| Parameter | Type | Required | Description |
|---|---|---|---|
| `project_slug` | string | Yes | Which project's submissions to query. |
| `user_trust` | int | Yes | The reviewer's current trust level (sent by the client). Scale is project-specific. |
| `user_role` | string | No | The reviewer's role. Project-specific (default: `"citizen"`). |
| `user_id` | UUID | No | Optional reviewer UUID. When supplied, submissions authored by this user are excluded from the queue (self-review prevention). Invalid UUIDs return `422` naming `user_id`. |
| `entity_type` | string | No | Optional filter to restrict tasks to a single registered `entity_type` within the project. Unknown values return `422 /errors/invalid-entity-type` with `field: "entity_type"`. |
| `entity_id` | UUID | No | Optional filter to restrict tasks to a single domain entity UUID (e.g. a specific tree). |
| `measurement_id` | list[UUID] | No | Optional repeatable filter (`?measurement_id=u1&measurement_id=u2`) matching any of the supplied measurement UUIDs. |
| `review_tier` | string | No | Optional filter matching tasks where at least one entry in `review_tiers` has this exact tier name (e.g. `peer_review`, `community_review`, `expert_review`). Non-matching names return an empty list with `total: 0`. |
| `page` | int | No | Page number for pagination (default: 1). |
| `per_page` | int | No | Items per page (default: 20, max: `TASK_PAGE_SIZE_MAX` from `Settings`, default 100). |

### Response (200 OK)

```json
{
  "tasks": [
    {
      "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
      "project_slug": "tree-app",
      "entity_type": "tree",
      "entity_id": "b8f9e0d1-2a3b-4c5d-6e7f-8a9b0c1d2e3f",
      "measurement_id": "c1d2e3f4-5a6b-7c8d-9e0f-1a2b3c4d5e6f",
      "confidence_score": 67.5,
      "review_tiers": [
        {
          "threshold_score": 2,
          "role_configs": {
            "citizen": {"weight": 1, "min_trust": 50},
            "expert": {"weight": 2, "min_trust": 0}
          },
          "default_config": {"weight": 1, "min_trust": 50},
          "blocked_roles": ["guest", "banned"],
          "review_tier": "community_review"
        }
      ],
      "votes": [],
      "submitted_at": "2026-03-10T17:30:01Z"
    }
  ],
  "total": 1,
  "page": 1,
  "per_page": 20,
  "available_tiers": ["community_review", "expert_review"]
}
```

> **Note:** A task will only appear in the list if the user passes the `get_vote_weight()` eligibility check for at least one of the applicable `review_tiers` (and, when `user_id` is supplied, is not the submission's own author). Winnow applies this governance logic server-side. The client never needs to implement this logic.

### Response Schema (Conceptual)

```python
# app/schemas/tasks.py  (conceptual)

class TaskItem(BaseModel):
    submission_id: UUID
    project_slug: str
    entity_type: str
    entity_id: UUID
    measurement_id: UUID
    confidence_score: float
    review_tiers: list[RequiredValidations]
    active_votes: list[ActiveVoteItem] = Field(serialization_alias="votes")
    submitted_at: AwareDatetime           # timezone-aware ISO-8601 timestamp

class TaskListResponse(BaseModel):
    tasks: list[TaskItem]
    total: int
    page: int
    per_page: int
    available_tiers: list[str] = Field(default_factory=list)
```

---

## 7. Querying Results

### Endpoint

```
GET /api/v1/results/{submission_id}
```

### Response

Returns the `ScoringResultResponse` schema for the submission's current state — including `status`, `confidence_score`, `breakdown`, `required_validations` (the list of applicable review tiers), and `active_votes`. There is no separate finalization endpoint or schema: since Sprint 5 the `status_ledger` is the single source of truth, and this one response reflects whatever state the submission has reached. Finalization *events* are pushed to the client via webhook (§10) rather than polled.

### List Endpoint *(planned / not implemented in prototype)*

```
GET /api/v1/results?project_slug=tree-app&status=pending_review&page=1&per_page=20
```

---

## 8. Questions & Assumptions

> These are documented here for discussion; they do not block the initial prototype.

1. **Authentication between Laravel and Winnow:** ✅ **Resolved (Sprint 6).** Implemented as a per-project API key in the `X-API-Key` header, with project-scope enforcement on every data endpoint — see **§0**. A more robust mechanism (mutual TLS, OAuth2 client credentials) remains the Phase 2 path.

2. **Photo handling:** Winnow does **not** receive raw image files. The Laravel app uploads photos to its own storage; only URLs are passed in the payload. Future ML-based image validation could fetch images on demand.

3. **Submission types:** ✅ **Implemented (Sprint 6.3).** Each project registers an explicit `entities: dict[str, EntityConfig]` map (see `ADR-REG-001` in [02_architecture_patterns.md](02_architecture_patterns.md) and the standalone reference `examples/ecology_app/`), allowing distinct Stage 1 schemas, Stage 2 scoring pipelines/weights, thresholds, and governance tiers per `entity_type` within the same project. For the `tree-app` client prototype, `tree` remains the single configured type.

4. **Species reference data:** The allometric coefficients (`a`–`g`) from `tree_species` are sent in the payload so Winnow can compute plausibility without accessing the Laravel database. If this data rarely changes, a caching mechanism on Winnow's side could be considered.

5. **Idempotency:** The `submission_id` is generated by the client (Laravel). If a submission with the same ID is sent twice, Winnow returns the existing result rather than re-processing (idempotent POST). Outbound webhooks are idempotent from the client's side via `event_id` (§10.3).

6. **Synchronous flow (Phase 1):** Submission scoring is synchronous (request → response). If scoring becomes slow (e.g., ML inference), a future Phase 2 iteration could accept the submission with `202 Accepted` and deliver results via the existing webhook channel.

7. **Trust Advisor as recommendation:** The `trust_delta` carried on the finalization webhook is advisory. Laravel owns the `trust_level` field and has the final say on whether to apply the delta. This avoids dual-write consistency issues.

8. **Data corrections:** If the original data in Laravel is corrected after submission, the client should send a **new submission** to Winnow with the corrected data. The old submission and its score remain as an immutable historical record. Winnow stores submissions, not entities.

---

## 9. Governance Engine — Multi-Vote Flow (Sprint 2.5, upgraded Sprint 5)

> **Architecture Pivot:** Winnow no longer delegates vote collection to the client. Instead of the client sending a single `PATCH /final-status`, individual reviewers submit votes to Winnow via a dedicated endpoint. Winnow tracks votes append-only (latest-wins per `(submission_id, user_id)` — reviewers may change their vote while a submission is still `pending_review`), blocks self-voting, evaluates accumulated votes against the submission's `required_validations`, and automatically transitions the submission's status when the governance threshold is met.

### 9.1 Voting Endpoint

```
POST /api/v1/submissions/{submission_id}/votes
Content-Type: application/json
X-API-Key: <project api key>          # required — see §0
```

#### Request Body

```json
{
  "user_id": "d4e5f6a7-b8c9-0d1e-2f3a-4b5c6d7e8f90",
  "vote": "approve",
  "user_trust_level": 65,
  "user_role": "citizen",
  "note": "Measurement looks consistent with the photos."
}
```

#### Request Schema (Conceptual)

```python
class VoteRequest(BaseModel):
    user_id: UUID
    vote: Literal["approve", "reject", "voided"]
    user_trust_level: int = Field(ge=0)     # reviewer's current trust level (from wire)
    user_role: str = Field(min_length=1)    # reviewer's role in the client system
    note: str | None = None                 # optional reviewer comment
```

#### Response (201 Created — vote accepted, threshold NOT yet met)

```json
{
  "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "vote_registered": true,
  "current_votes": {
    "approve": 1,
    "reject": 0
  },
  "threshold_met": false,
  "final_status": null,
  "message": "Vote recorded. 1 more approval(s) needed."
}
```

#### Response (201 Created — vote accepted, threshold MET → auto-finalization triggered)

```json
{
  "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "vote_registered": true,
  "current_votes": {
    "approve": 2,
    "reject": 0
  },
  "threshold_met": true,
  "final_status": "approved",
  "message": "Threshold met. Submission finalized as 'approved'. Webhook notification queued."
}
```

#### Response Schema (Conceptual)

```python
class VoteTally(BaseModel):
    approve: int = Field(ge=0)
    reject: int = Field(ge=0)

class VoteResponse(BaseModel):
    submission_id: UUID
    vote_registered: bool
    current_votes: VoteTally
    threshold_met: bool
    final_status: Literal["approved", "rejected"] | None
    message: str
```

#### Error Responses

| HTTP Status | `type` suffix | When |
|---|---|---|
| `404` | `/errors/submission-not-found` | `submission_id` does not exist. |
| `409` | `/errors/already-finalized` | The submission has already reached a terminal status. |
| `403` | `/errors/not-eligible` | The reviewer does not meet the trust/role requirements for any applicable tier, **or** `user_id` matches the submission's author (self-voting is blocked for normal votes; `PATCH /override` bypasses this check). |
| `422` | `/errors/validation-error` | Request body validation failure. |

### 9.2 Threshold Evaluation Logic — Role Configs Pattern (Dynamic Governance)

Winnow evaluates accumulated votes using a **role-weights accumulation** model. Instead of a
flat `min_validators` count, each tier carries a `threshold_score` and a `role_configs` map.
The voting service sums `role_configs[voter_role].weight` for all eligible votes; when the accumulated
weight meets `threshold_score`, the submission is auto-finalised.

This eliminates all hardcoded role checks from the service layer — the service is purely
math-agnostic (Rule 3: Configuration is King).

```python
Given:
  - required = submission.review_tiers[i]  (RequiredValidations tier)
  - votes    = all active votes for this submission

# Helper to resolve config for a given role
def get_config(role):
    if role in required.blocked_roles:
        return None
    return required.role_configs.get(role, required.default_config)

approve_weight = 0
reject_weight = 0

for v in votes:
    config = get_config(v.user_role)
    if config is None:
        continue  # Blocked or no default config fallback
        
    # Check if user meets the minimum trust for their role to vote
    if v.user_trust_level >= config.min_trust and config.weight > 0:
        if v.vote == "approve":
            approve_weight += config.weight
        elif v.vote == "reject":
            reject_weight += config.weight

IF approve_weight >= required.threshold_score:
    → finalize as "approved", compute CTE trust_delta, queue webhook
ELIF reject_weight >= required.threshold_score:
    → finalize as "rejected", compute CTE trust_delta, queue webhook
ELSE:
    → remain "pending_review", no action
```

### 9.3 Superseded Status — Handled Automatically

The old `PATCH /final-status` and `PATCH /supersede` routes have been **removed**. The client (Laravel) no longer needs to explicitly mark a submission as superseded. Instead, Winnow handles this automatically during `POST /submissions` if a triplet collision is detected (see §3b).

Voting-driven finalisation (`approved`/`rejected`) remains the primary way to reach a terminal state via the voting endpoint.

---

## 10. Webhook Callback — Event-Driven Lifecycle Notification

**Every** `status_ledger` INSERT produces a webhook event — not only terminal transitions. That includes `submission.created`, `submission.superseded`, `submission.reclassified`, and `submission.withdrawn` alongside the finalization events `submission.approved`, `submission.rejected`, `submission.auto_approved`, `submission.auto_rejected`, `submission.admin_overridden`, and `submission.rescored`. A client that only cares about outcomes should filter on `event_type` rather than assume only terminal events arrive.

Delivery is asynchronous, via the outbox worker (§10.3).

### 10.1 Webhook Payload (StatusLedgerWebhookPayload)

```
POST {target_url}
Content-Type: application/json
X-Winnow-Event: submission.approved
X-Winnow-Delivery: 9f8e7d6c-5b4a-3210-fedc-ba9876543210
```

`X-Winnow-Event` repeats the payload's `event_type`, so a client can route without parsing the body. `X-Winnow-Delivery` is the `webhook_outbox` row id and is **stable across retries of the same event** — useful for correlating duplicate deliveries in client logs. For idempotency, deduplicate on the payload's `event_id` (see §10.3).

```json
{
  "event_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
  "event_type": "submission.approved",
  "occurred_at": "2026-03-11T09:15:00Z",
  "project_slug": "tree-app",
  "submission_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "entity_type": "tree",
  "entity_id": "b8f9e0d1-2a3b-4c5d-6e7f-8a9b0c1d2e3f",
  "measurement_id": "c1d2e3f4-5a6b-7c8d-9e0f-1a2b3c4d5e6f",
  "user_id": "7e6d5c4b-3a29-1807-6543-210fedcba987",
  "new_status": "approved",
  "supersedes": "e4f5a6b7-c8d9-0e1f-2a3b-4c5d6e7f8a9b",
  "supersede_reason": "voting_concluded",
  "trust_delta": 5,
  "confidence_score": 67.5
}
```

### 10.2 Webhook Response Contract

The client must respond with **any `2xx`** to acknowledge receipt. Any non-2xx response, connection failure, or timeout (`WEBHOOK_DELIVERY_TIMEOUT_SECONDS`, default 10s) is treated as a delivery failure and triggers a retry. The response body is ignored.

Handlers should be **fast and idempotent**: acknowledge first, process afterwards. A client that does slow work before responding will hit the delivery timeout and receive the same event again.

### 10.3 Guaranteed Delivery — Transactional Outbox Pattern

Networks are unreliable. Winnow uses a **Transactional Outbox** pattern to guarantee webhook delivery:

```mermaid
sequenceDiagram
    participant VotingService
    participant DB as Winnow DB
    participant OutboxWorker as Outbox Worker
    participant Client as Laravel (Webhook URL)

    Note over VotingService,DB: Step 1 — Atomic state change + outbox insert
    VotingService->>DB: BEGIN TRANSACTION
    VotingService->>DB: INSERT INTO status_ledger (status='approved')
    VotingService->>DB: INSERT INTO webhook_outbox (payload, target_url, status='pending')
    VotingService->>DB: COMMIT

    Note over OutboxWorker,Client: Step 2 — Async delivery with retries
    OutboxWorker->>DB: Reclaim stale 'processing' entries → 'failed'
    OutboxWorker->>DB: Claim due entries → 'processing', attempts += 1 (COMMIT)
    OutboxWorker->>Client: POST {target_url} {payload}
    alt Client responds 2xx
        OutboxWorker->>DB: UPDATE webhook_outbox SET status = 'delivered'
    else Client down or non-2xx, budget remains
        OutboxWorker->>DB: UPDATE SET status = 'failed', next_retry_at = now() + backoff
    else Attempt budget exhausted
        OutboxWorker->>DB: UPDATE SET status = 'dead'
    end
```

The claim commits **before** the HTTP call, so no database transaction is ever held open across a network round-trip:

```sql
SELECT id FROM webhook_outbox
WHERE status IN ('pending', 'failed')
  AND (next_retry_at IS NULL OR next_retry_at <= :now)
ORDER BY created_at ASC
LIMIT :batch_size
FOR UPDATE SKIP LOCKED;          -- PostgreSQL only
```

#### Outbox Entry States

| Status | Meaning |
|---|---|
| `pending` | Inserted atomically with the state change. Awaiting first delivery attempt. |
| `processing` | Claimed by a worker and currently being sent. `SKIP LOCKED` prevents concurrent workers claiming the same row. |
| `delivered` | Client acknowledged receipt (2xx). **Terminal.** |
| `failed` | Last attempt failed; will be retried once `next_retry_at` has passed. |
| `dead` | Attempt budget exhausted. **Terminal** — requires manual intervention. |

An entry left in `processing` by a crashed worker is requeued to `failed` once its `updated_at` is older than `WEBHOOK_STALE_PROCESSING_SECONDS` (default 300s). This is the outbox's only crash-recovery path.

#### Retry Strategy

- **Configured back-off schedule** with jitter: `30s → 1m → 2m → 5m → 15m → 1h`, the final value repeating as a cap (`WEBHOOK_RETRY_SCHEDULE_SECONDS`). Each delay is perturbed by ±`WEBHOOK_RETRY_JITTER_RATIO` to avoid a thundering herd.
- **Attempt budget** is per project (`ProjectRegistryEntry.webhook_max_attempts`, falling back to `WEBHOOK_MAX_ATTEMPTS`, default 5) and is **snapshotted onto the row at enqueue time**.
- `attempts` is incremented when an entry is *claimed*, not after the response, so a worker killed mid-delivery cannot cause an unbounded retry loop.
- After the budget is exhausted the entry becomes `dead` and the failure is logged at ERROR with the truncated `last_error`. There is no dead-letter drain endpoint yet (risk **R11**).

#### Delivery Semantics

Delivery is **at-least-once**. A crash between the client's 2xx and Winnow's commit re-delivers the event. **Clients must deduplicate on `event_id`** — the `status_ledger` row id, stable for the lifetime of that event.

> **Why Transactional Outbox over a direct HTTP call?** If Winnow finalized the submission and then the webhook call failed, the submission would be finalized while the client was never notified — an inconsistent state. The outbox creates the event **atomically** with the state change, guaranteeing every transition produces a delivery attempt.
>
> **Why an in-process async worker rather than Celery/Redis?** The database is already the queue and already transactional; a broker could not join the ledger transaction, so the outbox table would be required anyway. Full ADR, rejected alternatives, and accepted consequences: [`02_architecture_patterns.md` §5b](02_architecture_patterns.md).

---

## 11. Updated Data Flow — Full Lifecycle with Voting & Webhooks

```mermaid
sequenceDiagram
    participant User as Citizen Scientist
    participant Laravel as Laravel Tree-App
    participant Winnow as Winnow (FastAPI)
    participant WinnowDB as Winnow PostgreSQL

    rect rgb(230, 243, 255)
    Note over User,WinnowDB: Phase 1 — Submission & Scoring
    User->>Laravel: Submit tree measurement via form
    Laravel->>Winnow: POST /api/v1/submissions {envelope} + X-API-Key
    Winnow->>WinnowDB: Persist submission + scoring result (pending_review)
    Winnow-->>Laravel: 201 {confidence_score, breakdown, required_validations}
    Laravel-->>User: Show preliminary result + review requirements
    end

    rect rgb(230, 255, 230)
    Note over User,WinnowDB: Phase 2 — Multi-Vote Collection & Auto-Finalization
    User->>Laravel: Reviewer opens review queue
    Laravel->>Winnow: GET /api/v1/tasks/available?project_slug=tree-app&user_trust=65&user_role=citizen
    Winnow-->>Laravel: 200 {tasks: [...eligible submissions...]}
    Laravel-->>User: Render eligible review tasks

    User->>Laravel: Reviewer approves submission
    Laravel->>Winnow: POST /api/v1/submissions/{id}/votes {user_id, vote: "approve", trust: 65}
    Winnow->>WinnowDB: INSERT vote + evaluate threshold
    alt Threshold NOT met
        Winnow-->>Laravel: 201 {threshold_met: false, message: "1 more needed"}
    else Threshold MET → auto-finalize
        Winnow->>WinnowDB: INSERT status_ledger (approved) + INSERT webhook_outbox
        Winnow-->>Laravel: 201 {threshold_met: true, final_status: "approved"}
    end
    end

    rect rgb(255, 243, 230)
    Note over User,WinnowDB: Phase 3 — Webhook Notification (Async)
    Winnow->>Winnow: Outbox worker claims the entry → 'processing'
    Winnow->>Laravel: POST {target_url} {event_type: "submission.approved", trust_delta: 5}
    Laravel->>Laravel: Deduplicate on event_id, apply trust delta to users.trust_level
    Laravel-->>Winnow: 200 OK (acknowledged)
    Winnow->>WinnowDB: UPDATE webhook_outbox SET status = 'delivered'
    end
```