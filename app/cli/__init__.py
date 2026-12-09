"""
``winnow`` command-line interface.

Operator tooling that runs outside the HTTP server: scaffolding a new project's
code, and managing the credentials and operational config in ``projects``.

Commands own their own database sessions via ``db.session.session_scope()``,
exactly as the outbox worker does — the CLI is a third entry point alongside
``api/`` and ``workers/``, and like them it drives ``services/`` rather than
touching models directly.

Usage::

    uv run winnow project --help
"""
