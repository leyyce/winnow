"""
Application settings loaded from environment variables via pydantic-settings.
All values are read from environment variables (or a .env file) at startup.
No magic numbers live here — project-specific thresholds belong in the
registry (``ProjectRegistryEntry``), not in application settings.

DATABASE_URL is built dynamically from individual POSTGRES_* variables so
that Docker Compose, Kubernetes, and CI environments can inject credentials
without constructing a DSN manually. The ``asyncpg`` driver is used in
production; tests substitute ``aiosqlite`` by overriding the FastAPI
``get_db`` dependency directly — the URL is never overridden in code.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §3
* Database:     docs/architecture/05_database_design.md §6 (step 6)
"""
from __future__ import annotations

from pydantic import Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Application-wide settings resolved from environment variables.

    All fields with defaults are safe to omit in development. Fields without
    defaults must be supplied via the environment or a .env file.

    DATABASE_URL is a computed property assembled from the individual
    POSTGRES_* fields so that no DSN needs to be constructed outside this
    class.  Override POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB,
    POSTGRES_USER, and POSTGRES_PASSWORD to point at any PostgreSQL instance.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Application ───────────────────────────────────────────────────────────
    APP_NAME: str = Field(default="winnow", description="Human-readable application name.")
    DEBUG: bool = Field(default=False, description="Enable debug mode (verbose logging, reloader).")

    # ── Database connection components ────────────────────────────────────────
    # Individual variables match those set by the ``db`` service in both
    # compose.yaml and compose.dev.yaml, enabling zero-config local dev.
    POSTGRES_HOST: str = Field(
        default="localhost",
        description="PostgreSQL host (service name in Docker Compose, IP/hostname elsewhere).",
    )
    POSTGRES_PORT: int = Field(
        default=5432,
        description="PostgreSQL port.",
    )
    POSTGRES_DB: str = Field(
        default="winnow",
        description="PostgreSQL database name.",
    )
    POSTGRES_USER: str = Field(
        default="winnow",
        description="PostgreSQL user.",
    )
    POSTGRES_PASSWORD: str = Field(
        default="winnow",
        description=(
            "PostgreSQL password. "
            "Must be overridden in production via POSTGRES_PASSWORD env var or .env file."
        ),
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def DATABASE_URL(self) -> str:
        """
        Async SQLAlchemy DSN assembled from individual POSTGRES_* variables.

        Uses the ``asyncpg`` driver for PostgreSQL. Tests substitute their
        own engine via FastAPI's ``dependency_overrides`` — this URL is
        never used in the test suite.
        """
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    # ── API auth ──────────────────────────────────────────────────────────────
    # Project API keys are NOT configured here — each project's key lives in the
    # ``projects`` table (hashed) and is managed via the ``winnow`` CLI.
    API_KEY_HEADER: str = Field(
        default="X-API-Key",
        description="Name of the HTTP header carrying the project API key.",
    )
    API_KEY_ENFORCE_PROJECT_SCOPE: bool = Field(
        default=True,
        description=(
            "Reject requests whose target project differs from the project that "
            "owns the presented API key (403 project-scope-mismatch). Disable only "
            "for debugging — it is the sole tenant-isolation mechanism."
        ),
    )

    # ── Webhook outbox delivery ───────────────────────────────────────────────
    # Retry *policy* is infrastructure configuration and lives here; the retry
    # *budget* (max_attempts) is per-project and comes from the registry, with
    # WEBHOOK_MAX_ATTEMPTS as the fallback (Rule 3).
    WEBHOOK_WORKER_ENABLED: bool = Field(
        default=True,
        description="Start the background outbox delivery worker in the FastAPI lifespan.",
    )
    WEBHOOK_WORKER_POLL_INTERVAL_SECONDS: float = Field(
        default=5.0,
        gt=0,
        description="Seconds the outbox worker sleeps between delivery cycles.",
    )
    WEBHOOK_WORKER_BATCH_SIZE: int = Field(
        default=20,
        ge=1,
        description="Maximum number of outbox entries claimed per delivery cycle.",
    )
    WEBHOOK_DELIVERY_TIMEOUT_SECONDS: float = Field(
        default=10.0,
        gt=0,
        description="HTTP timeout for a single outbound webhook delivery attempt.",
    )
    WEBHOOK_MAX_ATTEMPTS: int = Field(
        default=5,
        ge=1,
        description=(
            "Fallback delivery attempt budget, used when a project does not set "
            "webhook_max_attempts. Snapshotted onto each outbox row at enqueue time."
        ),
    )
    WEBHOOK_RETRY_SCHEDULE_SECONDS: list[int] = Field(
        default_factory=lambda: [30, 60, 120, 300, 900, 3600],
        min_length=1,
        description=(
            "Back-off delay per attempt number (1-based). The final element repeats "
            "for any further attempts. Parsed from the environment as JSON, "
            "e.g. WEBHOOK_RETRY_SCHEDULE_SECONDS=[30,60,120]."
        ),
    )
    WEBHOOK_RETRY_JITTER_RATIO: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description=(
            "Random jitter applied to each back-off delay as a +/- fraction of the "
            "scheduled value, avoiding a thundering herd of synchronised retries."
        ),
    )
    WEBHOOK_STALE_PROCESSING_SECONDS: int = Field(
        default=300,
        ge=1,
        description=(
            "Age after which an entry stuck in 'processing' (worker crashed mid-"
            "delivery) is reclaimed and requeued for another attempt."
        ),
    )
    WEBHOOK_LAST_ERROR_MAX_CHARS: int = Field(
        default=500,
        ge=1,
        description="Truncation limit for last_error, so an HTML error page cannot bloat the row.",
    )

    # ── RFC 7807 problem base URI ─────────────────────────────────────────────
    PROBLEM_BASE_URI: str = Field(
        default="https://winnow.example.com",
        description=(
            "Base URI prepended to all RFC 7807 problem type strings, "
            "e.g. 'https://winnow.example.com/errors/validation-error'. "
            "Override per environment to match the deployed hostname."
        ),
    )

    # ── Pagination ────────────────────────────────────────────────────────────
    TASK_PAGE_SIZE_MAX: int = Field(
        default=100,
        ge=1,
        description="Maximum allowed value for the per_page query parameter on task list endpoints.",
    )


# ── Module-level singleton — import this in services and API modules ──────────
settings = Settings()
