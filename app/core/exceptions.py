"""
Domain exception hierarchy for Winnow.

All application services raise these domain-specific exceptions exclusively.
The API layer (``app/api/errors.py``) catches them and translates each to the
correct RFC 7807 ``ProblemDetail`` HTTP response.

This enforces the layer contract: services never import from ``fastapi`` and
never know about HTTP status codes.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §3
"""

from __future__ import annotations


class WinnowError(Exception):
    """Base class for all Winnow domain exceptions."""


class ProjectNotFoundError(WinnowError):
    """
    Raised when a ``project_id`` is not registered in the registry.

    Replaces bare ``KeyError`` so the API error handler can target this
    specific exception without accidentally catching unrelated key misses.
    """

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        super().__init__(f"Project '{project_id}' is not registered.")


class NotImplementedYetError(WinnowError):
    """
    Raised by stub service methods that require the DB persistence layer.

    Replaces ``fastapi.HTTPException(501)`` in service code so that services
    remain fully decoupled from the HTTP transport layer.
    """

    def __init__(self, feature: str) -> None:
        self.feature = feature
        super().__init__(f"{feature} is not yet implemented (requires DB persistence layer).")


class SubmissionNotFoundError(WinnowError):
    """Raised when a submission_id does not exist in the store."""

    def __init__(self, submission_id: object) -> None:
        self.submission_id = submission_id
        super().__init__(f"Submission '{submission_id}' not found.")


class DuplicateVoteError(WinnowError):
    """Raised when the same user_id attempts to vote twice on the same submission."""

    def __init__(self, submission_id: object, user_id: object) -> None:
        self.submission_id = submission_id
        self.user_id = user_id
        super().__init__(
            f"User '{user_id}' has already voted on submission '{submission_id}'."
        )


class AlreadyFinalizedError(WinnowError):
    """Raised when a vote or status change is attempted on an already-finalized submission."""

    def __init__(self, submission_id: object, current_status: str) -> None:
        self.submission_id = submission_id
        self.current_status = current_status
        super().__init__(
            f"Submission '{submission_id}' is already finalized "
            f"with status '{current_status}'."
        )


class NotEligibleError(WinnowError):
    """Raised when a reviewer does not meet the trust/role requirements for a submission."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Reviewer is not eligible: {reason}")


class InvalidEntityTypeError(WinnowError):
    """
    Raised when the envelope's entity_type is not in the project's valid_entity_types.

    Mapped to HTTP 422 Unprocessable Entity at the API layer so the client
    receives a clear, field-level validation error.
    """

    def __init__(
        self,
        entity_type: str,
        project_id: str,
        valid_types: list[str],
        *,
        field: str = "metadata.entity_type",
    ) -> None:
        self.entity_type = entity_type
        self.project_id = project_id
        self.valid_types = valid_types
        self.field = field
        super().__init__(
            f"Entity type '{entity_type}' is not valid for project '{project_id}'. "
            f"Accepted types: {valid_types}."
        )


class AuthenticationError(WinnowError):
    """
    Base class for API-key authentication failures.

    Concrete subclasses each get their own handler in ``app/api/errors.py`` so
    the RFC 7807 ``type`` slug distinguishes "no credential presented" from
    "credential presented but unknown".
    """


class MissingApiKeyError(AuthenticationError):
    """Raised when a protected endpoint is called with no API key header."""

    def __init__(self, header_name: str) -> None:
        self.header_name = header_name
        super().__init__(f"Missing '{header_name}' header.")


class InvalidApiKeyError(AuthenticationError):
    """Raised when the presented API key matches no registered project."""

    def __init__(self) -> None:
        super().__init__("The provided API key is not valid for any registered project.")


class ProjectDisabledError(WinnowError):
    """
    Raised when a valid API key belongs to a project that has been suspended.

    Distinct from ``InvalidApiKeyError`` on purpose: the caller has already
    proven they hold a genuine key, so naming the reason leaks nothing and makes
    the 403 actionable instead of an inscrutable 401.
    """

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        super().__init__(
            f"Project '{project_id}' is disabled. Re-enable it with "
            f"'winnow project enable {project_id}'."
        )


class ProjectScopeMismatchError(WinnowError):
    """
    Raised when an authenticated project addresses another project's data.

    Winnow is multi-tenant: an API key authenticates exactly one project, and
    every request must stay inside that project's scope.  Mapped to HTTP 403.

    When ``requested_project_id`` is omitted (e.g. a UUID-based ownership check
    on a stored submission), the message avoids leaking the foreign project's
    internal UUID across the wire (ADR-DB-012).
    """

    def __init__(
        self,
        authenticated_project_id: str,
        requested_project_id: str | None = None,
    ) -> None:
        self.authenticated_project_id = authenticated_project_id
        self.requested_project_id = requested_project_id
        if requested_project_id is not None:
            message = (
                f"API key is scoped to project '{authenticated_project_id}' and cannot "
                f"access resources belonging to project '{requested_project_id}'."
            )
        else:
            message = (
                f"API key is scoped to project '{authenticated_project_id}' and cannot "
                "access resources belonging to another project."
            )
        super().__init__(message)


class ConflictError(WinnowError):
    """
    Raised when a new submission targets a triplet whose latest scoring result
    is already in a terminal state (approved / rejected / voided / superseded).

    Preserves audit integrity — finalized measurements may not be overwritten.
    Mapped to HTTP 409 Conflict at the API layer.
    """

    def __init__(self, submission_id: object, current_status: str) -> None:
        self.submission_id = submission_id
        self.current_status = current_status
        super().__init__(
            f"Cannot supersede submission '{submission_id}': it is already in "
            f"terminal state '{current_status}'. Submit a new measurement instead."
        )
