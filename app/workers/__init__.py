"""
Background workers — long-running loops that run alongside the HTTP server.

Workers sit *outside* the request cycle: they own their own database sessions
and issue their own commits, which is why they are not part of ``app/services/``
(where every function receives a session and never commits).  Nothing in the
application imports this package except ``app/main.py``, which starts and
cancels workers in the FastAPI lifespan.

Dependency direction: ``workers/ → services/, db/, core/``.
"""
