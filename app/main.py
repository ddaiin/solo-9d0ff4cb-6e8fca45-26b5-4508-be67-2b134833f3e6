"""FastAPI application: environment-isolated dependency-alert API."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from .auth import current_environment
from .database import init_db, read_tx, write_tx
from .environments import Environment, create_environment, require_admin_token
from .errors import (
    AdminAuthRequired,
    EnvironmentExists,
    GraphError,
    InvalidCredentials,
    NoGraph,
    ReportConflict,
    UnknownService,
)
from .graph_service import classify_alerts, get_graph, replace_graph
from .report_service import submit_report
from .schemas import (
    AlertsResponse,
    EnvironmentCreate,
    EnvironmentCreated,
    EnvironmentInfo,
    GraphPayload,
    GraphResponse,
    ReplaceResponse,
    ReportPayload,
    ReportResponse,
    ResetResponse,
)

DESCRIPTION = """\
Dependency graph + fault/recovery reports with per-service monotonic sequence
numbers and upstream-root-cause alert suppression.

## Environments

Every environment owns an independent graph, service state and event history.
Two environments may use the same service names and the same report sequence
numbers without ever seeing each other's data.

1. `POST /environments` creates an environment and returns its **access token
   exactly once**. The token is stored only as a SHA-256 digest.
2. Send that token as `X-Environment-Token: <token>` (or
   `Authorization: Bearer <token>`) on every graph, report, alert and reset
   call. Use the **Authorize** button above to set it for the whole Swagger UI.
3. **Omitting the token uses the `default` environment**, which is where
   databases created by older versions are migrated. This keeps unauthenticated
   legacy clients working.
4. An unknown or malformed token is rejected with `401`; it never falls back to
   another environment.
"""


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Dependency Alert API",
    version="2.0.0",
    description=DESCRIPTION,
    lifespan=lifespan,
)


def _error(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,  # type: ignore[attr-defined]
        content={"error": exc.code, "detail": str(exc)},  # type: ignore[attr-defined]
        headers={"WWW-Authenticate": "Bearer"} if isinstance(
            exc, InvalidCredentials
        ) else None,
    )


@app.exception_handler(GraphError)
async def _graph_error(_: Request, exc: GraphError):
    return _error(exc)


@app.exception_handler(ReportConflict)
async def _conflict(_: Request, exc: ReportConflict):
    return _error(exc)


@app.exception_handler(UnknownService)
async def _unknown(_: Request, exc: UnknownService):
    return _error(exc)


@app.exception_handler(NoGraph)
async def _no_graph(_: Request, exc: NoGraph):
    return _error(exc)


@app.exception_handler(InvalidCredentials)
async def _bad_credentials(_: Request, exc: InvalidCredentials):
    return _error(exc)


@app.exception_handler(EnvironmentExists)
async def _environment_exists(_: Request, exc: EnvironmentExists):
    return _error(exc)


@app.exception_handler(AdminAuthRequired)
async def _admin_auth(_: Request, exc: AdminAuthRequired):
    return _error(exc)


@app.post(
    "/environments",
    response_model=EnvironmentCreated,
    status_code=201,
    tags=["environments"],
)
def create_environment_endpoint(
    payload: EnvironmentCreate, request: Request
) -> EnvironmentCreated:
    """Create an isolated environment and return its access token **once**.

    The plaintext token is never retrievable again; only its digest is stored,
    so it keeps working across application and database restarts.

    If the server was started with ``ALERT_ADMIN_TOKEN``, this endpoint
    requires that value in ``X-Admin-Token``.  Without that variable it is
    open, which is convenient for local use and Swagger demos.
    """
    require_admin_token(request.headers.get("X-Admin-Token"))
    return EnvironmentCreated(**create_environment(payload.name))


@app.get(
    "/environments/me",
    response_model=EnvironmentInfo,
    tags=["environments"],
)
def environment_info(
    env: Environment = Depends(current_environment),
) -> EnvironmentInfo:
    """Show which environment the presented credential belongs to."""
    with read_tx() as conn:
        is_default = conn.execute(
            "SELECT is_default FROM environments WHERE id = ?", (env.id,)
        ).fetchone()["is_default"]
    return EnvironmentInfo(id=env.id, name=env.name, is_default=bool(is_default))


@app.post("/graph", response_model=ReplaceResponse, status_code=200, tags=["graph"])
def put_graph(
    payload: GraphPayload,
    env: Environment = Depends(current_environment),
) -> ReplaceResponse:
    """Replace the calling environment's **whole** dependency graph.

    Invalid payloads (cycles, unknown references, duplicate names/edges) are
    rejected and the previously committed graph is retained.  States of
    same-named services in the same environment survive the replacement.
    """
    return ReplaceResponse(environment_id=env.id, **replace_graph(env.id, payload))


@app.get("/graph", response_model=GraphResponse, tags=["graph"])
def read_graph(env: Environment = Depends(current_environment)) -> GraphResponse:
    """Return the currently committed graph of the calling environment."""
    return get_graph(env.id, env.name)


@app.post("/reports", response_model=ReportResponse, status_code=200, tags=["reports"])
def post_report(
    payload: ReportPayload,
    env: Environment = Depends(current_environment),
) -> ReportResponse:
    """Report a service fault or recovery with a per-service increasing seq."""
    return ReportResponse(
        environment_id=env.id, **submit_report(env.id, payload)
    )


@app.get("/alerts", response_model=AlertsResponse, tags=["alerts"])
def read_alerts(env: Environment = Depends(current_environment)) -> AlertsResponse:
    """Return actionable faults, suppressed faults and their upstream root causes."""
    return AlertsResponse(
        environment_id=env.id,
        environment_name=env.name,
        **classify_alerts(env.id),
    )


@app.post("/admin/reset", response_model=ResetResponse, tags=["admin"])
def admin_reset(
    env: Environment = Depends(current_environment),
) -> ResetResponse:
    """Clear graph, state and event data of the calling environment only.

    The environment itself and its access token are kept, so automation can
    keep using the same credential after a reset.
    """
    with write_tx() as conn:
        conn.execute("DELETE FROM events WHERE environment_id = ?", (env.id,))
        conn.execute("DELETE FROM service_state WHERE environment_id = ?", (env.id,))
        conn.execute("DELETE FROM edges WHERE environment_id = ?", (env.id,))
        conn.execute("DELETE FROM nodes WHERE environment_id = ?", (env.id,))
        conn.execute("DELETE FROM graph_meta WHERE environment_id = ?", (env.id,))
    return ResetResponse(
        reset=True, environment_id=env.id, environment_name=env.name
    )


@app.get("/health", tags=["health"])
def health() -> dict:
    return {"status": "ok"}


def _openapi_with_optional_token():
    """Mark environment-token auth as optional in the generated OpenAPI.

    Omitting the token is valid (default environment), so Swagger must not
    imply that the "Authorize" lock is mandatory.
    """
    if app.openapi_schema is not None:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    for path_item in schema.get("paths", {}).values():
        for operation in path_item.values():
            if operation.get("security"):
                operation["security"] = [{"EnvironmentToken": []}, {}]
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _openapi_with_optional_token
