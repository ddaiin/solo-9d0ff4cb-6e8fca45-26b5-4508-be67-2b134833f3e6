"""Request authentication: resolve the calling environment from its token.

The token is accepted either as ``X-Environment-Token`` (the documented
header, also wired into the OpenAPI "Authorize" dialog) or as
``Authorization: Bearer <token>``.

No token at all means the ``default`` environment, preserving the original
single-environment API.  A token that is present but unknown is rejected with
401 -- it never falls back to the default or to any other environment.
"""
from __future__ import annotations

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from .environments import Environment, resolve_environment

TOKEN_HEADER = "X-Environment-Token"

_token_scheme = APIKeyHeader(
    name=TOKEN_HEADER,
    auto_error=False,
    scheme_name="EnvironmentToken",
    description=(
        "Environment access token returned once by POST /environments. "
        "Omit it to use the default environment."
    ),
)


def _raw_token(request: Request, header_token: str | None) -> str | None:
    # Read the raw header first: an empty/blank token header is a *presented
    # but invalid* credential, not an absent one, and must not silently fall
    # back to the default environment.
    raw_header = request.headers.get(TOKEN_HEADER)
    if raw_header is not None:
        return raw_header.strip()
    if header_token is not None:
        return header_token
    authorization = request.headers.get("Authorization")
    if authorization is None:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        # A malformed Authorization header is still a presented credential;
        # do not silently treat it as the default environment.
        return authorization
    return value.strip()


def current_environment(
    request: Request,
    header_token: str | None = Depends(_token_scheme),
) -> Environment:
    return resolve_environment(_raw_token(request, header_token))
