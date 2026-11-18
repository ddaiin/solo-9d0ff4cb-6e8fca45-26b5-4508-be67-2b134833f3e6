"""Domain errors mapped to HTTP responses in main.py."""
from __future__ import annotations


class GraphError(Exception):
    """Graph payload is structurally invalid (unknown reference, cycle, ...)."""

    status_code = 422
    code = "invalid_graph"


class ReportConflict(Exception):
    """Same seq with different content, or stale (lower) seq."""

    status_code = 409
    code = "conflict"


class UnknownService(Exception):
    """Report references a service that is not in the current graph."""

    status_code = 404
    code = "unknown_service"


class NoGraph(Exception):
    """No dependency graph has been committed yet in this environment."""

    status_code = 409
    code = "no_graph"


class InvalidCredentials(Exception):
    """The supplied environment credential is unknown."""

    status_code = 401
    code = "invalid_credentials"


class EnvironmentExists(Exception):
    """An environment with the requested name already exists."""

    status_code = 409
    code = "environment_exists"


class AdminAuthRequired(Exception):
    """Environment creation is protected but the admin token is missing/wrong."""

    status_code = 401
    code = "admin_auth_required"
